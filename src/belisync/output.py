"""The CLI's output contract, which agents depend on.

Success: one JSON object on stdout, exit 0.

    {"ok": true, "command": "places", "data": ..., "meta": {...}}

`meta` always carries the snapshot's `synced_at` and age when the command read
the snapshot, plus a `warnings` list (e.g. "sync failed, serving the previous
snapshot") that is empty when nothing went wrong.

Failure: one JSON object on stderr, and an exit code chosen so an agent can
decide what to do without parsing the message:

    {"ok": false, "command": "...", "error": {"type", "message", "hint", ...}}

JSON is indented when stdout is a terminal (a human is reading) and compact
otherwise (an agent is reading); the content is identical either way.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, NoReturn

from .credentials import CredentialStoreError
from .errors import (
    AuthRequiredError,
    BeliAuthError,
    BeliBadRequestError,
    BeliContractError,
    BeliError,
    BeliForbiddenError,
    BeliThrottledError,
    BeliUnreachableError,
)


class ExitCode(IntEnum):
    """Process exit codes. Documented in `beli schema` and AGENTS.md."""

    OK = 0
    UNEXPECTED = 1
    USAGE = 2           # bad arguments (also what typer/click use)
    AUTH_REQUIRED = 3   # the user must run `beli auth login`; do not retry
    UNAVAILABLE = 4     # Beli throttled or temporarily down; retry later
    CONTRACT = 5        # Beli's API changed; the CLI needs fixing
    NOT_FOUND = 6       # the query matched nothing, or ambiguously many


@dataclass
class CliFailure(Exception):
    """A failure with everything needed to render it for an agent."""

    error_type: str
    message: str
    exit_code: ExitCode
    hint: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _dump(payload: dict[str, Any], stream: Any) -> None:
    indent: int | None = 2 if stream.isatty() else None
    separators: tuple[str, str] = (", ", ": ") if indent else (",", ":")
    stream.write(json.dumps(payload, indent=indent, separators=separators, ensure_ascii=False))
    stream.write("\n")


def emit(command: str, data: Any, meta: dict[str, Any] | None = None) -> None:
    """Write a success envelope to stdout."""
    _dump({"ok": True, "command": command, "data": data, "meta": meta or {}}, sys.stdout)


def emit_failure(command: str, failure: CliFailure) -> NoReturn:
    """Write a failure envelope to stderr and exit with its code."""
    error: dict[str, Any] = {"type": failure.error_type, "message": failure.message}
    if failure.hint:
        error["hint"] = failure.hint
    if failure.details:
        error["details"] = failure.details
    _dump({"ok": False, "command": command, "error": error}, sys.stderr)
    raise SystemExit(int(failure.exit_code))


def failure_from(exc: Exception) -> CliFailure:
    """Translate an internal exception into the failure an agent should see.

    Order matters: the subclasses are checked before their parents.
    """
    if isinstance(exc, CliFailure):
        return exc
    if isinstance(exc, (AuthRequiredError, BeliAuthError)):
        return CliFailure(
            "auth_required", str(exc), ExitCode.AUTH_REQUIRED,
            hint="Ask the user to run `beli auth login`. Retrying will not help.",
        )
    if isinstance(exc, CredentialStoreError):
        return CliFailure(
            "credential_store", str(exc), ExitCode.AUTH_REQUIRED,
            hint="The OS keychain refused access. Ask the user to run `beli auth login`.",
        )
    if isinstance(exc, (BeliThrottledError, BeliUnreachableError)):
        return CliFailure(
            "unavailable", str(exc), ExitCode.UNAVAILABLE,
            hint="Beli is throttling or temporarily down. Retry in a minute.",
        )
    if isinstance(exc, BeliForbiddenError):
        return CliFailure(
            "contract_changed", str(exc), ExitCode.CONTRACT,
            hint="Beli rejected the client's headers; its API likely changed.",
        )
    if isinstance(exc, (BeliBadRequestError, BeliContractError)):
        return CliFailure(
            "contract_changed", str(exc), ExitCode.CONTRACT,
            hint="Beli's unofficial API no longer matches what the CLI expects. "
                 "The CLI needs updating; retrying will not help.",
        )
    if isinstance(exc, BeliError):
        return CliFailure("beli_error", str(exc), ExitCode.UNEXPECTED)
    return CliFailure("unexpected", f"{type(exc).__name__}: {exc}", ExitCode.UNEXPECTED)
