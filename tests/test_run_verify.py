"""End-to-end smoke test of `run_verify.py` against a mocked Beli backend.

This exercises the exact path a real run takes — read `.env`, log in, call every
endpoint, write artifacts — so the script is known to work before it is pointed
at a live account.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

import run_verify
from belisync.config import API_HOST, CATEGORY_LABELS, ONBOARD_HOST
from tests.conftest import make_access_token
from tests.test_client import business_row


@pytest.fixture
def project_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the script inside a throwaway directory holding only a `.env`."""
    (tmp_path / ".env").write_text("BELI_EMAIL=you@example.com\nBELI_PASSWORD=secret\n")
    monkeypatch.chdir(tmp_path)
    for name in ("BELI_EMAIL", "BELI_PHONE", "BELI_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def mock_whole_backend(
    *, place_ids: list[str | None], bookmark_response: httpx.Response | None = None
) -> None:
    """Stand up every endpoint the script calls.

    Only the RES category returns rows; the other four return empty, which is
    also a realistic shape for an account that only rates restaurants.
    """
    respx.post(f"{ONBOARD_HOST}/api/token/").mock(
        return_value=httpx.Response(
            200, json={"access": make_access_token("uuid-1"), "refresh": "refresh-1"}
        )
    )
    respx.post(f"{ONBOARD_HOST}/api/token/refresh/").mock(
        return_value=httpx.Response(200, json={"access": make_access_token("uuid-1")})
    )
    respx.get(f"{ONBOARD_HOST}/api/user/logged-in/").mock(
        return_value=httpx.Response(200, json={"uuid": "uuid-1", "username": "someone"})
    )
    respx.get(f"{API_HOST}/api/get-bookmark/").mock(
        return_value=bookmark_response or httpx.Response(200, json={"results": [{"id": 99}]})
    )

    rated_rows = [
        business_row(index, index * 10, f"Place {index}", 9.0 - index, place_id=place_id)
        for index, place_id in enumerate(place_ids, start=1)
    ]
    for category in CATEGORY_LABELS:
        rows = rated_rows if category == "RES" else []
        respx.get(f"{API_HOST}/api/get-ranking/", params={"category": category}).mock(
            return_value=httpx.Response(200, json={"count": len(rows), "results": rows})
        )


@respx.mock
def test_script_logs_in_writes_artifacts_and_reports_coverage(
    project_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock_whole_backend(place_ids=["ChIJ_a", None, "ChIJ_c"])

    exit_code: int = run_verify.main()
    assert exit_code == 0

    output: str = capsys.readouterr().out
    assert "Loaded credentials from .env" in output
    assert "Logged in as you@example.com" in output
    assert "RES (Restaurants): 3 rated" in output
    assert "google_place_id present: 2/3 (66.7%)" in output
    assert "1 place(s) need resolution" in output

    exported: list[dict[str, object]] = json.loads(
        (project_dir / "data" / "beli_ranked.json").read_text()
    )
    assert len(exported) == 3
    assert (project_dir / "data" / "raw" / "ranking_RES.json").is_file()

    # The password must never reach disk — only the token pair.
    stored: dict[str, object] = json.loads((project_dir / ".beli-tokens.json").read_text())
    assert set(stored) == {"access", "refresh", "fetched_at"}
    assert "secret" not in (project_dir / ".beli-tokens.json").read_text()


@respx.mock
def test_second_run_reuses_the_stored_refresh_token(
    project_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Beli throttles repeated logins, so a stored token must be preferred."""
    mock_whole_backend(place_ids=["ChIJ_a"])
    assert run_verify.main() == 0
    login_calls_after_first_run: int = respx.routes[0].call_count

    capsys.readouterr()
    assert run_verify.main() == 0

    output: str = capsys.readouterr().out
    assert "Reusing stored refresh token" in output
    assert respx.routes[0].call_count == login_calls_after_first_run


@respx.mock
def test_missing_credentials_exits_with_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("BELI_EMAIL", "BELI_PHONE", "BELI_PASSWORD"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit, match="BELI_EMAIL"):
        run_verify.main()


@respx.mock
def test_refresh_token_from_env_bypasses_password_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An account with no password can still be read from a captured token."""
    monkeypatch.chdir(tmp_path)
    for name in ("BELI_EMAIL", "BELI_PHONE", "BELI_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BELI_REFRESH_TOKEN", "captured-from-the-app")
    mock_whole_backend(place_ids=["ChIJ_a"])

    assert run_verify.main() == 0

    output: str = capsys.readouterr().out
    assert "Authenticated with BELI_REFRESH_TOKEN" in output
    assert "google_place_id present: 1/1 (100.0%)" in output
    # Login must not have been attempted at all.
    login_route = respx.routes[0]
    assert login_route.call_count == 0


@respx.mock
def test_broken_bookmark_endpoint_does_not_fail_the_run(
    project_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Mirrors the live API: /api/get-bookmark/ answers 400 "No identifier".

    The sync reads ratings, not bookmarks, so this must degrade to a note in
    the report rather than failing verification outright.
    """
    mock_whole_backend(
        place_ids=["ChIJ_a", "ChIJ_b"],
        bookmark_response=httpx.Response(400, text="No identifier"),
    )

    assert run_verify.main() == 0

    output: str = capsys.readouterr().out
    assert "unavailable (not needed for the sync)" in output
    assert "No identifier" in output
    assert "google_place_id present: 2/2 (100.0%)" in output
    assert not (project_dir / "data" / "raw" / "bookmarks.json").exists()
