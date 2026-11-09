"""Long-lived login credentials, so the CLI can re-authenticate by itself.

Why this exists
---------------
Beli's refresh token lasts 7 days from login and is never extended, so a
session dies weekly no matter how often it is used. For an agent to "just call
the CLI", the CLI must be able to log in again without a human — which means
remembering the password somewhere.

Storage split
-------------
  * the identifier (email or phone) goes in `account.json` in the state dir —
    it is not secret, and the CLI needs it to know which keychain entry to read;
  * the password goes in the OS keychain via `keyring` (macOS Keychain here),
    under service `beli-cli` and the identifier as the account name. It is
    never written to a plain file.

Nothing in this module talks to Beli; it only stores and retrieves.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Final

import keyring
import keyring.errors

from .auth import PasswordCredentials
from .paths import StatePaths

KEYRING_SERVICE: Final = "beli-cli"


class CredentialStoreError(Exception):
    """The OS keychain was unavailable or refused the operation."""


def save_credentials(paths: StatePaths, credentials: PasswordCredentials) -> str:
    """Store the password in the keychain and the identifier beside it.

    Returns the identifier that was stored, for display.
    """
    identifier: str = credentials.phone_no or credentials.email or ""
    if not identifier:
        raise CredentialStoreError("Credentials carry no email or phone to store under")
    kind: str = "phone" if credentials.phone_no else "email"
    try:
        keyring.set_password(KEYRING_SERVICE, identifier, credentials.password)
    except keyring.errors.KeyringError as exc:
        raise CredentialStoreError(f"Could not write to the OS keychain: {exc}") from exc
    _write_account(paths.account, identifier, kind)
    return identifier


def load_credentials(paths: StatePaths) -> PasswordCredentials | None:
    """Rebuild credentials from the keychain, or None if none were saved."""
    account: dict[str, str] | None = _read_account(paths.account)
    if account is None:
        return None
    identifier, kind = account["identifier"], account["kind"]
    try:
        password: str | None = keyring.get_password(KEYRING_SERVICE, identifier)
    except keyring.errors.KeyringError as exc:
        raise CredentialStoreError(f"Could not read from the OS keychain: {exc}") from exc
    if not password:
        return None
    if kind == "phone":
        return PasswordCredentials(password=password, phone_no=identifier)
    return PasswordCredentials(password=password, email=identifier)


def stored_identifier(paths: StatePaths) -> str | None:
    """The identifier a login is stored for, without touching the keychain."""
    account: dict[str, str] | None = _read_account(paths.account)
    return account["identifier"] if account else None


def forget_credentials(paths: StatePaths) -> None:
    """Remove the keychain entry and the account file, if present."""
    account: dict[str, str] | None = _read_account(paths.account)
    if account is not None:
        try:
            keyring.delete_password(KEYRING_SERVICE, account["identifier"])
        except keyring.errors.PasswordDeleteError:
            pass  # already absent: the goal state
        except keyring.errors.KeyringError as exc:
            raise CredentialStoreError(f"Could not delete from the OS keychain: {exc}") from exc
    paths.account.unlink(missing_ok=True)


def _write_account(path: Path, identifier: str, kind: str) -> None:
    path.write_text(json.dumps({"identifier": identifier, "kind": kind}) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _read_account(path: Path) -> dict[str, str] | None:
    if not path.exists():
        return None
    try:
        stored: object = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if not isinstance(stored, dict):
        return None
    identifier, kind = stored.get("identifier"), stored.get("kind")
    if not isinstance(identifier, str) or kind not in ("email", "phone"):
        return None
    return {"identifier": identifier, "kind": kind}
