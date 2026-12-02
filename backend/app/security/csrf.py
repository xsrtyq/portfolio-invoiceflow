"""Synchronizer CSRF primitives that retain only token digests."""

from __future__ import annotations

import hashlib
import hmac
import secrets


def new_csrf_token() -> str:
    """Create an independent random 256-bit synchronizer token."""
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def valid_csrf_token(submitted: str | None, expected_digest: str) -> bool:
    """Compare a submitted synchronizer token in constant time."""
    if submitted is None:
        return False
    return hmac.compare_digest(token_digest(submitted), expected_digest)
