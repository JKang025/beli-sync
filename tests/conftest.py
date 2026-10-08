"""Shared test fixtures.

The real client paces requests 400ms apart to stay inside Beli's throttle.
Tests exercise multi-page fetches, so the spacing is patched to zero rather
than making the suite sleep for it.
"""

from __future__ import annotations

import base64
import json

import pytest

import belisync.transport


@pytest.fixture(autouse=True)
def no_request_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(belisync.transport, "MIN_REQUEST_SPACING_SECONDS", 0.0)


def make_access_token(user_id: str = "11111111-2222-3333-4444-555555555555") -> str:
    """Build an unsigned JWT carrying a `user_id` claim.

    The client never verifies signatures — only the server does — so a
    structurally valid token with a real payload is enough for tests.
    """
    payload: bytes = json.dumps({"user_id": user_id}).encode("utf-8")
    encoded: str = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"header.{encoded}.signature"


@pytest.fixture
def access_token() -> str:
    return make_access_token()
