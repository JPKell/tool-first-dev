"""
Purpose: Compact failure-only test runner (pytest, or a configured per-language command) and header/Ruff linter.
Role: service
Patterns: service-layer
Tests: tests/test_toolkit.py, tests/test_navigation.py, tests/test_languages.py
Invariants: Output is bounded (failures only, truncated messages); timeouts return, never raise.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config import ToolkitConfig, load_config
from .headers import parse_and_validate_header
from .parser import parse_file

JS_TEST_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")
TAIL_LINES = 30

SUMMARY_RE = re.compile(
    r"(?:(?P<failed>\d+)\s+failed)?"
    r"(?:[,\s]*(?P<passed>\d+)\s+passed)?"
    r"(?:[,\s]*(?P<skipped>\d+)\s+skipped)?"
    r"(?:[,\s]*(?P<errors>\d+)\s+errors?)?"
)
FAIL_HEADER_RE = re.compile(r"^_{3,}\s+(?P<test>.+?)\s+_{3,}$")
LOC_RE = re.compile(r"^(?P<file>[^:\s]+):(?P<line>\d+):\s*(?P<msg>.*)$")


def _select_python(config: ToolkitConfig) -> str:
    """Pick the interpreter for pytest: `tests.python` in config, then APP_VENV, project .venv, toolkit.

    The chosen path is returned in run_tests output so agents know where to install test deps.
    """
    import os

    configured = config.tests.get("python")
    if configured:
        path = Path(configured)
        path = path if path.is_absolute() else config.project_root / path
        if path.exists():
            return str(path)

    app_venv = os.environ.get("APP_VENV")
    if app_venv:
        app_py = Path(app_venv) / "bin" / "python"
        if app_py.exists():
            # Only use APP_VENV if pytest is installed there; otherwise fall back to toolkit python
            probe = subprocess.run(
                [str(app_py), "-c", "import pytest"],
                capture_output=True,
                timeout=10,
            )
            if probe.returncode == 0:
                return str(app_py)
    project_py = config.project_root / ".venv" / "bin" / "python"
    if project_py.exists():
        return str(project_py)
    return sys.executable


def _select_ruff(config: ToolkitConfig) -> str:
    toolkit_ruff = Path(sys.executable).parent / "ruff"
    if toolkit_ruff.exists():
        return str(toolkit_ruff)
    project_ruff = config.project_root / ".venv" / "bin" / "ruff"
    if project_ruff.exists():
        return str(project_ruff)
    return "ruff"


def _parse_pytest_failures(output: str) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    lines = output.splitlines()
    i = 0
    while i < len(lines):
        m = FAIL_HEADER_RE.match(lines[i].strip())
        if m:
            test_name = m.group("test").strip()
            block: list[str] = []
            i += 1
            while i < len(lines) and not FAIL_HEADER_RE.match(lines[i].strip()) and not lines[i].startswith("===="):
                block.append(lines[i])
                i += 1
            file_loc = ""
            line_no: int | None = None
            err_lines: list[str] = []
            for bl in block:
                lm = LOC_RE.match(bl.strip())
                if lm:
                    file_loc = lm.group("file")
                    line_no = int(lm.group("line"))
                if bl.startswith("E   "):
                    err_lines.append(bl[4:].strip())
            if not err_lines and block:
                err_lines = [b.strip() for b in block[-3:] if b.strip()]
            failures.append(
                {
                    "test": test_name,
                    "file": file_loc,
                    "line": line_no,
                    "error": " | ".join(err_lines)[:400],
                }
            )
            continue
        i += 1
    return failures


COMMAND_HINTS = {
    ".js": ["npx", "vitest", "run"],
    ".ts": ["npx", "vitest", "run"],
    ".go": ["go", "test", "./..."],
    ".rs": ["cargo", "test"],
    ".java": ["mvn", "-q", "test"],
    ".sh": ["bats"],
    ".bats": ["bats"],
    ".p": ["prowin", "-b", "-p", "ablunit.p"],
}


def _test_ext(target: str) -> str:
    return Path(target.split("::")[0]).suffix.lower()


def _command_for(cfg: ToolkitConfig, ext: str) -> list[str] | None:
    """Configured command for a test file extension (`tests.commands`, legacy `tests.js_command`)."""
    commands = cfg.tests.get("commands") or {}
    if commands.get(ext):
        return list(commands[ext])
    if ext in JS_TEST_EXTS and cfg.tests.get("js_command"):
        return list(cfg.tests["js_command"])
    return None


def _run_command_tests(cfg: ToolkitConfig, targets: list[str]) -> dict[str, Any]:
    """Run the command configured for these test files; return exit status plus a bounded output tail."""
    ext = _test_ext(targets[0])
    cmd = _command_for(cfg, ext)
    if not cmd:
        hint = COMMAND_HINTS.get(ext) or COMMAND_HINTS.get(".ts" if ext in JS_TEST_EXTS else "", ["<runner>"])
        return {
            "ok": False,
            "status": "not_configured",
            "scope": " ".join(targets),
            "note": f'Set "tests": {{"commands": {{"{ext}": {json.dumps(hint)}}}}} in .agents/config.json.',
        }
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [*cmd, *targets],
            cwd=cfg.project_root,
            capture_output=True,
            text=True,
            timeout=cfg.test_timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout", "scope": " ".join(targets), "timeout_s": cfg.test_timeout_s}
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    tail = [ln.rstrip() for ln in combined.splitlines() if ln.strip()][-TAIL_LINES:]
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "scope": " ".join(targets),
        "duration_s": round(time.monotonic() - t0, 3),
        "output_tail": [] if proc.returncode == 0 else tail,
    }


def run_compact_tests(
    scope: str | None = None,
    config: ToolkitConfig | None = None,
) -> dict[str, Any]:
    """Run tests and return compact machine-readable results (failures only).

    Args:
        scope: One or more space-separated test paths / node ids (default: `tests`). Non-Python
            test files are routed to `tests.commands[<ext>]` from .agents/config.json.
        config: Toolkit config (loaded from PROJECT_ROOT when omitted).
    Returns:
        {ok, status?, exit_code, passed, failed, errors, skipped, duration_s, failures}.
    """
    cfg = config or load_config()
    requested = scope.split() if scope and scope.strip() else ["tests"]
    targets = [t for t in requested if (cfg.project_root / t.split("::")[0]).exists()]
    missing = [t for t in requested if t not in targets]
    if not targets:
        return {
            "ok": True,
            "status": "no_tests_yet",
            "scope": " ".join(requested),
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "duration_s": 0.0,
            "failures": [],
            "note": f"Test path(s) {', '.join(requested)} do not exist yet.",
        }

    exts = {_test_ext(t) for t in targets}
    # Directories (no suffix) and .py files go to pytest; a single other file type to its command
    if len(exts) == 1 and not exts & {"", ".py"}:
        return _run_command_tests(cfg, targets)

    target = " ".join(targets)
    py = _select_python(cfg)
    cmd = [py, "-m", "pytest", *targets, "-q", "--tb=short", "--no-header", "-p", "no:cacheprovider"]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=cfg.project_root,
            capture_output=True,
            text=True,
            timeout=cfg.test_timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "status": "timeout",
            "scope": target,
            "timeout_s": cfg.test_timeout_s,
            "note": "Narrow the scope or raise tests.timeout_s in .agents/config.json.",
        }
    duration = round(time.monotonic() - t0, 3)
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")

    passed = failed = skipped = errors = 0
    for line in reversed(combined.splitlines()):
        if any(k in line for k in ("passed", "failed", "error", "skipped", "no tests ran")):
            for num, label in re.findall(r"(\d+)\s+(passed|failed|skipped|errors?)", line):
                n = int(num)
                if label == "passed":
                    passed = n
                elif label == "failed":
                    failed = n
                elif label == "skipped":
                    skipped = n
                elif label.startswith("error"):
                    errors = n
            break

    failures = _parse_pytest_failures(combined) if proc.returncode not in (0, 5) else []
    if proc.returncode not in (0, 5) and not failures:
        tail = [ln.strip() for ln in combined.splitlines() if ln.strip()][-6:]
        failures.append({"test": target, "file": "", "line": None, "error": " | ".join(tail)[:400]})

    result = {
        "ok": proc.returncode in (0, 5),
        "exit_code": proc.returncode,
        "scope": target,
        "python": py,
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "duration_s": duration,
        "failures": failures,
    }
    if missing:
        result["missing_scopes"] = missing
    missing_mod = re.search(r"No module named '([\w.]+)'", combined)
    if missing_mod:
        result["note"] = (
            f"Module '{missing_mod.group(1)}' is not installed for {py}. Install it from the shell "
            f"(e.g. `{py} -m pip install <package>` or `uv pip install --python {py} <package>`), "
            'or point "tests": {"python": ...} in .agents/config.json at the right interpreter.'
        )
    return result


def run_lint_and_headers(
    scope: str | None = None,
    config: ToolkitConfig | None = None,
) -> dict[str, Any]:
    """Validate module headers against RULES.md/config.json and run Ruff lint checks."""
    cfg = config or load_config()
    files = cfg.discover_source_files(scope=scope)

    header_issues: list[dict[str, Any]] = []
    py_files: list[str] = []
    for rel in files:
        full = cfg.project_root / rel
        source = full.read_text(encoding="utf-8", errors="ignore")
        header = parse_and_validate_header(rel, source, cfg, parsed=parse_file(rel, source))
        if not header.is_valid:
            header_issues.append({"file": rel.as_posix(), "errors": header.errors})
        if rel.suffix == ".py":
            py_files.append(rel.as_posix())

    ruff_issues: list[dict[str, Any]] = []
    if py_files:
        ruff_bin = _select_ruff(cfg)
        cmd = [ruff_bin, "check", "--output-format", "json"]
        if cfg.ruff_config_path.exists():
            cmd.extend(["--config", str(cfg.ruff_config_path)])
        cmd.extend(py_files)
        proc = subprocess.run(
            cmd,
            cwd=cfg.project_root,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.stdout.strip():
            try:
                raw_items = json.loads(proc.stdout)
                for item in raw_items:
                    fname = item.get("filename", "")
                    with contextlib.suppress(ValueError):
                        fname = Path(fname).resolve().relative_to(cfg.project_root).as_posix()
                    loc = item.get("location") or {}
                    ruff_issues.append(
                        {
                            "file": fname,
                            "line": loc.get("row"),
                            "code": item.get("code"),
                            "message": item.get("message"),
                        }
                    )
            except json.JSONDecodeError:
                ruff_issues.append({"file": "", "line": None, "code": "RUFF", "message": proc.stdout[:300]})

    return {
        "ok": not header_issues and not ruff_issues,
        "checked_files": len(files),
        "header_issues": header_issues,
        "ruff_issues": ruff_issues,
    }
