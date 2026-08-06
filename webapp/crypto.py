"""Symmetric encryption for Delta API secrets stored at rest.

A row in ``api_credentials`` is enough to place orders in a customer's real
Delta account, so the secret is never stored in the clear. It is sealed with
Fernet (AES-128-CBC + HMAC-SHA256, timestamped, URL-safe base64) under
``CREDENTIAL_ENCRYPTION_KEY``.

Rules this module enforces:

* A missing or malformed key is a **hard error**. There is no code path that
  falls back to storing the plaintext.
* The plaintext secret is never logged, never included in an exception message,
  and never returned by anything except :func:`decrypt_secret`.
* Only :func:`mask_secret` output may reach a template or a log line.

Key rotation is supported: set ``CREDENTIAL_ENCRYPTION_KEY`` to a comma
separated list. The FIRST key encrypts new values, every key can decrypt, so a
rotation is "prepend the new key, redeploy, re-save credentials, drop the old
key".

Generate a key for the docs / .env with::

    python -m webapp.crypto
"""

from __future__ import annotations

import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .settings import settings

logger = logging.getLogger(__name__)

__all__ = [
    "CredentialCryptoError",
    "generate_key",
    "encrypt_secret",
    "decrypt_secret",
    "mask_secret",
    "self_check",
]


class CredentialCryptoError(RuntimeError):
    """Raised when a credential cannot be sealed or opened.

    Never carries plaintext or key material in its message.
    """


_KEY_HELP = (
    "Set CREDENTIAL_ENCRYPTION_KEY to a Fernet key (44-character url-safe "
    "base64). Generate one with:  python -m webapp.crypto"
)


def generate_key() -> str:
    """Return a fresh Fernet key as a string, for docs and first-time setup."""
    return Fernet.generate_key().decode("ascii")


@lru_cache(maxsize=1)
def _cipher() -> MultiFernet:
    """Build the (cached) cipher from settings, or fail loudly."""
    raw = (settings.credential_encryption_key or "").strip()
    if not raw:
        raise CredentialCryptoError(
            "No credential encryption key is configured, refusing to touch API "
            "secrets. " + _KEY_HELP
        )

    keys = [part.strip() for part in raw.split(",") if part.strip()]
    if not keys:
        raise CredentialCryptoError("CREDENTIAL_ENCRYPTION_KEY is empty. " + _KEY_HELP)

    ciphers = []
    for index, key in enumerate(keys):
        try:
            ciphers.append(Fernet(key.encode("ascii")))
        except (ValueError, TypeError) as exc:
            # Deliberately does not echo the key back.
            raise CredentialCryptoError(
                f"CREDENTIAL_ENCRYPTION_KEY entry #{index + 1} is not a valid "
                f"Fernet key ({exc.__class__.__name__}). " + _KEY_HELP
            ) from None

    if len(ciphers) > 1:
        logger.info("Credential encryption: 1 active key, %d rotation key(s)", len(ciphers) - 1)
    return MultiFernet(ciphers)


def reset_cipher_cache() -> None:
    """Drop the cached cipher. Only needed by tests that swap the key."""
    _cipher.cache_clear()


def encrypt_secret(plaintext: str) -> str:
    """Seal an API secret for storage in ``ApiCredential.api_secret_encrypted``.

    Raises :class:`CredentialCryptoError` if encryption is not possible - the
    caller must let that propagate rather than storing anything.
    """
    if plaintext is None or not str(plaintext).strip():
        raise CredentialCryptoError("Refusing to encrypt an empty API secret.")
    try:
        return _cipher().encrypt(str(plaintext).encode("utf-8")).decode("ascii")
    except CredentialCryptoError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise CredentialCryptoError(
            f"Failed to encrypt API secret ({exc.__class__.__name__})."
        ) from None


def decrypt_secret(ciphertext: str) -> str:
    """Open a stored API secret.

    The return value is live key material: hand it straight to
    ``DeltaExchangeAPI(...)`` and never put it in a log line, a template, an
    error message or an HTTP response.
    """
    if not ciphertext:
        raise CredentialCryptoError("No stored API secret to decrypt.")
    try:
        return _cipher().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise CredentialCryptoError(
            "Stored API secret could not be decrypted. The "
            "CREDENTIAL_ENCRYPTION_KEY has changed or the row was tampered "
            "with. Ask the user to re-enter their API secret."
        ) from None
    except CredentialCryptoError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise CredentialCryptoError(
            f"Failed to decrypt API secret ({exc.__class__.__name__})."
        ) from None


def mask_secret(value: str | None, keep: int = 4) -> str:
    """Render a credential safely for a template or a log line.

    ``mask_secret("abcdefghijklmnop")`` -> ``"abcd...mnop"``. Short values are
    fully masked so a 6-character string is not effectively revealed.
    """
    if not value:
        return "-"
    text = str(value)
    if len(text) <= keep * 2 + 4:
        return "*" * 8
    return f"{text[:keep]}...{text[-keep:]}"


def self_check() -> bool:
    """Round-trip a probe value. Call at startup to fail fast on a bad key."""
    probe = "credential-encryption-self-check"
    if decrypt_secret(encrypt_secret(probe)) != probe:  # pragma: no cover
        raise CredentialCryptoError("Credential encryption self-check failed.")
    return True


if __name__ == "__main__":  # pragma: no cover
    print("# Add this to your .env (keep it secret, back it up - losing it")
    print("# makes every stored API secret unrecoverable):")
    print(f"CREDENTIAL_ENCRYPTION_KEY={generate_key()}")
