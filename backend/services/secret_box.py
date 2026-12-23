"""Encrypt third-party tokens (Notion) before they go into the database.

The key is derived from the server's JWT secret, so a copy of the database
alone does not reveal anyone's tokens. If that secret changes, stored tokens
cannot be read any more and users are asked to connect again.
"""
import base64
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from services import auth_service


def _fernet() -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
               info=b"videonotes:integration-tokens").derive(auth_service.JWT_SECRET.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def seal(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def unseal(sealed: str) -> Optional[str]:
    """The token, or None if it was sealed under a different secret."""
    try:
        return _fernet().decrypt(sealed.encode()).decode()
    except (InvalidToken, ValueError):
        return None
