"""The session cookie, not upset by a server clock that is set back a little.

itsdangerous refuses a signature made "in the future". When time sync corrects the clock by even
a second, everyone active just before looked signed out, and the sign-in page they were sent to
replaced their session.
"""

from typing import Any

from itsdangerous import SignatureExpired, TimestampSigner
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp

# Only we can sign, so a date ahead of the clock means the clock moved, not a forgery.
CLOCK_SLACK = 3600


class PatientSigner(TimestampSigner):
    def unsign(
        self,
        signed_value: str | bytes,
        max_age: int | None = None,
        return_timestamp: bool = False,
    ) -> Any:
        try:
            payload, signed = super().unsign(signed_value, max_age, return_timestamp=True)
        except SignatureExpired as e:  # raised only when the signature itself is right
            if e.date_signed is None or e.payload is None:
                raise
            ahead = e.date_signed.timestamp() - self.get_timestamp()
            if not 0 < ahead <= CLOCK_SLACK:
                raise
            payload, signed = e.payload, e.date_signed
        return (payload, signed) if return_timestamp else payload


class PatientSessionMiddleware(SessionMiddleware):
    def __init__(
        self, app: ASGIApp, secret_key: str, session_cookie: str, max_age: int, https_only: bool
    ) -> None:
        super().__init__(
            app, secret_key, session_cookie, max_age, same_site="lax", https_only=https_only
        )
        self.signer = PatientSigner(secret_key)
