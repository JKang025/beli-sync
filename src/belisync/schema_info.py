"""What `beli schema` returns: the CLI describing itself to an agent.

Commands and options are read from the live command tree rather than written
out by hand, so the description cannot drift from what the CLI actually
accepts. Table documentation comes from `store.TABLE_DOCS`, which is kept
beside the DDL for the same reason.

The tree is inspected by duck typing (`.commands`, `.params`,
`param_type_name`) rather than `isinstance` checks: typer vendors its own
private copy of click, so its objects are not `click.Command` instances and
importing that private module would break on the next typer release.
"""

from __future__ import annotations

from typing import Any

from .config import CATEGORY_LABELS
from .output import ExitCode
from .store import TABLE_DOCS
from .sync import MAX_SNAPSHOT_AGE

EXIT_CODE_MEANINGS: dict[ExitCode, str] = {
    ExitCode.OK: "Success.",
    ExitCode.UNEXPECTED: "Unexpected failure; the message says what happened.",
    ExitCode.USAGE: "Invalid arguments, or invalid SQL for `beli sql`. Fix the call.",
    ExitCode.AUTH_REQUIRED: "No usable login. Ask the user to run `beli auth login`; do not retry.",
    ExitCode.UNAVAILABLE: "Beli is throttling, down, or unreachable. Retry in a minute.",
    ExitCode.CONTRACT: "Beli's API changed. The CLI needs updating; do not retry.",
    ExitCode.NOT_FOUND: "No place matched, or the name matched several (candidates in error.details).",
}


def describe(root: Any) -> dict[str, Any]:
    """The full self-description: commands, tables, exit codes, conventions."""
    return {
        "commands": _describe_group(root, prefix="beli"),
        "tables": TABLE_DOCS,
        "exit_codes": {str(int(code)): meaning for code, meaning in EXIT_CODE_MEANINGS.items()},
        "categories": CATEGORY_LABELS,
        "conventions": {
            "output": "Success: JSON on stdout, {ok, command, data, meta}. "
                      "Failure: JSON on stderr, {ok: false, command, error: {type, message, hint}}.",
            "freshness": f"Query commands sync from Beli automatically when the local snapshot "
                         f"is missing or older than {int(MAX_SNAPSHOT_AGE.total_seconds() // 3600)} "
                         f"hours; --refresh forces it. meta.synced_at says how old the data is.",
            "stale_fallback": "If an automatic sync fails but a snapshot exists, the command still "
                              "answers from it and explains in meta.warnings.",
            "sql": "`beli sql` runs one read-only statement. Extra function: "
                   "distance_km(lat1, lng1, lat2, lng2). JSON columns work with json_each().",
            "scores": "Output rounds scores to one decimal, as the Beli app shows them. "
                      "Filters and sorts use the exact value stored in SQL.",
            "identity": "Every place has beli_id (Beli) and place_id (Google Place ID). "
                        "A place rated in two categories is one place with two ratings.",
        },
    }


def _describe_group(group: Any, prefix: str) -> list[dict[str, Any]]:
    """Walk a command group; a sub-group is anything with its own `.commands`."""
    described: list[dict[str, Any]] = []
    for name, command in sorted(group.commands.items()):
        path: str = f"{prefix} {name}"
        if getattr(command, "commands", None):
            described.extend(_describe_group(command, path))
        else:
            described.append(_describe_command(command, path))
    return described


def _describe_command(command: Any, path: str) -> dict[str, Any]:
    arguments: list[dict[str, Any]] = []
    options: list[dict[str, Any]] = []
    for param in command.params:
        if param.param_type_name == "argument":
            arguments.append({"name": param.name, "required": param.required})
        elif param.param_type_name == "option" and param.name != "help":
            options.append(_describe_option(param))
    help_text: str = (command.help or "").strip().split("\n\n")[0].replace("\n", " ")
    return {"command": path, "summary": help_text, "arguments": arguments, "options": options}


def _describe_option(option: Any) -> dict[str, Any]:
    described: dict[str, Any] = {
        "flags": [*option.opts, *option.secondary_opts],
        "help": option.help or "",
        "type": "flag" if option.is_flag else option.type.name,
    }
    choices: Any = getattr(option.type, "choices", None)
    if choices:
        described["choices"] = [getattr(choice, "value", choice) for choice in choices]
    if option.multiple:
        described["repeatable"] = True
    if option.default not in (None, False, ()) and not option.is_flag:
        described["default"] = option.default.value if hasattr(option.default, "value") else option.default
    return described
