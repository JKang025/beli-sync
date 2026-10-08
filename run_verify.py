#!/usr/bin/env python3
"""Confirm the Beli unofficial API against a real account, end to end.

Reads credentials from `.env`, logs in (or reuses a stored refresh token),
calls every endpoint the pipeline depends on, prints a report, and writes the
normalized export plus raw responses to `data/`.

    uv run python run_verify.py

`.env` needs one identifier and a password:

    BELI_EMAIL=you@example.com     # or BELI_PHONE=+14155551234
    BELI_PASSWORD=...

The password is used once to mint tokens and is never written to disk. After
the first run, `.beli-tokens.json` holds a refresh token good for ~7 days, so
subsequent runs do not touch the password at all.
"""

from __future__ import annotations

import sys
from pathlib import Path

from belisync.auth import (
    CredentialConfigError,
    PasswordCredentials,
    TokenPair,
    credentials_from_env,
    read_tokens,
    refresh_token_from_env,
    write_tokens,
)
from belisync.client import BeliClient
from belisync.config import DEFAULT_TOKEN_PATH
from belisync.env import load_env_file
from belisync.errors import BeliAuthError, BeliError
from belisync.transport import ThrottledTransport
from belisync.verification import VerificationReport, render_report, run_verification, write_artifacts

OUTPUT_DIR = Path("data")


def authenticate(transport: ThrottledTransport, token_path: Path) -> BeliClient:
    """Return an authenticated client, preferring stored tokens over the password.

    Order matters for throttling: Beli rate-limits repeated logins, so a stored
    refresh token is always tried first and the password is only spent when
    there is nothing on disk or the refresh token has died.
    """
    stored: TokenPair | None = read_tokens(token_path)
    if stored is not None:
        client = BeliClient(transport, tokens=stored)
        try:
            client.refresh()
            print(f"Reusing stored refresh token from {token_path}")
            return client
        except BeliAuthError:
            print(f"Stored refresh token in {token_path} is dead; trying other credentials")

    # A token captured from the app bypasses password login entirely, which
    # matters for accounts that never had a password to begin with.
    seeded: TokenPair | None = refresh_token_from_env()
    if seeded is not None:
        seeded_client = BeliClient(transport, tokens=seeded)
        seeded_client.refresh()
        print("Authenticated with BELI_REFRESH_TOKEN from the environment")
        return seeded_client

    try:
        credentials: PasswordCredentials | None = credentials_from_env()
    except CredentialConfigError as error:
        raise SystemExit(str(error)) from None
    if credentials is None:
        raise SystemExit(
            "No credentials found. Create a .env file containing:\n"
            "  BELI_PHONE=+14155551234        # or BELI_EMAIL=you@example.com\n"
            "  BELI_PASSWORD=...\n"
            "See .env.example."
        )

    fresh_client = BeliClient(transport)
    fresh_client.login(credentials)
    identifier: str = credentials.email or credentials.phone_no or "<unknown>"
    print(f"Logged in as {identifier}")
    return fresh_client


def main() -> int:
    env_path: Path | None = load_env_file()
    print(f"Loaded credentials from {env_path}" if env_path else "No .env found; using environment")

    token_path: Path = DEFAULT_TOKEN_PATH
    with ThrottledTransport() as transport:
        try:
            client: BeliClient = authenticate(transport, token_path)
            # Persist immediately: the login or refresh above is the expensive,
            # rate-limited part and should survive a later failure.
            write_tokens(token_path, client.tokens)

            print("\nCalling endpoints (requests are paced ~400ms apart)…\n")
            report: VerificationReport = run_verification(client)
            write_tokens(token_path, client.tokens)
        except BeliError as error:
            print(f"\nFailed: {error}", file=sys.stderr)
            print(
                "An unexpected failure here usually means Beli changed something, "
                "not that your account is wrong.",
                file=sys.stderr,
            )
            return 1

    for line in render_report(report):
        print(line)

    written: list[Path] = write_artifacts(report, OUTPUT_DIR, dump_raw=True)
    print(f"\nWrote {report.total_rated} normalized rows to {written[0]}")
    if len(written) > 1:
        print(f"Raw responses dumped to {written[1]}/ for schema inspection")
    return 0


if __name__ == "__main__":
    sys.exit(main())
