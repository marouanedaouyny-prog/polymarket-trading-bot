#!/usr/bin/env python3
"""
Strict Environment & Invariant Gatekeeper for polymarket shadow pipeline.
Run before any commit or phase sign-off:
    python scripts/tools/verify_strict_env.py
"""
import ast
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

SHADOW_SCAN_DIRS = (
    REPO_ROOT / "src" / "data",
    REPO_ROOT / "src" / "trading",
    REPO_ROOT / "scripts" / "tools",
)

CORE_TEST_FILES = [
    "tests/test_phase5_replay_tui_reports.py",
    "tests/test_phase4_strategies_eval.py",
    "tests/test_multi_strategy_tournament.py",
    "tests/test_ui_smoke.py",
    "tests/test_integration_pipeline.py",
    "tests/test_phase3_shadow_readiness.py",
    "tests/test_shadow_live_entry_settlement.py",
]


def fail(msg: str) -> None:
    print(f"[FAIL] {msg}", file=sys.stderr)
    sys.exit(1)


def ok(msg: str) -> None:
    print(f"[PASS] {msg}")


def check_git_master_and_cwd() -> None:
    cwd_norm = str(Path.cwd().resolve()).replace("\\", "/").lower()
    if ".claude/worktrees" in cwd_norm:
        fail(f"Running inside a git worktree: {cwd_norm}")
    branch = subprocess.check_output(
        ["git", "branch", "--show-current"], cwd=REPO_ROOT, text=True
    ).strip()
    if branch != "master":
        fail(f"Expected branch 'master', got '{branch}'")
    ok(f"Branch is 'master' in repo root ({REPO_ROOT})")


def check_safety_env() -> None:
    checks = {
        "DRY_RUN": ("true", ""),
        "TRADING_MODE": ("paper", ""),
        "ENABLE_LIVE_TRADING": ("false", ""),
        "POLYMARKET_ALLOW_REAL_ORDERS": ("false", ""),
    }
    for var, allowed in checks.items():
        val = os.environ.get(var, "").strip().lower()
        if val not in allowed:
            fail(f"Unsafe env var {var}='{val}' (allowed: {allowed})")
    ok("Safety env locks verified (paper / dry-run / zero real orders)")


def check_zero_clob_adapter_and_no_duplicates() -> None:
    for scan_dir in SHADOW_SCAN_DIRS:
        if not scan_dir.exists():
            continue
        for py_file in scan_dir.rglob("*.py"):
            source = py_file.read_text(encoding="utf-8")
            try:
                tree = ast.parse(source, filename=str(py_file))
            except SyntaxError as exc:
                fail(f"SyntaxError in {py_file}: {exc}")

            seen_top_defs = set()
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name in seen_top_defs:
                        fail(f"Duplicate top-level function '{node.name}' in {py_file}")
                    seen_top_defs.add(node.name)

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if "clob_adapter" in alias.name:
                            fail(f"Forbidden clob_adapter import in {py_file}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    names = [a.name for a in node.names]
                    if "clob_adapter" in mod or any("clob_adapter" in n for n in names):
                        fail(f"Forbidden clob_adapter import in {py_file}")
    ok("AST audit passed: zero clob_adapter imports & zero duplicate top-level functions")


def check_required_strict_files() -> None:
    required = [
        REPO_ROOT / "CLAUDE.md",
        REPO_ROOT / ".claude" / "settings.json",
        REPO_ROOT / ".claude" / "hooks" / "enforce_strict_env.py",
        REPO_ROOT / ".claude" / "rules" / "01-safety-invariants.md",
        REPO_ROOT / ".claude" / "rules" / "02-agent-roles.md",
        REPO_ROOT / ".claude" / "rules" / "03-polymarket-apis.md",
    ]
    missing = [str(p.relative_to(REPO_ROOT)) for p in required if not p.exists()]
    if missing:
        fail(f"Missing strict environment files: {missing}")
    ok("All strict constitution, rules, and hook files present")


def check_pytest() -> None:
    env = os.environ.copy()
    env.setdefault("FASTAPI_API_KEY", "test-key")
    env["DRY_RUN"] = "true"
    env["TRADING_MODE"] = "paper"
    env["ENABLE_LIVE_TRADING"] = "false"
    env["POLYMARKET_ALLOW_REAL_ORDERS"] = "false"

    res = subprocess.run(
        [sys.executable, "-m", "pytest", *CORE_TEST_FILES, "-q"],
        cwd=REPO_ROOT,
        env=env,
    )
    if res.returncode != 0:
        fail(f"Pytest regression suite failed (exit code {res.returncode})")
    ok("Full 7-file regression test suite passed")


def main() -> None:
    print("=== STRICT ENVIRONMENT GATEKEEPER ===")
    check_git_master_and_cwd()
    check_safety_env()
    check_required_strict_files()
    check_zero_clob_adapter_and_no_duplicates()
    check_pytest()
    print("=== ALL STRICT GATES PASSED ===")


if __name__ == "__main__":
    main()
