"""Encryption at rest for endpoint signing secrets and MFA seeds.

Signing secrets and TOTP seeds can't be hashed like passwords: to compute an
HMAC or TOTP code we need the original value back. So they are encrypted with
AES-256-GCM using keys that live only in the environment, never in the
database. A stolen database dump alone reveals no secret.

GCM is *authenticated* encryption: tampering with the stored value makes decryption
fail instead of returning garbage. Each value is also bound to a ``context``
(for example, the endpoint id), so a ciphertext copied onto another row won't
decrypt.

Supports both legacy ``v1:<base64>`` ciphertexts and key-ring ``v2:<key_id>:<base64>``
ciphertexts so keys can rotate cleanly without invalidating existing rows.
"""

import base64
import binascii
import os
import re
from collections.abc import Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_LEGACY_VERSION = "v1"
_KEYRING_VERSION = "v2"
_NONCE_BYTES = 12
_KEY_BYTES = 32
_KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class InvalidEncryptionKeyError(ValueError):
    """The configured key is not 32 bytes of base64 or a key ID is invalid."""


class DecryptionError(Exception):
    """The stored value is corrupt, was tampered with, or the key/context is wrong."""


def _decode_key(key_base64: str) -> bytes:
    try:
        key = base64.b64decode(key_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidEncryptionKeyError("the encryption key must be base64") from exc
    if len(key) != _KEY_BYTES:
        raise InvalidEncryptionKeyError(
            f"the encryption key must decode to exactly {_KEY_BYTES} bytes"
        )
    return key


def _aad_v2(key_id: str, context: str) -> bytes:
    return f"{_KEYRING_VERSION}:{key_id}:{context}".encode()


class SecretBox:
    def __init__(
        self,
        key_base64: str | None = None,
        *,
        primary_key_id: str | None = None,
        keys: Mapping[str, str] | None = None,
    ) -> None:
        if primary_key_id is not None and not _KEY_ID_PATTERN.fullmatch(primary_key_id):
            raise InvalidEncryptionKeyError("encryption key IDs must match ^[A-Za-z0-9._-]{1,64}$")

        raw_keys: dict[str, bytes] = {}
        self._aeads: dict[str, AESGCM] = {}
        for key_id, b64 in (keys or {}).items():
            if not _KEY_ID_PATTERN.fullmatch(key_id):
                raise InvalidEncryptionKeyError(
                    f"invalid encryption key ID {key_id!r}: must match ^[A-Za-z0-9._-]{{1,64}}$"
                )
            decoded = _decode_key(b64)
            raw_keys[key_id] = decoded
            self._aeads[key_id] = AESGCM(decoded)

        decoded_primary = _decode_key(key_base64) if key_base64 is not None else None
        self._primary_key_id = primary_key_id

        if primary_key_id is not None:
            if primary_key_id in raw_keys:
                if decoded_primary is not None and raw_keys[primary_key_id] != decoded_primary:
                    raise InvalidEncryptionKeyError(
                        "encryption_key disagrees with encryption_keys[primary_key_id]"
                    )
                primary_bytes = raw_keys[primary_key_id]
            elif decoded_primary is not None:
                primary_bytes = decoded_primary
                raw_keys[primary_key_id] = primary_bytes
                self._aeads[primary_key_id] = AESGCM(primary_bytes)
            else:
                raise InvalidEncryptionKeyError(
                    f"primary encryption key ID {primary_key_id!r} was not found in encryption_keys"
                )
            self._primary_aead = self._aeads[primary_key_id]
        else:
            if decoded_primary is None:
                raise InvalidEncryptionKeyError(
                    "an encryption key or encryption_primary_key_id must be provided"
                )
            primary_bytes = decoded_primary
            self._primary_aead = AESGCM(primary_bytes)

        # Keep legacy v1 ciphertexts decryptable during and after key rotation:
        # try the primary/configured legacy key first, then any remaining ring keys.
        self._legacy_aeads: list[AESGCM] = []
        seen: set[bytes] = set()
        if decoded_primary is not None:
            seen.add(decoded_primary)
            self._legacy_aeads.append(AESGCM(decoded_primary))
        if primary_bytes not in seen:
            seen.add(primary_bytes)
            self._legacy_aeads.append(self._primary_aead)
        for key_bytes in raw_keys.values():
            if key_bytes not in seen:
                seen.add(key_bytes)
                self._legacy_aeads.append(AESGCM(key_bytes))

    @property
    def primary_key_id(self) -> str | None:
        return self._primary_key_id

    @property
    def primary_prefix(self) -> str:
        """Token prefix produced by ``encrypt()`` on this box."""
        if self._primary_key_id is None:
            return f"{_LEGACY_VERSION}:"
        return f"{_KEYRING_VERSION}:{self._primary_key_id}:"

    def encrypt(self, plaintext: str, *, context: str) -> str:
        # A fresh random nonce per message: reusing one with the same key breaks GCM.
        nonce = os.urandom(_NONCE_BYTES)
        if self._primary_key_id is None:
            ciphertext = self._primary_aead.encrypt(nonce, plaintext.encode(), context.encode())
            return f"{_LEGACY_VERSION}:{base64.b64encode(nonce + ciphertext).decode()}"
        ciphertext = self._primary_aead.encrypt(
            nonce, plaintext.encode(), _aad_v2(self._primary_key_id, context)
        )
        return (
            f"{_KEYRING_VERSION}:{self._primary_key_id}:"
            f"{base64.b64encode(nonce + ciphertext).decode()}"
        )

    def decrypt_with_info(self, token: str, *, context: str) -> tuple[str, bool]:
        """Decrypt ``token`` and report ``(plaintext, needs_reencrypt)``."""
        version, _, rest = token.partition(":")
        if version == _LEGACY_VERSION:
            try:
                raw = base64.b64decode(rest, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise DecryptionError("could not decrypt the stored secret") from exc
            if len(raw) < _NONCE_BYTES:
                raise DecryptionError("could not decrypt the stored secret")
            nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
            aad = context.encode()
            for index, aead in enumerate(self._legacy_aeads):
                try:
                    plaintext = aead.decrypt(nonce, ciphertext, aad).decode()
                except (InvalidTag, UnicodeDecodeError):
                    continue
                needs_reencrypt = self._primary_key_id is not None or index > 0
                return plaintext, needs_reencrypt
            raise DecryptionError("could not decrypt the stored secret")

        if version == _KEYRING_VERSION:
            key_id, sep, encoded = rest.partition(":")
            if not sep or not key_id or key_id not in self._aeads:
                raise DecryptionError("could not decrypt the stored secret")
            try:
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) < _NONCE_BYTES:
                    raise DecryptionError("could not decrypt the stored secret")
                nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
                plaintext = (
                    self._aeads[key_id]
                    .decrypt(nonce, ciphertext, _aad_v2(key_id, context))
                    .decode()
                )
            except (InvalidTag, binascii.Error, ValueError) as exc:
                raise DecryptionError("could not decrypt the stored secret") from exc
            needs_reencrypt = self._primary_key_id is None or key_id != self._primary_key_id
            return plaintext, needs_reencrypt

        raise DecryptionError("unknown ciphertext version")

    def decrypt(self, token: str, *, context: str) -> str:
        plaintext, _ = self.decrypt_with_info(token, context=context)
        return plaintext

    def needs_reencrypt(self, token: str) -> bool:
        """Fast syntactic check of whether ``token`` lacks the current primary key header."""
        if self._primary_key_id is None:
            return not token.startswith(f"{_LEGACY_VERSION}:")
        return not token.startswith(f"{_KEYRING_VERSION}:{self._primary_key_id}:")

    def reencrypt(self, token: str, *, context: str) -> tuple[str, bool]:
        """Decrypt ``token`` and re-encrypt with the current primary key when needed."""
        plaintext, stale = self.decrypt_with_info(token, context=context)
        if not stale:
            return token, False
        return self.encrypt(plaintext, context=context), True
