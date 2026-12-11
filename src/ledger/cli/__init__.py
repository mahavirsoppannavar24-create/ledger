"""The ``ledger`` command.

Offline (no database): ``reconcile``, ``explain``, ``diff``, ``rederive``, ``import-check`` and
``bench``. Service: ``serve``, ``worker``, ``migrate``, ``verify-chain``, ``check-config``.
Exit codes are documented in ``ledger.cli._core``: 0 ok, 1 runtime/provider error, 2 usage,
3 configuration error, 4 defect.
"""

from __future__ import annotations

import click

from ledger import __version__
from ledger.cli._core import LedgerGroup
from ledger.cli.bench_commands import bench
from ledger.cli.engine_commands import diff, explain, import_check, reconcile, rederive_command
from ledger.cli.service_commands import check_config, migrate, serve, verify_chain, worker

CONTEXT = {"help_option_names": ["-h", "--help"], "max_content_width": 100}


@click.group(cls=LedgerGroup, context_settings=CONTEXT)
@click.version_option(__version__, prog_name="ledger")
def cli() -> None:
    """Reconciliation of bank activity against open invoices and bills.

    Exit codes: 0 ok, 1 runtime or provider error, 2 usage error, 3 configuration error,
    4 defect (an internal invariant failed).
    """


for _command in (
    reconcile,
    explain,
    diff,
    rederive_command,
    import_check,
    bench,
    serve,
    worker,
    migrate,
    verify_chain,
    check_config,
):
    cli.add_command(_command)


def main() -> None:
    """Console-script entry point (``ledger``)."""
    cli.main(prog_name="ledger")


__all__ = ["cli", "main"]
