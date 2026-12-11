"""``ledger bench``: synthetic benchmark (generate, run, report), wrapping ``ledger.bench.cli_api``.

Everything these commands read and write is labelled SYNTHETIC. ``run`` records the command
line it was given (reconstructed from the parsed options, paths as typed) in the results file;
``report`` renders Markdown only from results files.
"""

from __future__ import annotations

import re
from pathlib import Path

import click

from ledger.bench import cli_api
from ledger.bench.report import load_results, render_markdown
from ledger.bench.runner import BenchmarkResults
from ledger.cli._core import emit, write_text_atomic

_existing_file = click.Path(exists=True, dir_okay=False, readable=True, path_type=Path)
_output_file = click.Path(dir_okay=False, writable=True, path_type=Path)


def _int_list(option: str, text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    values: list[int] = []
    for raw in text.split(","):
        part = raw.strip()
        if not re.fullmatch(r"-?\d+", part):
            raise click.BadParameter(f"{part!r} is not an integer", param_hint=option)
        values.append(int(part))
    return tuple(values)


@click.group(name="bench")
def bench() -> None:
    """Synthetic benchmark: methods (a) greedy rules, (b) optimal 1:1, (c) full pipeline."""


@bench.command()
@click.option("--seed", type=click.IntRange(min=0), required=True)
@click.option("--scenario", type=_existing_file, help="Scenario TOML (ScenarioConfig keys).")
@click.option("--out", type=_output_file, required=True, help="Dataset JSON to write.")
def generate(seed: int, scenario: Path | None, out: Path) -> None:
    """Generate a seeded SYNTHETIC dataset with ground truth."""
    dataset = cli_api.generate_to_file(out, seed=seed, config=scenario)
    emit(
        f"Wrote {out}: {dataset.label} dataset, seed {dataset.seed}, "
        f"{len(dataset.engine_input.transactions)} transactions, "
        f"{len(dataset.engine_input.items)} open items, digest {dataset.digest}\n"
    )


@bench.command(name="run")
@click.option("--dataset", type=_existing_file, required=True)
@click.option("--ruleset", type=_existing_file, required=True)
@click.option("--out", type=_output_file, required=True, help="Results JSON to write.")
@click.option("--methods", default="a,b,c", show_default=True, help="Comma-separated: a, b, c.")
@click.option("--sweep", help="propose_min_millibits values for the risk-coverage sweep.")
@click.option("--scaling", help="Target transaction counts for the runtime-scaling runs.")
@click.option("--scaling-seed", type=click.IntRange(min=0))
def run(
    *,
    dataset: Path,
    ruleset: Path,
    out: Path,
    methods: str,
    sweep: str | None,
    scaling: str | None,
    scaling_seed: int | None,
) -> None:
    """Run the methods on one dataset and write the results JSON."""
    chosen = tuple(m.strip() for m in methods.split(",") if m.strip())
    if not chosen:
        raise click.BadParameter("at least one method", param_hint="--methods")
    thresholds = _int_list("--sweep", sweep)
    sizes = _int_list("--scaling", scaling)
    if any(s <= 0 for s in sizes):
        raise click.BadParameter("sizes must be positive", param_hint="--scaling")
    command = ["ledger", "bench", "run", "--dataset", str(dataset), "--ruleset", str(ruleset)]
    command += ["--out", str(out), "--methods", ",".join(chosen)]
    if thresholds:
        command += ["--sweep", ",".join(str(t) for t in thresholds)]
    if sizes:
        command += ["--scaling", ",".join(str(s) for s in sizes)]
    if scaling_seed is not None:
        command += ["--scaling-seed", str(scaling_seed)]
    results = cli_api.run_to_file(
        dataset,
        ruleset,
        out,
        command=command,
        methods=chosen,
        sweep_thresholds=thresholds,
        scaling_sizes=sizes,
        scaling_seed=scaling_seed,
    )
    rows = ", ".join(
        f"({m.method}) F1 {m.metrics.f1 if m.metrics.f1 is not None else 'n/a'}"
        for m in results.methods
    )
    emit(f"Wrote {out}: {results.dataset.transactions} transactions; {rows}\n")


def _demote(markdown: str) -> str:
    """Shift every heading down one level so several reports nest under one title."""
    return "\n".join("#" + line if line.startswith("#") else line for line in markdown.split("\n"))


def combined_report(entries: list[tuple[Path, BenchmarkResults]]) -> str:
    """One document for several results files: an index rendered from the files, then each
    file's report. Contains no figure that is not a field of a results file."""
    out = [
        "# Ledger matching benchmark on synthetic data",
        "",
        "All datasets are labelled **SYNTHETIC** and produced by the seeded generator "
        "`ledger.bench.generator`. Each section below is rendered from one results file; the "
        "index repeats fields of those files and adds nothing else.",
        "",
        "| Results file | Label | Seed | Transactions | Open items | Rule set | Engine | "
        "Algorithm | Methods (F1) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for path, r in entries:
        f1 = ", ".join(
            f"({m.method}) {m.metrics.f1 if m.metrics.f1 is not None else 'n/a'}" for m in r.methods
        )
        out.append(
            f"| `{path.as_posix()}` | {r.label} | {r.dataset.seed} | {r.dataset.transactions} | "
            f"{r.dataset.items} | `{r.ruleset_id}` | {r.engine_version} | "
            f"{r.algorithm_version} | {f1} |"
        )
    out += [
        "",
        "Match quality per method (fields of the results files; the recall ceiling is the share "
        "of true matches the records can identify, see each file's section):",
        "",
        "| Results file | Method | Proposed | Correct | Wrong | Precision | Recall | F1 | "
        "Recall ceiling |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for path, r in entries:
        ceiling = r.ceiling.ceiling if r.ceiling is not None else None
        for m in r.methods:
            q = m.metrics
            out.append(
                f"| `{path.as_posix()}` | ({m.method}) | {q.proposed} | {q.true_positive} | "
                f"{q.false_positive} | {_na(q.precision)} | {_na(q.recall)} | {_na(q.f1)} | "
                f"{_na(ceiling)} |"
            )
    out += [
        "",
        "Datasets were generated with `ledger bench generate --seed <seed> --scenario <file> "
        "--out <dataset>`; the scenario files are in `bench/scenarios/`. Generation is "
        "deterministic for a seed, scenario, generator version and NumPy version, and each "
        "dataset's digest below identifies it. Dataset files are not kept with the results; "
        "regenerate them with that command before re-running a results file's command.",
        "",
        "| Results file | Dataset file | Seed | Customers | Vendors | Noise transactions | "
        "Dataset digest |",
        "|---|---|---|---|---|---|---|",
    ]
    for path, r in entries:
        config = r.dataset.config
        out.append(
            f"| `{path.as_posix()}` | `{_dataset_path(r.command)}` | {r.dataset.seed} | "
            f"{config.get('customers', 'n/a')} | {config.get('vendors', 'n/a')} | "
            f"{config.get('noise_transactions', 'n/a')} | `{r.dataset.digest}` |"
        )
    text = "\n".join(out) + "\n"
    for path, r in entries:
        body = _demote(render_markdown(r)).split("\n", 1)[1].lstrip("\n")
        text += f"\n## Results file `{path.as_posix()}`\n\n" + body
    return text


def _na(value: object) -> str:
    return "n/a" if value is None else str(value)


def _dataset_path(command: tuple[str, ...] | list[str]) -> str:
    parts = list(command)
    if "--dataset" in parts and parts.index("--dataset") + 1 < len(parts):
        return parts[parts.index("--dataset") + 1]
    return "n/a"


@bench.command()
@click.option(
    "--results",
    "results_paths",
    type=_existing_file,
    multiple=True,
    required=True,
    help="Results JSON (repeatable; several files are combined under one title).",
)
@click.option("--out", type=_output_file, required=True, help="Markdown report to write.")
def report(results_paths: tuple[Path, ...], out: Path) -> None:
    """Render the Markdown report from results files."""
    if len(results_paths) == 1:
        cli_api.report_from_file(results_paths[0], out)
    else:
        if len(set(results_paths)) != len(results_paths):
            raise click.BadParameter("the same file is given twice", param_hint="--results")
        write_text_atomic(out, combined_report([(p, load_results(p)) for p in results_paths]))
    emit(f"Wrote {out} from {len(results_paths)} results file(s)\n")
