"""Where the CLI keeps its state: one fixed, per-user directory.

Everything lives under one folder so the CLI behaves identically no matter
which directory an agent runs it from — the earlier layout looked for
`.beli-tokens.json` in the current directory, so running from anywhere else
silently lost the session.

    ~/.local/share/beli/          ($XDG_DATA_HOME/beli, or $BELI_HOME)
        tokens.json               access/refresh pair, 0600
        account.json              which identifier to log in with (not secret)
        beli.db                   the local SQLite snapshot
        sync.lock                 held while a sync is writing

The password is not here; it lives in the OS keychain (see `credentials.py`).
`BELI_HOME` overrides the location, which is how tests isolate themselves.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

STATE_DIR_MODE: Final = 0o700


@dataclass(frozen=True)
class StatePaths:
    """Resolved file locations inside the state directory."""

    root: Path

    @property
    def tokens(self) -> Path:
        return self.root / "tokens.json"

    @property
    def account(self) -> Path:
        return self.root / "account.json"

    @property
    def database(self) -> Path:
        return self.root / "beli.db"

    @property
    def sync_lock(self) -> Path:
        return self.root / "sync.lock"


def state_paths() -> StatePaths:
    """Resolve the state directory, creating it owner-only if missing."""
    override: str | None = os.environ.get("BELI_HOME")
    xdg_data_home: str | None = os.environ.get("XDG_DATA_HOME")
    if override:
        root = Path(override).expanduser()
    elif xdg_data_home:
        root = Path(xdg_data_home).expanduser() / "beli"
    else:
        root = Path.home() / ".local" / "share" / "beli"

    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, STATE_DIR_MODE)
    return StatePaths(root=root)
