"""Token handling: claim extraction, expiry, and on-disk storage guarantees."""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest

from belisync.auth import (
    PasswordCredentials,
    TokenPair,
    credentials_from_env,
    read_tokens,
    token_pair_from_response,
    write_tokens,
)
from belisync.config import ACCESS_TOKEN_TTL_SECONDS
from belisync.errors import BeliContractError
from tests.factories import make_access_token


def test_user_id_comes_from_the_jwt_claim() -> None:
    tokens = TokenPair(access=make_access_token("abc-uuid"), refresh="r", fetched_at=time.time())
    assert tokens.user_id == "abc-uuid"


def test_malformed_access_token_is_a_contract_error() -> None:
    tokens = TokenPair(access="not-a-jwt", refresh="r", fetched_at=time.time())
    with pytest.raises(BeliContractError):
        _ = tokens.user_id


def test_fresh_token_is_not_considered_expired() -> None:
    tokens = TokenPair(access=make_access_token(), refresh="r", fetched_at=time.time())
    assert not tokens.is_access_probably_expired


def test_token_past_its_ttl_is_considered_expired() -> None:
    stale_timestamp: float = time.time() - ACCESS_TOKEN_TTL_SECONDS - 1
    tokens = TokenPair(access=make_access_token(), refresh="r", fetched_at=stale_timestamp)
    assert tokens.is_access_probably_expired


def test_refresh_response_carries_the_existing_refresh_token_forward() -> None:
    """Beli does not rotate refresh tokens, so the old one must survive."""
    renewed: TokenPair = token_pair_from_response(
        {"access": make_access_token()}, fallback_refresh="original-refresh"
    )
    assert renewed.refresh == "original-refresh"


def test_response_without_access_token_is_rejected() -> None:
    with pytest.raises(BeliContractError):
        token_pair_from_response({"refresh": "r"}, fallback_refresh=None)


def test_written_token_file_is_owner_only_and_round_trips(tmp_path: Path) -> None:
    destination: Path = tmp_path / ".beli-tokens.json"
    original = TokenPair(access=make_access_token("uuid-1"), refresh="r1", fetched_at=1234.5)

    write_tokens(destination, original)
    permissions: int = stat.S_IMODE(destination.stat().st_mode)
    assert permissions == 0o600, f"expected 0600, got {permissions:o}"

    restored: TokenPair | None = read_tokens(destination)
    assert restored is not None
    assert restored.access == original.access
    assert restored.refresh == original.refresh
    assert restored.fetched_at == original.fetched_at


def test_password_is_never_written_to_the_token_file(tmp_path: Path) -> None:
    destination: Path = tmp_path / ".beli-tokens.json"
    write_tokens(
        destination,
        TokenPair(access=make_access_token(), refresh="r", fetched_at=time.time()),
    )
    stored: dict[str, object] = json.loads(destination.read_text())
    assert set(stored) == {"access", "refresh", "fetched_at"}


def test_missing_token_file_reads_as_none(tmp_path: Path) -> None:
    assert read_tokens(tmp_path / "absent.json") is None


def test_env_credentials_require_both_identifier_and_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BELI_EMAIL", raising=False)
    monkeypatch.delenv("BELI_PHONE", raising=False)
    monkeypatch.setenv("BELI_PASSWORD", "secret")
    assert credentials_from_env() is None

    monkeypatch.setenv("BELI_EMAIL", "someone@example.com")
    credentials: PasswordCredentials | None = credentials_from_env()
    assert credentials is not None
    assert credentials.to_login_body() == {
        "email": "someone@example.com",
        "password": "secret",
    }


def test_phone_login_body_uses_phone_no_field() -> None:
    credentials = PasswordCredentials(password="p", phone_no="+14155551234")
    assert credentials.to_login_body() == {"phone_no": "+14155551234", "password": "p"}


def test_phone_punctuation_is_stripped_before_validation() -> None:
    from belisync.auth import normalize_e164

    assert normalize_e164("+1 (415) 555-1234") == "+14155551234"
    assert normalize_e164("  +14155551234  ") == "+14155551234"


def test_phone_without_country_code_prefix_is_rejected() -> None:
    """Catching this locally avoids spending one of Beli's throttled logins."""
    from belisync.auth import normalize_e164

    assert normalize_e164("4155551234") is None
    assert normalize_e164("+0155551234") is None
    assert normalize_e164("not a phone") is None


def test_malformed_phone_in_env_raises_rather_than_being_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from belisync.auth import CredentialConfigError

    monkeypatch.delenv("BELI_EMAIL", raising=False)
    monkeypatch.setenv("BELI_PHONE", "4155551234")
    monkeypatch.setenv("BELI_PASSWORD", "p")
    with pytest.raises(CredentialConfigError, match="E.164"):
        credentials_from_env()


def test_phone_takes_precedence_over_email_when_both_are_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phone is the identifier two of three references say actually works."""
    monkeypatch.setenv("BELI_EMAIL", "you@example.com")
    monkeypatch.setenv("BELI_PHONE", "+14155551234")
    monkeypatch.setenv("BELI_PASSWORD", "p")

    credentials = credentials_from_env()
    assert credentials is not None
    assert credentials.to_login_body() == {"phone_no": "+14155551234", "password": "p"}
