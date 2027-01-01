"""Passwords, session tokens and API keys.

Three kinds of secret, three different treatments:

* **Passwords** are low-entropy (people choose them), so they are hashed with
  Argon2id: deliberately slow and memory-hungry, which makes guessing expensive.
* **Refresh tokens and API keys** are long random strings we generate. Guessing
  them is hopeless, so a fast SHA-256 is enough, and it keeps every authenticated
  request cheap. Only the hash is stored: a database leak reveals no usable key.
* **Access tokens** are short-lived signed JWTs, checked without a database
  lookup for the token itself.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError

_JWT_ALGORITHM = "HS256"
_JWT_ISSUER = "relay"
_ACCESS_TOKEN_TYPE = "access"  # noqa: S105 - a token type label, not a secret
_MFA_CHALLENGE_TYPE = "mfa_challenge"

API_KEY_MARKER = "rly_"
_API_KEY_PREFIX_LENGTH = 17  # "rly_live_" + 8 characters

_password_hasher = PasswordHasher()


class InvalidTokenError(Exception):
    """The access token is missing, malformed, expired or not signed by us."""


@dataclass(frozen=True, slots=True)
class AccessClaims:
    user_id: uuid.UUID
    jti: uuid.UUID | None
    family_id: uuid.UUID | None
    token_version: int | None
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class MfaChallengeClaims:
    user_id: uuid.UUID
    jti: uuid.UUID
    expires_at: datetime


# -------------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (Argon2Error, InvalidHashError):
        return False


@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    """Verified against when the email is unknown, so that "no such user" takes as
    long as "wrong password" and timing does not reveal which emails exist."""
    return hash_password(secrets.token_urlsafe(16))


# ---------------------------------------------------------------- access tokens
def create_access_token(
    user_id: uuid.UUID,
    *,
    secret: str,
    ttl: timedelta,
    now: datetime,
    family_id: uuid.UUID | None = None,
    jti: uuid.UUID | None = None,
    token_version: int = 1,
) -> str:
    claims: dict[str, object] = {
        "sub": str(user_id),
        "jti": str(jti or uuid.uuid4()),
        "ver": token_version,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
        "iss": _JWT_ISSUER,
        "typ": _ACCESS_TOKEN_TYPE,
    }
    if family_id is not None:
        claims["fid"] = str(family_id)
    return jwt.encode(claims, secret, algorithm=_JWT_ALGORITHM)


def decode_access_token_claims(token: str, *, secret: str) -> AccessClaims:
    """Return parsed JWT claims for a valid access token; raise ``InvalidTokenError`` otherwise."""
    try:
        claims = jwt.decode(
            token,
            secret,
            # Pinning the algorithm blocks "alg: none" and algorithm-swap attacks.
            algorithms=[_JWT_ALGORITHM],
            issuer=_JWT_ISSUER,
            options={"require": ["sub", "iat", "exp", "iss"]},
        )
        if claims.get("typ") != _ACCESS_TOKEN_TYPE:
            raise InvalidTokenError("wrong token type")
        user_id = uuid.UUID(claims["sub"])
        raw_jti = claims.get("jti")
        jti = uuid.UUID(raw_jti) if raw_jti is not None else None
        raw_fid = claims.get("fid")
        family_id = uuid.UUID(raw_fid) if raw_fid is not None else None
        raw_ver = claims.get("ver")
        token_version = int(raw_ver) if raw_ver is not None else None
        expires_at = datetime.fromtimestamp(int(claims["exp"]), tz=UTC)
        return AccessClaims(
            user_id=user_id,
            jti=jti,
            family_id=family_id,
            token_version=token_version,
            expires_at=expires_at,
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise InvalidTokenError(str(exc)) from exc


def decode_access_token(token: str, *, secret: str) -> uuid.UUID:
    """Return the user id inside a valid token; raise ``InvalidTokenError`` otherwise."""
    return decode_access_token_claims(token, secret=secret).user_id


def create_mfa_challenge_token(
    user_id: uuid.UUID,
    *,
    secret: str,
    ttl: timedelta,
    now: datetime,
    jti: uuid.UUID | None = None,
) -> str:
    claims = {
        "sub": str(user_id),
        "jti": str(jti or uuid.uuid4()),
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
        "iss": _JWT_ISSUER,
        "typ": _MFA_CHALLENGE_TYPE,
    }
    return jwt.encode(claims, secret, algorithm=_JWT_ALGORITHM)


def decode_mfa_challenge_token(token: str, *, secret: str) -> MfaChallengeClaims:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[_JWT_ALGORITHM],
            issuer=_JWT_ISSUER,
            options={"require": ["sub", "jti", "iat", "exp", "iss"]},
        )
        if claims.get("typ") != _MFA_CHALLENGE_TYPE:
            raise InvalidTokenError("wrong token type")
        return MfaChallengeClaims(
            user_id=uuid.UUID(claims["sub"]),
            jti=uuid.UUID(claims["jti"]),
            expires_at=datetime.fromtimestamp(int(claims["exp"]), tz=UTC),
        )
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise InvalidTokenError(str(exc)) from exc


# ------------------------------------------------- refresh tokens and API keys
def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_refresh_token() -> tuple[str, str]:
    """Return ``(token, token_hash)``. The token goes to the browser, the hash to the DB."""
    token = secrets.token_urlsafe(48)
    return token, hash_token(token)


def new_api_key(*, live: bool) -> tuple[str, str, str]:
    """Return ``(key, prefix, key_hash)``.

    The key looks like ``rly_live_Ab12Cd34...``. The prefix (first 17 characters)
    is stored in the clear so the dashboard can show which key is which.
    """
    key = f"{API_KEY_MARKER}{'live' if live else 'test'}_{secrets.token_urlsafe(32)}"
    return key, key[:_API_KEY_PREFIX_LENGTH], hash_token(key)
