"""Offline commands: reconcile, explain, diff, rederive, import-check. No database, no network."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import click

from ledger.cli import render
from ledger.cli._core import (
    EXIT_DEFECT,
    EXIT_OK,
    EXIT_RUNTIME,
    emit,
    fmt_money,
    json_text,
    read_json_as,
    write_text_atomic,
)
from ledger.cli.files import (
    engine_input_from_files,
    load_bank_profile,
    load_items_profile,
    profile_kind,
    statement_parser,
)
from ledger.config.ruleset import Ruleset, load_ruleset
from ledger.contracts.engine import MatchMode, PipelineOptions
from ledger.domain import EngineInput, RunResult
from ledger.engine import reconcile as run_engine
from ledger.engine.diff import diff_results, rederive
from ledger.errors import InputError, NotFound
from ledger.money import Money

DEFAULT_RULESET = Path("examples/rulesets/default.toml")

_existing_file = click.Path(exists=True, dir_okay=False, readable=True, path_type=Path)
_output_file = click.Path(dir_okay=False, writable=True, path_type=Path)


def _ruleset(path: Path) -> Ruleset:
    return load_ruleset(path)


def _options(mode: str, abstention: bool) -> PipelineOptions:
    return PipelineOptions(mode=MatchMode(mode), abstention=abstention)


# ============================================================================================
# reconcile
# ============================================================================================


@click.command()
@click.option("--input", "input_path", type=_existing_file, help="Engine input JSON.")
@click.option(
    "--statement",
    "statements",
    type=_existing_file,
    multiple=True,
    help="Bank statement (OFX/QFX, CAMT.053, or CSV with --bank-profile). Repeatable.",
)
@click.option("--bank-profile", type=_existing_file, help="CSV mapping profile for statements.")
@click.option(
    "--items",
    "items",
    type=_existing_file,
    multiple=True,
    help="Open items CSV. Repeatable; pair each with an --items-profile, in order.",
)
@click.option("--items-profile", "items_profiles", type=_existing_file, multiple=True)
@click.option(
    "--ruleset",
    type=_existing_file,
    default=DEFAULT_RULESET,
    show_default=True,
    help="Matching rule set (TOML).",
)
@click.option(
    "--as-of",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Reconciliation date. Default: the input's own as-of, or the latest date in the files.",
)
@click.option(
    "--mode", type=click.Choice([m.value for m in MatchMode]), default=MatchMode.FULL.value
)
@click.option(
    "--no-abstention",
    is_flag=True,
    help="Propose every chosen explanation regardless of score and margin thresholds.",
)
@click.option("--out", type=_output_file, help="Write the run result JSON here.")
@click.option("--save-input", type=_output_file, help="Write the engine input JSON here.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.option("--timings", is_flag=True, help="Include per-stage timings in text output.")
def reconcile(
    *,
    input_path: Path | None,
    statements: tuple[Path, ...],
    bank_profile: Path | None,
    items: tuple[Path, ...],
    items_profiles: tuple[Path, ...],
    ruleset: Path,
    as_of: object,
    mode: str,
    no_abstention: bool,
    out: Path | None,
    save_input: Path | None,
    fmt: str,
    timings: bool,
) -> None:
    """Match bank transactions against open items and print proposals and exceptions.

    Give either --input (an engine input JSON) or --statement/--items files. Nothing is stored;
    the result can be written with --out and examined with `ledger explain`.
    """
    file_mode = bool(statements or items or items_profiles or bank_profile)
    if input_path is not None and file_mode:
        raise click.UsageError("use either --input or --statement/--items, not both")
    if input_path is None and not file_mode:
        raise click.UsageError("give --input, or --statement and --items with --items-profile")
    if len(items) != len(items_profiles):
        raise click.UsageError("each --items file needs exactly one --items-profile, in order")
    as_of_date: date | None = as_of.date() if as_of is not None else None  # type: ignore[attr-defined]

    rules = _ruleset(ruleset)
    warnings: tuple[str, ...] = ()
    if input_path is not None:
        engine_input = read_json_as(EngineInput, input_path, "engine input")
        if as_of_date is not None:
            engine_input = replace(engine_input, as_of=as_of_date)
    else:
        if not statements:
            raise click.UsageError("file mode needs at least one --statement")
        loaded = engine_input_from_files(
            statements,
            bank_profile,
            list(zip(items, items_profiles, strict=True)),
            as_of=as_of_date,
        )
        engine_input, warnings = loaded.engine_input, loaded.warnings
    if save_input is not None:
        write_text_atomic(save_input, json_text(engine_input))

    options = _options(mode, not no_abstention)
    result = run_engine(engine_input, rules, options=options)
    if out is not None:
        write_text_atomic(out, json_text(result))
    if fmt == "json":
        if out is None:
            emit(json_text(result))
        return
    emit(
        render.run_summary(
            result,
            mode=options.mode.value,
            abstention=options.abstention,
            as_of=engine_input.as_of.isoformat(),
            warnings=warnings,
            timings=timings,
        )
    )


# ============================================================================================
# explain
# ============================================================================================


@click.command()
@click.argument("result_path", metavar="RESULT", type=_existing_file)
@click.option("--txn", "txn_id", help="Only the decision about this transaction id.")
def explain(result_path: Path, txn_id: str | None) -> None:
    """Show the evidence behind each proposal and exception of a stored result: the score
    terms with their weights in bits, the margin, and the alternatives."""
    result = read_json_as(RunResult, result_path, "run result")
    proposals = sorted(result.proposals, key=lambda p: p.txn_id)
    exceptions = sorted(result.exceptions, key=lambda e: (e.kind.value, e.exception_id))
    if txn_id is not None:
        proposals = [p for p in proposals if p.txn_id == txn_id]
        exceptions = [e for e in exceptions if txn_id in e.txn_ids]
        if not proposals and not exceptions:
            raise NotFound(f"the result has no proposal or exception for transaction {txn_id}")
    blocks = [render.explain_proposal(p) for p in proposals]
    blocks += [render.explain_exception(e) for e in exceptions]
    emit("\n".join(blocks))


# ============================================================================================
# diff
# ============================================================================================


@click.command()
@click.argument("a", type=_existing_file)
@click.argument("b", type=_existing_file)
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
def diff(a: Path, b: Path, fmt: str) -> None:
    """Compare two run results (proposals keyed by transaction, exceptions by kind and
    subjects). Exit code 0 whether or not they differ; the output says which."""
    run_a = read_json_as(RunResult, a, "run result")
    run_b = read_json_as(RunResult, b, "run result")
    report = diff_results(run_a, run_b)
    emit(json_text(report) if fmt == "json" else render.run_diff(report))


# ============================================================================================
# rederive
# ============================================================================================


@click.command()
@click.option("--input", "input_path", type=_existing_file, required=True)
@click.option("--result", "result_path", type=_existing_file, required=True)
@click.option("--ruleset", type=_existing_file, required=True)
@click.option(
    "--mode", type=click.Choice([m.value for m in MatchMode]), default=MatchMode.FULL.value
)
@click.option("--no-abstention", is_flag=True)
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
def rederive_command(
    *,
    input_path: Path,
    result_path: Path,
    ruleset: Path,
    mode: str,
    no_abstention: bool,
    fmt: str,
) -> None:
    """Re-run a stored result from its input and rule set and check it is reproduced bit for
    bit. Exit 0 when reproduced; 1 when the files are not that run's input or rule set; 4 when
    the same input and rule set give a different output (a determinism defect)."""
    engine_input = read_json_as(EngineInput, input_path, "engine input")
    expected = read_json_as(RunResult, result_path, "run result")
    report = rederive(
        engine_input, _ruleset(ruleset), expected, options=_options(mode, not no_abstention)
    )
    emit(json_text(report) if fmt == "json" else render.rederivation(report))
    if report.reproduced:
        raise click.exceptions.Exit(EXIT_OK)
    if report.input_matches and report.ruleset_matches:
        raise click.exceptions.Exit(EXIT_DEFECT)
    raise click.exceptions.Exit(EXIT_RUNTIME)


rederive_command.name = "rederive"


# ============================================================================================
# import-check
# ============================================================================================


@click.command(name="import-check")
@click.argument("file", type=_existing_file)
@click.option(
    "--profile",
    type=_existing_file,
    help="Mapping profile: a bank profile for CSV statements, or an items profile.",
)
def import_check(file: Path, profile: Path | None) -> None:
    """Parse one statement or open-items file and report what an import would store, without
    storing anything. Statements with balances are checked for integrity."""
    parser = statement_parser()
    try:
        content = file.read_bytes()
    except OSError as exc:
        raise InputError(f"{file}: cannot read: {exc.strerror or exc}") from exc
    if profile is not None and profile_kind(profile) == "items":
        items_profile = load_items_profile(profile)
        parsed_items = parser.parse_items(content, filename=file.name, profile=items_profile)
        by_kind: dict[str, int] = {}
        for item in parsed_items.items:
            by_kind[item.kind.value] = by_kind.get(item.kind.value, 0) + 1
        lines = [
            f"Open items file {file.name}",
            f"  profile        {items_profile.name} ({items_profile.direction})",
            f"  items          {len(parsed_items.items)} "
            f"({', '.join(f'{k} {v}' for k, v in sorted(by_kind.items())) or 'none'})",
            f"  counterparties {len(parsed_items.counterparties)}",
        ]
        warnings = parsed_items.warnings
    else:
        if file.suffix.lower() == ".csv" and profile is None:
            raise click.UsageError("a CSV statement needs --profile (a bank profile)")
        bank = load_bank_profile(profile) if profile is not None else None
        statements = parser.parse_statements(content, filename=file.name, profile=bank)
        lines = [f"Statement file {file.name}"]
        if len(statements) != 1:
            lines.append(f"  statements     {len(statements)}")
        collected: list[str] = []
        for parsed in statements:
            inflow = sum(t.amount.minor for t in parsed.transactions if t.amount.minor > 0)
            outflow = sum(-t.amount.minor for t in parsed.transactions if t.amount.minor < 0)
            currency = parsed.account.currency
            period = (
                f"{parsed.period_start.isoformat() if parsed.period_start else '?'} to "
                f"{parsed.period_end.isoformat() if parsed.period_end else '?'}"
            )
            lines += [
                f"  format         {parsed.format.value}",
                f"  account        {parsed.account.display_name} ({currency})",
                f"  period         {period}",
                f"  transactions   {len(parsed.transactions)}",
                f"  inflows        {fmt_money(Money(inflow, currency))}",
                f"  outflows       {fmt_money(Money(outflow, currency))}",
                "  opening        "
                + (fmt_money(parsed.opening_balance) if parsed.opening_balance else "not stated"),
                "  closing        "
                + (fmt_money(parsed.closing_balance) if parsed.closing_balance else "not stated"),
            ]
            if parsed.opening_balance is not None and parsed.closing_balance is not None:
                lines.append("  balance check  opening + transactions = closing")
            collected.extend(parsed.warnings)
        warnings = tuple(collected)
    text = "\n".join(lines) + "\n"
    if warnings:
        text += "Warnings\n" + "".join(f"  {w}\n" for w in warnings)
    # Warnings do not fail the check: an import would succeed with them.
    emit(text)
