"""The validator must share no code with the matching stages it checks.

Two complementary checks: the module's own import statements (static), and the full set of
``ledger`` modules loaded by importing it in a fresh interpreter (transitive).
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import ledger.engine.validate as validate_module

FORBIDDEN = frozenset(
    f"ledger.engine.{name}"
    for name in (
        "normalize",
        "entities",
        "duplicates",
        "candidates",
        "scoring",
        "patterns",
        "adjustments",
        "subset_sum",
        "solver",
        "margins",
        "explain",
        "text",
    )
)


def _imported_modules(source: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_validator_source_imports_no_matching_stage() -> None:
    source = Path(validate_module.__file__).read_text(encoding="utf-8")
    imported = _imported_modules(source)
    assert not {m for m in imported if any(m == f or m.startswith(f + ".") for f in FORBIDDEN)}
    # Dynamic imports would defeat the static check.
    assert "importlib" not in imported
    assert "__import__" not in source


def test_importing_the_validator_loads_no_matching_stage() -> None:
    code = (
        "import sys, ledger.engine.validate as v\n"
        "assert callable(v.build_validator)\n"
        "print('\\n'.join(sorted(m for m in sys.modules if m.startswith('ledger.'))))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], check=True, capture_output=True, text=True, timeout=120
    ).stdout.split()
    assert "ledger.engine.validate" in out
    assert not FORBIDDEN & set(out), sorted(FORBIDDEN & set(out))
