"""Errors meant for the user.

The client never shows the backend's text: it shows its own translated
message for the error's code. A UserError's code reaches it as
`extensions.code` (GraphQL) or `code` (REST); any other exception is an
unexpected one, logged here and answered with just the code "internal".

The message stays in English for the logs and for older clients that still
recognize errors by their text.
"""

import re
from typing import Any

from fastapi import HTTPException


class UserError(HTTPException, ValueError):
    """An error the user can do something about (or should be told about).

    An HTTPException, so FastAPI answers it with its status anywhere (main.py
    adds its code to the answer); a ValueError, so the code that already
    catches ValueError around these calls keeps working.
    """

    code = "error"
    status = 400

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        **data: Any,
    ) -> None:
        if code:
            self.code = code
        if status:
            self.status = status
        super().__init__(status_code=self.status, detail=message)
        self.message = message
        # Values the client may put in its message (a limit, a size...)
        self.data = data

    def __str__(self) -> str:
        return self.message

    def payload(self) -> dict[str, Any]:
        return {"detail": self.message, "code": self.code, **self.data}


class NotFoundError(UserError):
    code = "not_found"
    status = 404


class UnauthenticatedError(UserError):
    code = "unauthenticated"
    status = 401


class InvalidInputError(UserError):
    code = "invalid_input"
    status = 400


class GoogleAuthError(UserError):
    """Google refused the sign-in or the stored connection: connect again."""

    code = "google_auth"
    status = 401


class RateLimitedError(UserError):
    """Too many requests in a short time: wait `retryAfter` seconds."""

    code = "rate_limited"
    status = 429

    def __init__(self, retry_after: int) -> None:
        super().__init__("Too many requests", retryAfter=retry_after)
        self.headers = {"Retry-After": str(retry_after)}


INTERNAL_ERROR = {"detail": "Internal Server Error", "code": "internal"}


# A failure inside a streamed AI reply goes as this marker, never as text:
# the client shows its own message for the code (focusly-ai sends the same).
STREAM_ERROR_RE = re.compile(r"\[\[LUMINA_ERROR:[a-z_]+\]\]")


def stream_error(code: str) -> str:
    return f"[[LUMINA_ERROR:{code}]]"


def without_stream_errors(text: str) -> str:
    """The reply as it goes to the history: markers out."""
    return STREAM_ERROR_RE.sub("", text).strip()
