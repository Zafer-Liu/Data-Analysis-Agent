# -*- coding: utf-8 -*-
"""Isolated-interpreter entry point for explicitly trusted LiveSQLBench GT tests."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def main(job_path: str, result_path: str) -> None:
    # -I -S excludes the checkout, dataset and site-packages from sys.path.
    # Load just the local stdlib-only scoring helpers, by absolute path.
    scoring_path = Path(__file__).resolve().with_name("livesqlbench_scoring.py")
    spec = importlib.util.spec_from_file_location("livesqlbench_scoring", scoring_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load LiveSQLBench scoring helpers")
    scoring = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scoring)
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    outcome = scoring._score_copy(**job)
    Path(result_path).write_text(
        json.dumps(outcome), encoding="utf-8", newline="\n"
    )


if __name__ == "__main__":
    main(*sys.argv[1:])
