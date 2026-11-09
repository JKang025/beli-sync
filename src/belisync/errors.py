"""Error types for the Beli client.

The split exists so callers can tell apart the three failure modes that mean
genuinely different things for an unofficial API: our credentials are wrong
(BeliAuthError), Beli is pushing back but working (BeliThrottledError), or the
contract we reverse-engineered no longer holds (BeliContractError).
"""

from __future__ import annotations


class BeliError(Exception):
    """Base for every failure originating from the Beli backend."""


class BeliAuthError(BeliError):
    """Credentials or refresh token were rejected (HTTP 401)."""


class AuthRequiredError(BeliError):
    """No usable session and no way to make one without the user.

    Raised when the refresh token has expired and either no password is saved
    or the saved one was rejected. Only `beli auth login` fixes this, which is
    why it gets its own exit code: an agent should relay it to the user rather
    than retry.
    """


class BeliForbiddenError(BeliError):
    """HTTP 403 — almost always a missing or unconvincing Origin/User-Agent."""


class BeliThrottledError(BeliError):
    """HTTP 429, or a 503 from one of the known-flaky endpoints."""


class BeliUnreachableError(BeliError):
    """The request never got an HTTP answer: DNS, connection or timeout failure."""


class BeliContractError(BeliError):
    """The response did not match the shape we reverse-engineered.

    Raised instead of coercing, because a silently-changed shape would
    otherwise surface much later as a wrong or incomplete export.
    """


class BeliBadRequestError(BeliContractError):
    """HTTP 400 — Beli understood the route but rejected the request's shape.

    Kept apart from auth failures because the remedy is opposite: a 400 means
    our parameters are wrong (e.g. /api/get-bookmark/ answering "No
    identifier"), and refreshing the token or re-entering a password cannot
    fix it.
    """
