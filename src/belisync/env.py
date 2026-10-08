"""Loading credentials from a `.env` file.

Beli is app-only, so there is no browser session to borrow: a real account
email-or-phone and password are the only way in. Keeping them in a gitignored
`.env` beats shell exports because they survive a new terminal and cannot leak
into shell history.

Precedence is the usual one: a variable already set in the real environment
wins over the file, so CI or a one-off `BELI_EMAIL=... ` prefix still overrides.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from dotenv import load_dotenv

DEFAULT_ENV_FILENAME: Final = ".env"


def load_env_file(path: Path | None = None) -> Path | None:
    """Load `.env` into the process environment, returning the file used.

    Returns None when no file was found — callers treat that as "fall back to
    the real environment or an interactive prompt" rather than an error, since
    a stored refresh token makes credentials unnecessary most of the time.
    """
    candidate: Path = path or Path(DEFAULT_ENV_FILENAME)
    if not candidate.is_file():
        return None
    # override=False: a variable already exported wins over the file.
    load_dotenv(candidate, override=False)
    return candidate
