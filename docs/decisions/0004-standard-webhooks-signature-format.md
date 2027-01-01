# 0004. Standard Webhooks signature format

- **Status:** accepted
- **Date:** 2027-01-01 (baseline in `da52c5c`)

## Context

Webhook receivers need cryptographic proof that a request originated from Relay, was not altered in transit, and is not an old replay—while supporting zero-downtime signing secret rotation when secrets are compromised or cycled routinely.

Note on historical evidence: Repository git history starts at `da52c5c`. Pre-baseline evaluation of custom header schemes vs Stripe-style signatures beyond the Standard Webhooks references in `relay/domain/signing.py` and `README.md` is not preserved in git history and is therefore unknown.

## Evidence in code and git history

- **`relay/domain/signing.py`:** Implements the Standard Webhooks specification (`https://www.standardwebhooks.com`):
  - Secret format: `whsec_<base64>` encoding 24–64 bytes (`generate_secret()` produces 32 random bytes).
  - Headers: `webhook-id` (`str(event.id)`), `webhook-timestamp` (UTC epoch seconds), and `webhook-signature` (`v1,<base64 HMAC-SHA256>` over `{id}.{timestamp}.{body}`).
  - Timestamp replay guard: `Verifier` enforces a default tolerance of `5` minutes (`DEFAULT_TOLERANCE = timedelta(minutes=5)`) and verifies signatures with `hmac.compare_digest`.
- **`relay/services/endpoints.py` (`active_secrets`):** Supports secret rotation with a configurable overlap window (`RELAY_SECRET_ROTATION_OVERLAP_HOURS`, default 24 hours). During overlap, `Signer` emits space-separated `v1,...` signatures for every active secret so receivers on either secret continue verifying uninterrupted.
- **`relay/worker/sender.py` (`mask_headers`):** Masks stored `webhook-signature` logs to a 9-character prefix plus `****` so delivery history inspection never leaks reusable HMAC signatures.
- **Phase 4 evolution (`7bff26d`, `3b0c0a2`):** Optional `raw_payload` preservation signs exact caller-supplied bytes rather than re-serialized JSON when needed.

## Options considered

1. **Standard Webhooks headers + `whsec_` HMAC-SHA256 + multi-secret rotation overlap (implemented):** Matches an open webhook specification with off-the-shelf receiver SDKs, includes replay timestamp binding in the HMAC input, and supports smooth secret rotation.
2. **Bespoke signature header format or unsigned body HMAC without timestamp/ID (not chosen):** Requires custom receiver verification code and lacks built-in replay windowing (`webhook-timestamp`) and idempotency binding (`webhook-id`); whether other specific formats were prototyped before `da52c5c` is unknown.

## Decision

Sign every outbound webhook using the Standard Webhooks header trio (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,...`), prefixed `whsec_` keys, a 5-minute default verification window, and multi-secret overlap signing during rotation.

## Consequences

- **Easier:** Customers can verify Relay deliveries with standard libraries (`standardwebhooks` SDKs or short HMAC snippets) and rotate endpoint secrets with a 24-hour overlap window without downtime.
- **Harder:** Receiver clocks skewed by more than `DEFAULT_TOLERANCE` fail timestamp checks, and raw payload bytes (`raw_payload`) must remain intact between signing and wire transmission (`build_body`).
