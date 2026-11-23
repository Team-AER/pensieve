"""Expiring activation links for pending household accounts."""

from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime, timedelta

from pensieve.auth import hash_api_token
from pensieve.config import get_settings
from pensieve.models import User

INVITATION_LIFETIME = timedelta(days=2)


def issue(user: User, *, now: datetime | None = None) -> str:
    token = secrets.token_urlsafe(32)
    cutoff = (now or datetime.now(UTC)) + INVITATION_LIFETIME
    user.settings = {
        **(user.settings or {}),
        "activation": {"digest": hash_api_token(token), "expires_at": cutoff.isoformat()},
    }
    return f"{get_settings().base_url.rstrip('/')}/activate/{user.id}#{token}"


def is_pending(user: User) -> bool:
    return bool((user.settings or {}).get("activation"))


def valid(user: User | None, token: str, *, now: datetime | None = None) -> bool:
    details = (user.settings or {}).get("activation") if user is not None else None
    if not isinstance(details, dict) or len(token) != 43:
        return False
    try:
        expires = datetime.fromisoformat(details["expires_at"])
        digest = details["digest"]
        return hmac.compare_digest(digest, hash_api_token(token)) and expires > (now or datetime.now(UTC))
    except (KeyError, TypeError, ValueError):
        return False


def consume(user: User) -> None:
    settings = dict(user.settings or {})
    settings.pop("activation", None)
    user.settings = settings
