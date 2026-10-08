"""Command-line entry points: `login`, `verify`, `pull`.

Credentials are read from a `.env` file in the working directory, with the real
environment taking precedence. `verify` is the command that matters while the
API is still being confirmed: it exercises every endpoint we depend on against
the live backend and reports the numbers that decide the rest of the pipeline's
design — above all, what share of rated venues already carry a Google Place ID.
"""

from __future__ import annotations

import getpass
import json
import sys
from pathlib import Path
from typing import Annotated

import typer

from .auth import (
    CredentialConfigError,
    PasswordCredentials,
    TokenPair,
    credentials_from_env,
    read_tokens,
    write_tokens,
)
from .client import BeliClient, to_ranked_places
from .config import DEFAULT_TOKEN_PATH
from .env import load_env_file
from .errors import BeliError
from .models import RankedPlace
from .transport import ThrottledTransport
from .verification import VerificationReport, render_report, run_verification, write_artifacts

app = typer.Typer(
    add_completion=False,
    help="Read a Beli account through its unofficial API.",
    no_args_is_help=True,
)

TokenPathOption = Annotated[
    Path, typer.Option("--tokens", help="Where the access/refresh pair is stored.")
]
OutputDirOption = Annotated[
    Path, typer.Option("--out", help="Directory for exported data and raw dumps.")
]


@app.callback()
def main() -> None:
    """Load `.env` before any command runs, so every command sees the same config."""
    load_env_file()


def _load_client(transport: ThrottledTransport, token_path: Path) -> BeliClient:
    """Build a client from stored tokens, failing clearly if there are none."""
    stored: TokenPair | None = read_tokens(token_path)
    if stored is None:
        raise typer.BadParameter(f"No tokens at {token_path}. Run `belisync login` first.")
    return BeliClient(transport, tokens=stored)


def _prompt_for_credentials() -> PasswordCredentials:
    """Collect credentials interactively, refusing to echo the password."""
    if not sys.stdin.isatty():
        raise typer.BadParameter(
            "No credentials found and no terminal to prompt from. Put BELI_EMAIL "
            "(or BELI_PHONE) and BELI_PASSWORD in .env, or run interactively."
        )
    identifier: str = input("Beli email or phone (with +country code): ").strip()
    password: str = getpass.getpass("Beli password (not echoed, not stored): ")
    if not identifier or not password:
        raise typer.BadParameter("Both an identifier and a password are required.")
    looks_like_phone: bool = identifier.startswith("+")
    return PasswordCredentials(
        password=password,
        email=None if looks_like_phone else identifier,
        phone_no=identifier if looks_like_phone else None,
    )


@app.command()
def login(tokens: TokenPathOption = DEFAULT_TOKEN_PATH) -> None:
    """Exchange a password for a stored token pair.

    Credentials come from `.env` (BELI_EMAIL or BELI_PHONE, plus BELI_PASSWORD)
    or an interactive prompt. The password is used once and never written to
    disk; only the resulting tokens are stored, owner-readable only.
    """
    try:
        from_env: PasswordCredentials | None = credentials_from_env()
    except CredentialConfigError as error:
        raise typer.BadParameter(str(error)) from None
    credentials: PasswordCredentials = from_env or _prompt_for_credentials()

    with ThrottledTransport() as transport:
        client = BeliClient(transport)
        identifier_kind: str = "email" if credentials.email else "phone"
        try:
            minted: TokenPair = client.login(credentials)
        except BeliError as error:
            typer.secho(f"Login failed ({identifier_kind}): {error}", fg=typer.colors.RED, err=True)
            if not credentials.phone_no:
                # Two of the three reference implementations report that phone is
                # the only identifier Beli's login serializer honours.
                typer.secho(
                    "\nTwo of three reference implementations say Beli logs in by "
                    "phone only. Set BELI_PHONE in .env (it takes precedence):\n"
                    "  BELI_PHONE=+14155551234\n"
                    "If phone also fails, this account probably has no password set "
                    "-- see the mitmproxy fallback in the README.\n"
                    "Beli throttles repeated logins, so wait a moment before retrying.",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
            raise typer.Exit(1) from None
        write_tokens(tokens, minted)

    source: str = "the environment" if from_env else "the prompt"
    typer.secho(
        f"Logged in using credentials from {source}. Tokens saved to {tokens} "
        "(owner-only). Your password was not saved.",
        fg=typer.colors.GREEN,
    )
    typer.echo("The refresh token is valid for ~7 days of unattended runs.")


@app.command()
def verify(
    tokens: TokenPathOption = DEFAULT_TOKEN_PATH,
    out: OutputDirOption = Path("data"),
    dump_raw: Annotated[
        bool, typer.Option("--dump-raw/--no-dump-raw", help="Write raw JSON responses.")
    ] = True,
) -> None:
    """Exercise every endpoint we depend on and report what came back.

    This is the confirmation step for the reverse-engineered contract: it
    proves auth, pagination and the ranking shape still work, and measures
    Google Place ID coverage, which determines how much entity resolution the
    pipeline actually has to do.
    """
    with ThrottledTransport() as transport:
        client: BeliClient = _load_client(transport, tokens)
        try:
            report: VerificationReport = run_verification(client)
        except BeliError as error:
            typer.secho(f"Verification failed: {error}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
        # Verification may have rotated the access token; persist so the next
        # run starts with a warm one.
        write_tokens(tokens, client.tokens)

    for line in render_report(report):
        typer.echo(line)

    written: list[Path] = write_artifacts(report, out, dump_raw)
    typer.secho(
        f"\nWrote {report.total_rated} normalized rows to {written[0]}", fg=typer.colors.GREEN
    )
    if len(written) > 1:
        typer.echo(f"Raw responses dumped to {written[1]}/ for schema inspection")


@app.command()
def pull(
    tokens: TokenPathOption = DEFAULT_TOKEN_PATH,
    out: OutputDirOption = Path("data"),
) -> None:
    """Export the account's rankings to data/beli_ranked.json without the report."""
    with ThrottledTransport() as transport:
        client: BeliClient = _load_client(transport, tokens)
        try:
            places: list[RankedPlace] = to_ranked_places(client.all_raw_rankings())
        except BeliError as error:
            typer.secho(f"Pull failed: {error}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
        write_tokens(tokens, client.tokens)

    out.mkdir(parents=True, exist_ok=True)
    export_path: Path = out / "beli_ranked.json"
    export_path.write_text(
        json.dumps([place.model_dump() for place in places], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    typer.echo(f"Exported {len(places)} ranked places to {export_path}")


if __name__ == "__main__":
    app()
