from __future__ import annotations

import subprocess
import sys

import pytransformkit


def test_package_imports() -> None:
    assert pytransformkit.__version__


def test_core_import_does_not_load_optional_engines() -> None:
    # A fresh interpreter: other tests may already have imported the engines.
    program = (
        "import sys, pytransformkit; "
        "print(sorted({'pandas', 'polars', 'pyarrow', 'duckdb'} & set(sys.modules)))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        check=True,
    )
    assert completed.stdout.strip() == "[]"
