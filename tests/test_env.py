"""`.env` loading and its precedence rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from belisync.auth import PasswordCredentials, credentials_from_env
from belisync.env import load_env_file


@pytest.fixture(autouse=True)
def clear_beli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("BELI_EMAIL", "BELI_PHONE", "BELI_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def test_missing_env_file_returns_none(tmp_path: Path) -> None:
    """A missing file is not an error: a stored refresh token may be enough."""
    assert load_env_file(tmp_path / "absent.env") is None


def test_env_file_populates_credentials(tmp_path: Path) -> None:
    env_file: Path = tmp_path / ".env"
    env_file.write_text("BELI_EMAIL=you@example.com\nBELI_PASSWORD=from-file\n")

    assert load_env_file(env_file) == env_file
    credentials: PasswordCredentials | None = credentials_from_env()
    assert credentials is not None
    assert credentials.to_login_body() == {
        "email": "you@example.com",
        "password": "from-file",
    }


def test_real_environment_wins_over_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exported variable must override .env, so CI and one-off runs work."""
    env_file: Path = tmp_path / ".env"
    env_file.write_text("BELI_EMAIL=from-file@example.com\nBELI_PASSWORD=p\n")
    monkeypatch.setenv("BELI_EMAIL", "exported@example.com")

    load_env_file(env_file)
    credentials: PasswordCredentials | None = credentials_from_env()
    assert credentials is not None
    assert credentials.email == "exported@example.com"


def test_phone_only_env_file_is_accepted(tmp_path: Path) -> None:
    env_file: Path = tmp_path / ".env"
    env_file.write_text("BELI_PHONE=+14155551234\nBELI_PASSWORD=p\n")

    load_env_file(env_file)
    credentials: PasswordCredentials | None = credentials_from_env()
    assert credentials is not None
    assert credentials.to_login_body() == {"phone_no": "+14155551234", "password": "p"}


def test_example_file_ships_no_real_password() -> None:
    """.env.example is committed, so it must never carry a usable secret."""
    example: Path = Path(__file__).resolve().parents[1] / ".env.example"
    assert example.is_file()
    assert "BELI_PASSWORD=\n" in example.read_text()
