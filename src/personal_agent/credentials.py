"""Encryption for the credentials Mote stores in PostgreSQL.

The key stays in the host's environment and never in the database, so a dump, a backup
or read access to the tables does not reveal a credential. It does not protect against
someone who controls the worker's machine, who can read the key.
"""

import json
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_VARIABLE = "MOTE_CREDENTIAL_KEY"
KEY_BYTES = 32
NONCE_BYTES = 12


class CredentialError(ValueError):
    """A stored credential is missing or unusable. The message never holds its value."""


class UnreadableCredentialError(CredentialError):
    """A saved value was sealed with another key, or for another connector or address."""


def _cipher() -> AESGCM:
    """Read the key on every use, and never fall back to storing a credential in the clear."""
    value = os.environ.get(KEY_VARIABLE, "")
    if not value:
        raise CredentialError(
            f"Set {KEY_VARIABLE} to use stored credentials; `openssl rand -hex 32` makes one"
        )
    try:
        key = bytes.fromhex(value)
    except ValueError:
        key = b""
    if len(key) != KEY_BYTES:
        raise CredentialError(f"{KEY_VARIABLE} must be {KEY_BYTES * 2} hexadecimal digits")
    return AESGCM(key)


def _context(owner: tuple[str, ...]) -> bytes:
    return json.dumps(owner).encode()


def seal(value: str, *owner: str) -> bytes:
    """Encrypt a value so that it opens only with the same key and the same `owner`."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    return nonce + _cipher().encrypt(nonce, value.encode(), _context(owner))


def unseal(sealed: bytes, *owner: str) -> str:
    cipher = _cipher()
    try:
        return cipher.decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:], _context(owner)).decode()
    except (InvalidTag, ValueError):
        raise UnreadableCredentialError(
            f"the saved credential does not open with this {KEY_VARIABLE}. Use the key it was "
            "saved with, or save it again"
        ) from None
