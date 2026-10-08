"""Beli authentication: token acquisition, refresh, and on-disk token storage.

Data model
----------
`TokenPair` is the only credential this package ever persists. It holds Beli's
SimpleJWT pair:

  * `access`  — 20-minute bearer token, sent as `Authorization: Bearer <access>`.
                Its JWT payload carries the `user_id` claim, which is the
                account UUID every per-user endpoint needs. We read the claim
                rather than calling /api/user/logged-in/, saving a round trip.
  * `refresh` — 7-day token, NOT rotated on use. One stored refresh token stays
                valid for its whole lifetime, so a successful login is good for
                a week of unattended runs.

`fetched_at` is ours, not Beli's: it lets `is_access_probably_expired` decide
whether to refresh pre-emptively instead of discovering expiry as a 401.

The password is never stored, never logged, and never written to disk. It is
read from the environment (or an interactive prompt) and used exactly once to
mint a `TokenPair`, which is what gets persisted.
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .config import ACCESS_TOKEN_TTL_SECONDS, REFRESH_SAFETY_MARGIN_SECONDS
from .errors import BeliContractError

TOKEN_FILE_MODE: Final = 0o600


@dataclass(frozen=True)
class TokenPair:
    """An access/refresh pair plus the local time we obtained it."""

    access: str
    refresh: str
    fetched_at: float

    @property
    def user_id(self) -> str:
        """The account UUID, read from the access token's `user_id` claim."""
        return _jwt_claim(self.access, "user_id")

    @property
    def is_access_probably_expired(self) -> bool:
        """True once the access token is close enough to its TTL to refresh.

        'Probably' because the TTL is observed, not contractual — a 401 can
        still happen, and callers retry once on it.
        """
        age_seconds: float = time.time() - self.fetched_at
        return age_seconds > (ACCESS_TOKEN_TTL_SECONDS - REFRESH_SAFETY_MARGIN_SECONDS)


def _jwt_claim(access_token: str, claim: str) -> str:
    """Read one claim from a JWT payload without verifying the signature.

    Verification is the server's job; we only need the `user_id` the server
    already put there. Signature checking would require Beli's key, which we
    do not have and do not need.
    """
    segments: list[str] = access_token.split(".")
    if len(segments) != 3:
        raise BeliContractError("Access token is not a three-segment JWT")
    # base64url payloads arrive unpadded; "===" is always enough padding and
    # Python ignores the excess.
    padded_payload: str = segments[1] + "==="
    try:
        decoded: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded_payload))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BeliContractError("Access token payload is not valid JSON") from exc
    value: Any = decoded.get(claim)
    if not isinstance(value, str) or not value:
        raise BeliContractError(f"Access token has no usable '{claim}' claim")
    return value


def token_pair_from_response(payload: dict[str, Any], fallback_refresh: str | None) -> TokenPair:
    """Build a `TokenPair` from a /api/token/ or /api/token/refresh/ body.

    Login returns both tokens; refresh returns only `access` and leaves the
    caller's existing refresh token in force (Beli does not rotate it), hence
    `fallback_refresh`.
    """
    access: Any = payload.get("access")
    if not isinstance(access, str) or not access:
        raise BeliContractError("Response contained no access token")
    refresh: Any = payload.get("refresh") or fallback_refresh
    if not isinstance(refresh, str) or not refresh:
        raise BeliContractError("Response contained no usable refresh token")
    return TokenPair(access=access, refresh=refresh, fetched_at=time.time())


def read_tokens(path: Path) -> TokenPair | None:
    """Load a stored pair, or None if there is nothing usable on disk."""
    if not path.exists():
        return None
    try:
        stored: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BeliContractError(f"Token file {path} is not valid JSON; log in again") from exc
    access, refresh = stored.get("access"), stored.get("refresh")
    if not isinstance(access, str) or not isinstance(refresh, str):
        return None
    # A pre-existing file has no trustworthy fetched_at, so assume the worst and
    # let the client refresh on first use.
    fetched_at: float = float(stored.get("fetched_at", 0.0))
    return TokenPair(access=access, refresh=refresh, fetched_at=fetched_at)


def write_tokens(path: Path, tokens: TokenPair) -> None:
    """Persist a pair owner-readable-only, replacing any previous file atomically.

    The temp file is created in the destination directory so `os.replace` stays
    on one filesystem and cannot leave a half-written token file behind.
    """
    handle, temporary_name = tempfile.mkstemp(prefix=".beli-token-", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        serialized: str = json.dumps(
            {"access": tokens.access, "refresh": tokens.refresh, "fetched_at": tokens.fetched_at},
            indent=2,
        )
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            output.write(serialized + "\n")
        os.chmod(temporary_path, TOKEN_FILE_MODE)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


# Beli's login serializer wants E.164: a leading "+", a country code starting
# 1-9, then national digits. Both independent reverse-engineering efforts agree
# on the format even though they disagree on whether email is accepted at all.
E164_PATTERN: Final = re.compile(r"^\+[1-9][0-9]{6,14}$")
_PHONE_PUNCTUATION: Final = re.compile(r"[\s().\-]")


def normalize_e164(raw_phone: str) -> str | None:
    """Strip common punctuation from a phone number and validate it as E.164.

    Returns None when the result is not E.164, so a malformed number fails
    locally instead of spending one of Beli's throttled login attempts.
    """
    stripped: str = _PHONE_PUNCTUATION.sub("", raw_phone.strip())
    return stripped if E164_PATTERN.match(stripped) else None


@dataclass(frozen=True)
class PasswordCredentials:
    """A one-shot login credential. Built from the environment, never persisted."""

    password: str
    email: str | None = None
    phone_no: str | None = None

    def to_login_body(self) -> dict[str, str]:
        """Beli accepts either `email` or `phone_no` alongside `password`.

        Phone is tried first when both are present: two of the three reference
        implementations report that phone is the only identifier the serializer
        actually honours, so it is the likelier of the two to work.
        """
        identifier: dict[str, str] = (
            {"phone_no": self.phone_no} if self.phone_no else {"email": self.email or ""}
        )
        return {**identifier, "password": self.password}


class CredentialConfigError(Exception):
    """The credentials in the environment are present but unusable as written."""


def refresh_token_from_env() -> TokenPair | None:
    """Build a token pair from BELI_REFRESH_TOKEN, skipping password login.

    This is the escape hatch for an account that has no password — Beli
    onboards by phone and SMS code, so `/api/token/` can reject credentials
    that are perfectly correct simply because no password grant exists. A
    refresh token captured from the app's own traffic works identically to one
    minted by login, and is valid for 7 days.

    `fetched_at` is 0.0 deliberately: the token's real age is unknown, so the
    client refreshes it on first use rather than assuming it is warm.
    """
    refresh: str | None = os.environ.get("BELI_REFRESH_TOKEN")
    if not refresh:
        return None
    # The access token is minted by the first refresh; a placeholder here would
    # fail JWT claim extraction, so an empty string makes the gap explicit.
    return TokenPair(access="", refresh=refresh.strip(), fetched_at=0.0)


def credentials_from_env() -> PasswordCredentials | None:
    """Read login credentials from BELI_PHONE / BELI_EMAIL + BELI_PASSWORD.

    Returns None when nothing usable is configured, so callers can fall back to
    an interactive prompt. Raises `CredentialConfigError` when a value is set
    but malformed, which is a mistake worth reporting rather than ignoring.
    """
    password: str | None = os.environ.get("BELI_PASSWORD")
    if not password:
        return None

    email: str | None = os.environ.get("BELI_EMAIL") or None
    raw_phone: str | None = os.environ.get("BELI_PHONE") or None
    normalized_phone: str | None = normalize_e164(raw_phone) if raw_phone else None

    if raw_phone and normalized_phone is None:
        raise CredentialConfigError(
            "BELI_PHONE is not a valid E.164 number. Use a leading + and country "
            "code with no other characters, e.g. BELI_PHONE=+14155551234."
        )
    if not email and not normalized_phone:
        return None
    return PasswordCredentials(password=password, email=email, phone_no=normalized_phone)
