#!/usr/bin/env python3
"""
CLI Dashboard for Polymarket Shadow Mode trading bot.

Delegates to the Cinematic Command Center TUI (`ui.app:main`) and, by default,
spawns the Shadow Paper trading engine (`run_shadow_live.py`) in the background
so running `polybot` / `cli_dashboard.py` ALWAYS starts the engine automatically
unless `--demo` or `--no-engine` is explicitly passed.

Usage:
    python scripts/tools/cli_dashboard.py          # --engine by default (paper engine starts)
    python scripts/tools/cli_dashboard.py --demo   # demo data, no engine
    python scripts/tools/cli_dashboard.py --no-engine  # UI only, no background engine
    python scripts/tools/cli_dashboard.py --no-anim  # engine on, 3D/motion off
    python scripts/tools/cli_dashboard.py --replay <session>  # replay mode

Flags --demo, --no-anim and --replay are passed through to `ui.app:main`.
`--no-engine` is consumed here (not forwarded) to suppress the background engine.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure the repository root is importable before importing the `ui` package so
# `polybot` / `cli_dashboard.py` works from any working directory.
_repo_root = str(Path(__file__).resolve().parents[2])
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

from ui.app import main as ui_main  # noqa: E402  (import after sys.path insert)


def main() -> None:
    argv = sys.argv[1:]
    demo = "--demo" in argv
    no_engine = "--no-engine" in argv

    # Build the argv forwarded to ui.app:main. --engine is enabled by default
    # unless --demo or --no-engine is explicitly passed.
    forwarded = [a for a in argv if a not in ("--engine", "--no-engine")]
    if not demo and not no_engine:
        forwarded.insert(0, "--engine")

    old_argv = sys.argv
    sys.argv = [sys.argv[0]] + forwarded
    try:
        ui_main()
    finally:
        sys.argv = old_argv


if __name__ == "__main__":
    main()
