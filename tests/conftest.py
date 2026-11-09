"""Shared fixtures. Every test is isolated from the real machine.

Three autouse guards, because the CLI deliberately reaches for real state:

  * the working directory is a temp dir — `beli auth login` reads `.env` from
    the current directory, and this repo's `.env` holds a real password;
  * BELI_HOME points at a temp state dir, so tokens and the snapshot never
    touch ~/.local/share/beli;
  * the keyring backend is an in-memory fake, so nothing reads or writes the
    real macOS Keychain.

The request throttle is also zeroed so multi-request tests do not sleep.
"""

from __future__ import annotations

from pathlib import Path

import keyring
import keyring.errors
import pytest
from keyring.backend import KeyringBackend

import belisync.transport

BELI_ENV_VARS = ("BELI_EMAIL", "BELI_PHONE", "BELI_PASSWORD", "BELI_HOME", "XDG_DATA_HOME")


class MemoryKeyring(KeyringBackend):
    """A keyring backend that lives in a dict for the duration of one test."""

    priority = 1  # type: ignore[assignment]

    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.entries[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.entries:
            raise keyring.errors.PasswordDeleteError("not found")
        del self.entries[(service, username)]


@pytest.fixture(autouse=True)
def no_request_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(belisync.transport, "MIN_REQUEST_SPACING_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def isolated_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Temp cwd, temp BELI_HOME, and no Beli credentials in the environment."""
    for name in BELI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    working_dir: Path = tmp_path / "cwd"
    working_dir.mkdir()
    monkeypatch.chdir(working_dir)
    state_dir: Path = tmp_path / "beli-home"
    monkeypatch.setenv("BELI_HOME", str(state_dir))
    return state_dir


@pytest.fixture(autouse=True)
def memory_keyring() -> MemoryKeyring:
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    return backend
