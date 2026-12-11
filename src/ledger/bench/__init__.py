"""Synthetic benchmark for the matching engine.

Everything this package produces is labelled ``SYNTHETIC``: datasets come from a seeded
generator with known ground truth, never from real businesses. Three methods are compared on
identical data:

* (a) a conventional greedy rules matcher (``ledger.bench.baselines``), written independently of
  the engine;
* (b) the engine restricted to optimal one-to-one assignment without abstention;
* (c) the full engine: group and partial patterns, margins and abstention.

Modules: ``generator`` (scenarios and ground truth), ``baselines`` (method a), ``runner``
(methods, risk-coverage sweep, runtime scaling), ``metrics`` (precision/recall/F1, automation,
abstention quality, Wilson intervals), ``report`` (JSON results and Markdown report rendered only
from those results), ``cli_api`` (file-level entry points for the command-line interface).
"""

from ledger.bench.generator import DATASET_LABEL, ScenarioConfig, SyntheticDataset, generate

__all__ = ["DATASET_LABEL", "ScenarioConfig", "SyntheticDataset", "generate"]
