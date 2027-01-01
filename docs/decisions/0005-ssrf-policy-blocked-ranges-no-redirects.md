# 0005. SSRF policy: blocked ranges, no redirects

- **Status:** accepted
- **Date:** 2027-01-01 (baseline in `da52c5c`; multi-IP failover pooling in `523cc12`, `335e9aa`)

## Context

Webhook endpoint URLs are untrusted customer input (`POST /v1/endpoints`, `PATCH /v1/endpoints/{id}`). Without strict egress controls, a tenant could point Relay workers at internal cluster services (PostgreSQL, Redis, Prometheus, collector) or cloud metadata endpoints (`169.254.169.254`), or bypass URL validation via DNS rebinding, IPv6-mapped IPv4 literals, HTTP redirects, or outbound proxy environment variables.

Note on historical evidence: Repository git history begins at `da52c5c`. Whether an external egress proxy (such as Smokescreen) was evaluated prior to `da52c5c` is unknown from git history; the implementation reflects the module docstrings and code shipped in `da52c5c` and hardened in `523cc12`/`335e9aa`.

## Evidence in code and git history

- **`relay/domain/ssrf.py`:**
  - `parse_target` restricts URLs to `http://` or `https://` (`require_https` supported), rejects embedded `username`/`password`, rejects missing hosts and port `0`.
  - `AddressPolicy.check` rejects non-global addresses (`is_loopback`, `is_link_local`, `is_multicast`, `is_unspecified`, `is_private`, `is_reserved`, `not ip.is_global`) plus IPv6 encodings wrapping IPv4 addresses (`ipv4_mapped` e.g. `::ffff:127.0.0.1`, `6to4`, `Teredo`, `_NAT64`).
  - `_resolve_checked_ips` / `resolve_and_check` / `resolve_and_check_all` inspect **every** address returned by the resolver: if even one address is blocked, the entire target is refused before connecting.
  - `relay/core/config.py`: `RELAY_ENDPOINTS_ALLOW_PRIVATE_NETWORKS=true` is forbidden when `environment == "production"`; even in dev/test, link-local, multicast, and unspecified addresses remain blocked.
- **`relay/worker/sender.py` (`Sender`, `_PinnedPoolingTransport`):**
  - Connects directly to the vetted IP (`original.copy_with(host=target.ip)`) while sending the original hostname in `Host` and verifying TLS against `extensions["sni_hostname"]`.
  - Disables HTTP redirects (`follow_redirects=False`) and ignores `HTTP(S)_PROXY` (`trust_env=False`).
  - **`523cc12`, `335e9aa`:** Added `resolve_and_check_all` and `_PinnedPoolingTransport` keyed by `(scheme, hostname, port, vetted_ip)` so keep-alive pooling never shares TLS sessions or skips SNI verification across virtual hosts while failing over across other vetted IPs on connect failures.

## Options considered

1. **Resolve-all validation, vetted-IP pinning, disabled redirects, and per-`(scheme, host, port, ip)` pooling (implemented):** Blocks private/metadata/rebound/redirect SSRF inside the Python worker without extra network middleboxes.
2. **Validating URL strings alone, following redirects, or routing through a separate egress proxy:** URL checks alone remain vulnerable to DNS rebinding and 302 redirects to internal hosts; whether a standalone egress proxy was considered before `da52c5c` is unknown.

## Decision

Validate every resolved IP (including embedded IPv4-in-IPv6 forms) against Relay's `AddressPolicy`, pin outbound TCP/TLS connections directly to vetted IPs with original `Host` and SNI verification, ignore proxy env vars, and never follow HTTP redirects.

## Consequences

- **Easier:** Strong multi-layer SSRF defense verified cleanly in unit/integration tests without extra sidecar proxies.
- **Harder:** Redirecting webhook URLs (`301`/`302`) fail delivery unless customers configure the final destination URL, and egress firewall rules in infrastructure remain recommended as defense-in-depth alongside worker policy checks.
