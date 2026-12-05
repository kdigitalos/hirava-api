"""Encryption for client connection secrets (database passwords, cloud access keys)."""
import base64
import json
from hashlib import sha256

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException


def _fernet(settings) -> Fernet:
    secret = settings.talent_source_key.get_secret_value() or settings.jwt_secret.get_secret_value()
    if not secret:
        raise HTTPException(503, "Talent source encryption is not configured.")
    return Fernet(base64.urlsafe_b64encode(sha256(b"hirava-talent-sources:" + secret.encode()).digest()))


def seal(settings, values: dict) -> str | None:
    values = {k: v for k, v in (values or {}).items() if v not in (None, "")}
    return _fernet(settings).encrypt(json.dumps(values).encode()).decode() if values else None


def unseal(settings, token: str | None) -> dict:
    if not token:
        return {}
    try:
        return json.loads(_fernet(settings).decrypt(token.encode()))
    except InvalidToken:
        raise HTTPException(409, "This source's saved credentials can no longer be read (the encryption key changed). Enter them again.") from None
