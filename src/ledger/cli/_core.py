"""Shared machinery of the ``ledger`` command: exit codes, error reporting, file formats.

Exit codes (stable; scripts depend on them):

====  =====================================================================================
0     success
1     runtime or provider error: unreadable or malformed input file, a provider or database
      failure, a conflict, a stored run that does not reproduce because the given files are
      not the run's inputs
2     usage error: unknown option, missing argument, conflicting options (reported by click)
3     configuration error: malformed setting, rule set or mapping profile; a capability the
      command needs is not configured
4     defect: an internal invariant failed (independent validation, audit chain, determinism);
      always a bug, never a property of the input
====  =====================================================================================

Text output is deterministic: no timestamps, no timings unless a flag asks for them, and every
listing in a documented order, so two runs over the same files print the same bytes.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, NoReturn

import click

from ledger.canonical import to_canonical
from ledger.codec import DecodeError, decode
from ledger.errors import ConfigurationError, DefectError, InputError, LedgerError, MoneyError
from ledger.money import Money

EXIT_OK: Final = 0
EXIT_RUNTIME: Final = 1
EXIT_USAGE: Final = 2
EXIT_CONFIGURATION: Final = 3
EXIT_DEFECT: Final = 4


def exit_code_for(exc: BaseException) -> int:
    """Exit code for an exception that escaped a command."""
    if isinstance(exc, DefectError):
        return EXIT_DEFECT
    if isinstance(exc, ConfigurationError):
        return EXIT_CONFIGURATION
    if isinstance(exc, LedgerError | OSError):
        return EXIT_RUNTIME
    # Anything else is a programming error in ledger itself.
    return EXIT_DEFECT


def report_error(exc: BaseException) -> None:
    """One diagnostic block on stderr: code, message, and details when there are any."""
    if isinstance(exc, LedgerError):
        click.echo(f"error [{exc.code}]: {exc.message}", err=True)
        for key in sorted(exc.details):
            value = exc.details[key]
            if value is None:
                continue
            text = json.dumps(to_plain_json(value), sort_keys=True, ensure_ascii=False)
            click.echo(f"  {key}: {text}", err=True)
    elif isinstance(exc, OSError):
        target = f" ({exc.filename})" if exc.filename else ""
        click.echo(f"error [os_error]: {exc.strerror or exc}{target}", err=True)
    else:
        click.echo(f"error [defect]: unexpected {type(exc).__name__}: {exc}", err=True)


def to_plain_json(value: Any) -> Any:
    try:
        return to_canonical(value)
    except TypeError:
        return str(value)


class LedgerGroup(click.Group):
    """A click group that turns ledger errors into documented exit codes.

    Usage errors stay with click (exit 2). Every other failure is reported once on stderr and
    mapped by ``exit_code_for``. Nested groups are covered because the outermost group's
    ``invoke`` wraps the whole dispatch.
    """

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except (click.exceptions.Exit, click.ClickException, click.exceptions.Abort):
            raise
        except Exception as exc:
            report_error(exc)
            raise click.exceptions.Exit(exit_code_for(exc)) from exc


def fail(code: int, message: str) -> NoReturn:
    """Stop the command with ``code`` after printing ``message`` on stderr."""
    click.echo(message, err=True)
    raise click.exceptions.Exit(code)


# ============================================================================================
# JSON files
# ============================================================================================


def _reject_float(text: str) -> Decimal:
    raise ValueError(f"binary float literal {text!r} (amounts are integers or decimal strings)")


def read_json_as[T](tp: type[T], path: Path, what: str) -> T:
    """Decode a canonical-structure JSON file into ``tp``; InputError names the file."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_float=_reject_float)
    except OSError as exc:
        raise InputError(f"{path}: cannot read {what}: {exc.strerror or exc}") from exc
    except ValueError as exc:
        raise InputError(f"{path}: not a JSON {what}: {exc}") from exc
    try:
        return decode(tp, raw)
    except (DecodeError, MoneyError, ValueError, TypeError) as exc:
        raise InputError(f"{path}: not a valid {what}: {exc}") from exc


def json_text(value: Any) -> str:
    """Stable pretty JSON of the canonical structure of ``value`` (sorted keys, LF ending)."""
    return json.dumps(to_canonical(value), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_text_atomic(path: Path, text: str) -> None:
    """Write via a temporary file in the same directory and rename, so a reader never sees a
    half-written result."""
    directory = path.parent if str(path.parent) else Path()
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def emit(text: str) -> None:
    """Write command output to stdout exactly as given."""
    sys.stdout.write(text)
    sys.stdout.flush()


# ============================================================================================
# Formatting
# ============================================================================================


def fmt_money(value: Money) -> str:
    try:
        return value.format()
    except MoneyError:
        return f"{value.minor} minor units {value.currency}"


def fmt_signed_money(value: Money) -> str:
    text = fmt_money(abs(value))
    return f"-{text}" if value.minor < 0 else f"+{text}"


def fmt_bits(millibits: int | None) -> str:
    """Millibits as signed bits with three decimals (integer arithmetic, no float)."""
    if millibits is None:
        return "-"
    sign = "-" if millibits < 0 else "+"
    magnitude = abs(millibits)
    return f"{sign}{magnitude // 1000}.{magnitude % 1000:03d}"


def fmt_decimal(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return format(value.normalize(), "f") if value != 0 else "0"


def table(header: Sequence[str], rows: Sequence[Sequence[str]], *, indent: str = "  ") -> str:
    """Left-aligned fixed-width columns; the last column is not padded."""
    widths = [len(h) for h in header]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = []
    for row in (header, *rows):
        cells = [cell if i == len(row) - 1 else cell.ljust(widths[i]) for i, cell in enumerate(row)]
        lines.append((indent + "  ".join(cells)).rstrip())
    return "\n".join(lines) + "\n"


def short_id(identifier: str, width: int = 12) -> str:
    """``txn_0123456789abcdef...`` -> ``txn_01234567`` for tables; full ids appear in details."""
    prefix, sep, rest = identifier.partition("_")
    if not sep:
        return identifier[:width]
    return f"{prefix}_{rest[: max(width - len(prefix) - 1, 6)]}"
