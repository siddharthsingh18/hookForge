# Runbook: Transactional Email (SMTP) & Deliverability (SPF, DKIM, DMARC)

hookForge dispatches account verification emails, password resets, organization invitations, and customer endpoint alerts asynchronously through `email_outbox` (`EmailOutboxWorker` running inside `relay.worker`).

> [!IMPORTANT]
> Never commit real SMTP credentials, API tokens, or private DKIM keys into Git. Supply secrets exclusively through your deployment platform's encrypted environment or secrets manager.

## 1. SMTP configuration

By default, `RELAY_EMAIL_TRANSPORT` uses `memory` in `test` and `log` in `development`/`production` (which logs sanitized dispatch metadata without tokens). Both `relay-api` (synchronous verification/reset/outbox triggers) and `relay-worker` (`EmailOutboxWorker`) read the same `RELAY_EMAIL_*` settings (`render.yaml` ships with `RELAY_EMAIL_TRANSPORT=log` and `RELAY_FRONTEND_BASE_URL` pre-set so deployments boot cleanly until SMTP is wired). Set `RELAY_EMAIL_TRANSPORT=smtp` on **both** `relay-api` and `relay-worker` once your mail provider credentials and DNS records are ready.

```bash
# Required when RELAY_EMAIL_TRANSPORT=smtp
RELAY_EMAIL_TRANSPORT=smtp
RELAY_EMAIL_FROM=noreply@mail.example.com
RELAY_EMAIL_SMTP_HOST=smtp.provider.example
RELAY_EMAIL_SMTP_PORT=587
RELAY_EMAIL_SMTP_USERNAME=smtp-user@mail.example.com
RELAY_EMAIL_SMTP_PASSWORD=<SMTP_PASSWORD_PLACEHOLDER>
RELAY_EMAIL_SMTP_USE_TLS=true
RELAY_EMAIL_SMTP_TIMEOUT_SECONDS=10.0

# Public dashboard URL used to construct verification, reset, and invite links
RELAY_FRONTEND_BASE_URL=https://relay.example.com

# Optional security & retry controls (defaults shown)
RELAY_REQUIRE_VERIFIED_EMAIL=false
RELAY_EMAIL_VERIFICATION_TTL_HOURS=24
RELAY_PASSWORD_RESET_TTL_MINUTES=60
RELAY_NOTIFICATION_ALERT_COOLDOWN_SECONDS=3600
RELAY_EMAIL_OUTBOX_BATCH_SIZE=50
RELAY_EMAIL_OUTBOX_POLL_INTERVAL_SECONDS=5.0
RELAY_EMAIL_OUTBOX_MAX_ATTEMPTS=5
RELAY_EMAIL_OUTBOX_RETENTION_DAYS=14
```

Notes:
- **STARTTLS vs implicit TLS:** `SmtpEmailSender` opens an SMTP session with `smtplib.SMTP(host, port)` and upgrades the connection with `STARTTLS` whenever `RELAY_EMAIL_SMTP_USE_TLS=true`. Use port `587` (`Submission` with `STARTTLS`).
- **Startup guard:** When `effective_email_transport == "smtp"` and `RELAY_EMAIL_SMTP_HOST` is unset, `Settings` fails validation immediately at startup.
- **Public link origin:** Set `RELAY_FRONTEND_BASE_URL` to the exact HTTPS origin visitors use so verification, reset, and invitation links never leak `http://localhost:8080`.
- **Alert flood protection:** Open-breaker and dead-letter alerts respect `RELAY_NOTIFICATION_ALERT_COOLDOWN_SECONDS` per endpoint/kind so transient flaps do not spam customer inboxes.

## 2. DNS authentication records (SPF, DKIM, DMARC)

Use a dedicated subdomain (for example `mail.example.com`) for `RELAY_EMAIL_FROM=noreply@mail.example.com` so transactional mail reputation stays isolated from corporate root-domain email.

### SPF (Sender Policy Framework)

Publish **one** `TXT` record on the envelope/MailFrom domain authorizing only your SMTP provider (never publish multiple `v=spf1` records on the same hostname):

| Type | Host | Value (placeholder) |
|---|---|---|
| `TXT` | `mail.example.com` | `v=spf1 include:spf.provider.example -all` |

- Keep total DNS lookup count under SPF's 10-lookup limit across nested `include:` directives.
- Start with `~all` during provider cutover if multiple relays are transiently active, then tighten to `-all`.

### DKIM (DomainKeys Identified Mail)

Generate or retrieve 2048-bit DKIM keys from your SMTP provider and publish the selector `TXT` (or provider-managed `CNAME`) records under `_domainkey.mail.example.com`:

| Type | Host | Value (placeholder) |
|---|---|---|
| `TXT` | `<SELECTOR_1>._domainkey.mail.example.com` | `v=DKIM1; k=rsa; p=<PUBLIC_KEY_BASE64_PLACEHOLDER>` |
| `TXT` | `<SELECTOR_2>._domainkey.mail.example.com` | `v=DKIM1; k=rsa; p=<STANDBY_PUBLIC_KEY_BASE64_PLACEHOLDER>` |

- Provision two selectors so you can rotate keys without dropping in-flight signatures.
- Confirm your SMTP provider signs the `From`, `To`, `Subject`, `Date`, and `MIME-Version` headers with `d=mail.example.com` matching `RELAY_EMAIL_FROM`.

### DMARC (Domain-based Message Authentication, Reporting, and Conformance)

Publish `_dmarc.<domain>` and roll out enforcement in stages while reviewing aggregate reports (`RUA`):

| Stage | Host | Value (placeholder) |
|---|---|---|
| 1. Monitor | `_dmarc.mail.example.com` | `v=DMARC1; p=none; adkim=r; aspf=r; rua=mailto:dmarc-aggregates@example.com; fo=1` |
| 2. Quarantine (25% -> 100%) | `_dmarc.mail.example.com` | `v=DMARC1; p=quarantine; pct=25; adkim=s; aspf=s; rua=mailto:dmarc-aggregates@example.com` |
| 3. Reject (enforcing) | `_dmarc.mail.example.com` | `v=DMARC1; p=reject; pct=100; adkim=s; aspf=s; rua=mailto:dmarc-aggregates@example.com` |

- Also publish a strict parent DMARC record on `_dmarc.example.com` if the root domain does not send mail directly (`v=DMARC1; p=reject; sp=quarantine; ...`) while setting `MailFrom` on `mail.example.com` so both DKIM (`d=mail.example.com`) and SPF bounce domain (`@mail.example.com`) align strictly (`adkim=s; aspf=s`).

## 3. Verification checklist before enabling `smtp` in production

```bash
# Confirm single SPF record, active DKIM selector key, and DMARC policy
dig +short TXT mail.example.com
dig +short TXT <SELECTOR_1>._domainkey.mail.example.com
dig +short TXT _dmarc.mail.example.com
```

1. Verify `RELAY_FRONTEND_BASE_URL` matches the deployed HTTPS origin.
2. Trigger a test password reset or teammate invite and inspect worker logs (`email.sent_smtp`) and `email_outbox` (`status = 'sent'`).
3. Confirm receiving headers show `spf=pass`, `dkim=pass`, and `dmarc=pass` before promoting DMARC from `p=none` to `p=quarantine` / `p=reject`.
