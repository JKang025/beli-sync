"""Command-line entry points: `login`, `verify`, `pull`.

`verify` is the one that matters while the API is still being confirmed. It
exercises every endpoint we depend on against the live backend and reports the
numbers that decide the rest of the pipeline's design — above all, what share
of rated venues already carry a Google Place ID.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import typer

from .auth import (
    PasswordCredentials,
    TokenPair,
    credentials_from_env,
    read_tokens,
    write_tokens,
)
from .client import BeliClient, to_ranked_places
from .config import CATEGORY_LABELS, DEFAULT_TOKEN_PATH
from .errors import BeliError
from .models import RankedPlace
from .transport import ThrottledTransport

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


def _load_client(transport: ThrottledTransport, token_path: Path) -> BeliClient:
    """Build a client from stored tokens, failing clearly if there are none."""
    stored: TokenPair | None = read_tokens(token_path)
    if stored is None:
        raise typer.BadParameter(
            f"No tokens at {token_path}. Run `belisync login` first."
        )
    return BeliClient(transport, tokens=stored)


@app.command()
def login(tokens: TokenPathOption = DEFAULT_TOKEN_PATH) -> None:
    """Exchange a password for a stored token pair.

    Credentials come from BELI_EMAIL (or BELI_PHONE) plus BELI_PASSWORD, or
    from an interactive prompt. The password is used once and never written to
    disk; only the resulting tokens are stored, owner-readable only.
    """
    from_env: PasswordCredentials | None = credentials_from_env()
    credentials: PasswordCredentials = from_env or _prompt_for_credentials()

    with ThrottledTransport() as transport:
        client = BeliClient(transport)
        try:
            minted: TokenPair = client.login(credentials)
        except BeliError as error:
            typer.secho(f"Login failed: {error}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
        write_tokens(tokens, minted)

    source: str = "environment" if from_env else "prompt"
    typer.secho(
        f"Logged in using credentials from the {source}. "
        f"Tokens saved to {tokens} (owner-only). Your password was not saved.",
        fg=typer.colors.GREEN,
    )
    typer.echo("The refresh token is valid for ~7 days of unattended runs.")


def _prompt_for_credentials() -> PasswordCredentials:
    """Collect credentials interactively, refusing to echo the password."""
    if not sys.stdin.isatty():
        raise typer.BadParameter(
            "No credentials in the environment and no terminal to prompt from. "
            "Set BELI_EMAIL (or BELI_PHONE) and BELI_PASSWORD, or run interactively."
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
            _run_verification(client, out, dump_raw)
        except BeliError as error:
            typer.secho(f"\nVerification failed: {error}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from None
        # Refreshing rotates the access token; persist so the next run starts warm.
        write_tokens(tokens, client.tokens)


def _run_verification(client: BeliClient, out: Path, dump_raw: bool) -> None:
    typer.secho("Authenticating…", bold=True)
    profile: dict[str, Any] = client.logged_in_profile()
    typer.secho(f"  auth ok — account uuid {client.user_id}", fg=typer.colors.GREEN)
    typer.echo(f"  /api/user/logged-in/ returned {len(profile)} fields")

    typer.secho("\nFetching rankings…", bold=True)
    raw_by_category: dict[str, list[dict[str, Any]]] = {}
    for category, label in CATEGORY_LABELS.items():
        rows: list[dict[str, Any]] = client.raw_rankings(category)
        raw_by_category[category] = rows
        typer.echo(f"  {category} ({label}): {len(rows)} rated")

    typer.secho("\nFetching bookmarks…", bold=True)
    bookmarks: list[dict[str, Any]] = client.raw_bookmarks()
    typer.echo(f"  /api/get-bookmark/: {len(bookmarks)} want-to-try")

    places: list[RankedPlace] = to_ranked_places(raw_by_category)
    _report_coverage(places)

    out.mkdir(parents=True, exist_ok=True)
    export_path: Path = out / "beli_ranked.json"
    export_path.write_text(
        json.dumps([place.model_dump() for place in places], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    typer.secho(f"\nWrote {len(places)} normalized rows to {export_path}", fg=typer.colors.GREEN)

    if dump_raw:
        raw_dir: Path = out / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        for category, rows in raw_by_category.items():
            (raw_dir / f"ranking_{category}.json").write_text(
                json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        (raw_dir / "bookmarks.json").write_text(
            json.dumps(bookmarks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        # Raw dumps hold the account's full rating history; keep them private.
        os.chmod(raw_dir, 0o700)
        typer.echo(f"Raw responses dumped to {raw_dir}/ for schema inspection")


def _report_coverage(places: list[RankedPlace]) -> None:
    """Report the two field-coverage numbers that drive the pipeline design."""
    typer.secho("\nField coverage", bold=True)
    total: int = len(places)
    if total == 0:
        typer.secho("  no rated places returned — nothing to measure", fg=typer.colors.YELLOW)
        return

    with_place_id: int = sum(1 for place in places if place.google_place_id)
    with_coordinates: int = sum(1 for place in places if place.latitude is not None)
    place_id_share: float = 100.0 * with_place_id / total
    coordinate_share: float = 100.0 * with_coordinates / total

    typer.echo(f"  total rated places:      {total}")
    typer.echo(f"  google_place_id present: {with_place_id}/{total} ({place_id_share:.1f}%)")
    typer.echo(f"  coordinates present:     {with_coordinates}/{total} ({coordinate_share:.1f}%)")

    unresolved: int = total - with_place_id
    if unresolved == 0:
        typer.secho(
            "  every rated place carries a Google Place ID — no entity resolution needed",
            fg=typer.colors.GREEN,
        )
    else:
        typer.secho(
            f"  {unresolved} place(s) need resolution to a Google Place ID",
            fg=typer.colors.YELLOW,
        )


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
    (out / "beli_ranked.json").write_text(
        json.dumps([place.model_dump() for place in places], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    typer.echo(f"Exported {len(places)} ranked places to {out / 'beli_ranked.json'}")


if __name__ == "__main__":
    app()
