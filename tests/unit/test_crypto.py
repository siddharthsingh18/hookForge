import base64

import pytest
from hypothesis import given
from hypothesis import strategies as st

from relay.core.config import DEV_ENCRYPTION_KEY
from relay.core.crypto import DecryptionError, InvalidEncryptionKeyError, SecretBox

KEY = base64.b64encode(b"k" * 32).decode()
OTHER_KEY = base64.b64encode(b"z" * 32).decode()
box = SecretBox(KEY)


@given(plaintext=st.text(max_size=300), context=st.text(max_size=50))
def test_whatever_is_encrypted_decrypts_to_the_same_value(plaintext: str, context: str) -> None:
    assert box.decrypt(box.encrypt(plaintext, context=context), context=context) == plaintext


def test_the_stored_value_does_not_contain_the_secret() -> None:
    token = box.encrypt("whsec_c2VjcmV0", context="endpoint-1")

    assert "whsec_" not in token
    assert b"whsec_" not in base64.b64decode(token.removeprefix("v1:"))


def test_encrypting_twice_gives_different_ciphertexts() -> None:
    """A fresh nonce each time: equal secrets must not look equal in the database."""
    first = box.encrypt("same secret", context="endpoint-1")
    second = box.encrypt("same secret", context="endpoint-1")

    assert first != second


def test_a_different_key_cannot_decrypt() -> None:
    token = box.encrypt("secret", context="endpoint-1")

    with pytest.raises(DecryptionError):
        SecretBox(OTHER_KEY).decrypt(token, context="endpoint-1")


def test_a_ciphertext_moved_to_another_endpoint_does_not_decrypt() -> None:
    token = box.encrypt("secret", context="endpoint-1")

    with pytest.raises(DecryptionError):
        box.decrypt(token, context="endpoint-2")


@given(position=st.integers(0, 39), bit=st.integers(0, 7))
def test_any_bit_flip_is_detected(position: int, bit: int) -> None:
    token = box.encrypt("a signing secret", context="endpoint-1")
    raw = bytearray(base64.b64decode(token.removeprefix("v1:")))
    raw[position % len(raw)] ^= 1 << bit
    tampered = "v1:" + base64.b64encode(bytes(raw)).decode()

    with pytest.raises(DecryptionError):
        box.decrypt(tampered, context="endpoint-1")


@pytest.mark.parametrize("token", ["", "v1:", "v2:abcd", "v1:not base64!", "plain text", "v1:AAAA"])
def test_malformed_stored_values_fail_cleanly(token: str) -> None:
    with pytest.raises(DecryptionError):
        box.decrypt(token, context="endpoint-1")


@pytest.mark.parametrize(
    "key",
    ["", "not base64!!", base64.b64encode(b"short").decode(), base64.b64encode(b"x" * 33).decode()],
)
def test_bad_keys_are_rejected_at_startup(key: str) -> None:
    with pytest.raises(InvalidEncryptionKeyError):
        SecretBox(key)


def test_the_development_key_is_well_formed() -> None:
    SecretBox(DEV_ENCRYPTION_KEY)


def test_keyring_rotates_to_v2_while_keeping_v1_readable() -> None:
    v1_box = SecretBox(KEY)
    legacy_token = v1_box.encrypt("whsec_old", context="endpoint-1")

    rotated = SecretBox(OTHER_KEY, primary_key_id="k2", keys={"k1": KEY, "k2": OTHER_KEY})
    new_token = rotated.encrypt("whsec_new", context="endpoint-1")

    assert new_token.startswith("v2:k2:")
    assert rotated.decrypt(legacy_token, context="endpoint-1") == "whsec_old"
    assert rotated.decrypt(new_token, context="endpoint-1") == "whsec_new"
    assert rotated.needs_reencrypt(legacy_token) is True
    assert rotated.needs_reencrypt(new_token) is False

    reencrypted, changed = rotated.reencrypt(legacy_token, context="endpoint-1")
    assert changed is True
    assert reencrypted.startswith("v2:k2:")
    assert rotated.decrypt(reencrypted, context="endpoint-1") == "whsec_old"
    assert rotated.reencrypt(reencrypted, context="endpoint-1") == (reencrypted, False)


def test_keyring_cannot_decrypt_with_tampered_key_id_or_missing_key() -> None:
    k3 = base64.b64encode(b"m" * 32).decode()
    writer = SecretBox(keys={"k1": KEY, "k2": OTHER_KEY}, primary_key_id="k2")
    token = writer.encrypt("whsec_abc", context="endpoint-1")

    # Swapping the key_id header when another key has the same bytes or different bytes fails.
    tampered_header = token.replace("v2:k2:", "v2:k1:", 1)
    with pytest.raises(DecryptionError):
        writer.decrypt(tampered_header, context="endpoint-1")

    reader_without_k2 = SecretBox(keys={"k1": KEY, "k3": k3}, primary_key_id="k3")
    with pytest.raises(DecryptionError):
        reader_without_k2.decrypt(token, context="endpoint-1")


@pytest.mark.parametrize(
    ("key_base64", "primary_id", "keys"),
    [
        (KEY, "bad:id", {"bad:id": KEY}),
        (None, "missing", {"k1": KEY}),
        (KEY, "k1", {"k1": OTHER_KEY}),  # conflicts with positional KEY
    ],
)
def test_invalid_keyring_configs_are_rejected(
    key_base64: str | None, primary_id: str, keys: dict[str, str]
) -> None:
    with pytest.raises(InvalidEncryptionKeyError):
        SecretBox(key_base64, primary_key_id=primary_id, keys=keys)
