"""Per-client request limits, counted in Redis.

The sign-in endpoints (sign-in, magic links) count per IP or email, so they
can't be used to spam inboxes or guess codes. Everything else counts per
user, so one account or script can't hog the server or spend the AI quota
in a burst. When Redis is down the request goes through: a broken limiter
must never lock everyone out."""

import hashlib

from fastapi import HTTPException, Request

from app.errors import RateLimitedError
from app.redis import cache

# (requests, seconds). Far above what the app itself asks for: a screen of
# Focusly makes a handful of GraphQL requests, a person sends a few AI
# messages a minute.
GRAPHQL_LIMIT = (300, 60)
AI_BURST_LIMIT = (10, 60)


def client_ip(request: Request) -> str:
    """The caller's address. Behind Railway's proxy the first X-Forwarded-For
    entry is the client; locally there is no proxy."""
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",")[0].strip()
    if first:
        return first
    return request.client.host if request.client else "unknown"


def _key(scope: str, subject: str) -> str:
    # Hashed: emails and IPs never sit in Redis as plain text
    digest = hashlib.sha256(subject.strip().lower().encode()).hexdigest()[:32]
    return f"ratelimit:{scope}:{digest}"


async def over(scope: str, subject: str, limit: int, window_seconds: int) -> bool:
    """Counts one request of `subject` in `scope`; True once it goes over
    `limit` in `window_seconds`. False when Redis can't count."""
    count = await cache.count_in_window(_key(scope, subject), window_seconds)
    return count is not None and count > limit


async def enforce(scope: str, subject: str, limit: int, window_seconds: int) -> None:
    """For the sign-in endpoints: refuses with 429 once `subject` (an IP, an
    email) goes over `limit` in `window_seconds`."""
    if await over(scope, subject, limit, window_seconds):
        raise HTTPException(
            status_code=429,
            detail="Demasiados intentos. Espera unos minutos y vuelve a intentarlo.",
            headers={"Retry-After": str(window_seconds)},
        )


async def limit_user(scope: str, user_id: str, limit: int, window_seconds: int) -> None:
    """For signed-in requests: refuses with RateLimitedError (429, code
    "rate_limited") once the user goes over `limit` in `window_seconds`."""
    if await over(scope, user_id, limit, window_seconds):
        raise RateLimitedError(retry_after=window_seconds)
