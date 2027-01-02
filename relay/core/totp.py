"""RFC 6238 TOTP implementation and recovery code helpers using Python stdlib only."""

import base64
import hashlib
import hmac
import os
import secrets
import struct
from datetime import datetime
from urllib.parse import quote

DEFAULT_PERIOD_SECONDS = 30
DEFAULT_DIGITS = 6
_RECOVERY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def generate_secret(num_bytes: int = 20) -> str:
    """Return an unpadded base32 TOTP shared secret."""
    return base64.b32encode(os.urandom(num_bytes)).decode().rstrip("=")


def decode_secret(secret_b32: str) -> bytes:
    normalized = secret_b32.strip().replace(" ", "").upper()
    padding = (-len(normalized)) % 8
    return base64.b32decode(normalized + ("=" * padding), casefold=True)


def hotp_code(secret_bytes: bytes, counter: int, *, digits: int = DEFAULT_DIGITS) -> str:
    msg = struct.pack(">Q", counter)
    digest = hmac.new(secret_bytes, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**digits)).zfill(digits)


def totp_code(
    secret_b32: str,
    *,
    now: datetime,
    period: int = DEFAULT_PERIOD_SECONDS,
    digits: int = DEFAULT_DIGITS,
) -> str:
    step = int(now.timestamp()) // period
    return hotp_code(decode_secret(secret_b32), step, digits=digits)


def verify_totp(
    secret_b32: str,
    code: str,
    *,
    now: datetime,
    period: int = DEFAULT_PERIOD_SECONDS,
    skew_steps: int = 1,
    digits: int = DEFAULT_DIGITS,
) -> int | None:
    """Return the matched time step if ``code`` is valid within ``skew_steps``, else ``None``."""
    candidate = code.strip().replace(" ", "")
    if len(candidate) != digits or not candidate.isascii() or not candidate.isdigit():
        return None
    secret_bytes = decode_secret(secret_b32)
    current_step = int(now.timestamp()) // period
    matched_step: int | None = None
    for delta in range(-skew_steps, skew_steps + 1):
        step = current_step + delta
        expected = hotp_code(secret_bytes, step, digits=digits)
        if hmac.compare_digest(candidate, expected):
            matched_step = step
    return matched_step


def provisioning_uri(*, secret_b32: str, account_email: str, issuer: str = "hookForge") -> str:
    label = f"{quote(issuer)}:{quote(account_email)}"
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret_b32}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DEFAULT_DIGITS}&period={DEFAULT_PERIOD_SECONDS}"
    )


def normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in code.strip().upper() if ch.isalnum())


def generate_recovery_codes(count: int = 8) -> list[str]:
    codes: list[str] = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        codes.append(f"{raw[:4]}-{raw[4:]}")
    return codes
