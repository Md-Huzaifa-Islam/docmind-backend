"""Encrypts Drive refresh tokens at rest (AES-256-GCM, random nonce, key derived from DRIVE_TOKEN_KEY)."""

import base64
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from docmind.core.config import get_settings

_AAD = b"docmind-drive-token-v1"


def _key() -> bytes:
    return hashlib.sha256(get_settings().drive_token_key.encode()).digest()


def encrypt(plaintext: str) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_key()).encrypt(nonce, plaintext.encode(), _AAD)
    return "v1:" + base64.urlsafe_b64encode(nonce + sealed).decode()


class TokenDecryptError(Exception):
    pass


def decrypt(token: str) -> str:
    if not token.startswith("v1:"):
        raise TokenDecryptError("Unknown token format")
    raw = base64.urlsafe_b64decode(token[3:])
    try:
        return AESGCM(_key()).decrypt(raw[:12], raw[12:], _AAD).decode()
    except InvalidTag as e:
        raise TokenDecryptError("Token can't be decrypted (was DRIVE_TOKEN_KEY changed?)") from e
