"""Runs every check a change needs before a pull request, side by side, and ends with a short list of what failed.

    python tools/check.py            # contracts, release sources, private names and all Core tests
    python tools/check.py --fast     # without the Core tests

A test file runs in its own process, several at a time (`--workers`, default up to 6). Exit code 0: everything passed; 1: something failed.
Not covered: Unity, a real device or host, and other systems and Python versions than this one. Standard library only; Python 3.10 or newer.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, Sequence

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
SCRIPTS = (("check_contracts.py",), ("check_release.py",), ("check_privacy.py", "--uncommitted"))
TIMEOUT_SEC = 900
_RAN = re.compile(r"^Ran (\d+) tests? in", re.MULTILINE)
_SKIPPED = re.compile(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", re.MULTILINE)


class Outcome(NamedTuple):
    name: str
    passed: bool
    tests: int
    skipped: int
    seconds: float
    output: str


def run(name: str, command: Sequence[str], folder: Path, needs_tests: bool = False) -> Outcome:
    began = time.monotonic()
    try:
        done = subprocess.run(command, cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_SEC)
        output, passed = done.stdout + done.stderr, done.returncode == 0
    except subprocess.TimeoutExpired:
        output, passed = f"stopped after {TIMEOUT_SEC} s", False
    ran = _RAN.search(output)
    tests = int(ran.group(1)) if ran else 0
    if needs_tests and passed and not tests:
        output, passed = output + "\nno test ran", False
    skipped = _SKIPPED.search(output)
    return Outcome(name, passed, tests, int(skipped.group(1)) if skipped else 0, time.monotonic() - began, output)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the checks a change needs before a pull request.")
    parser.add_argument("--fast", action="store_true", help="skip the Core tests")
    parser.add_argument("--workers", type=int, default=min(6, os.cpu_count() or 1), help="how many checks run at once")
    arguments = parser.parse_args(argv)
    if arguments.workers < 1:
        parser.error("--workers must be 1 or more")
    jobs = [(script, [sys.executable, str(ROOT / "tools" / script), *options], ROOT, False) for script, *options in SCRIPTS]
    if not arguments.fast:
        files = sorted((CORE / "tests").glob("test_*.py"), key=lambda path: -path.stat().st_size)  # the long ones first
        jobs += [(path.stem, [sys.executable, "-m", "unittest", f"tests.{path.stem}"], CORE, True) for path in files]
    with ThreadPoolExecutor(arguments.workers) as pool:
        outcomes = list(pool.map(lambda job: run(*job), jobs))
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # a piped Windows console encoding cannot hold every character
    failed = [outcome for outcome in outcomes if not outcome.passed]
    for outcome in outcomes:
        if outcome.passed and outcome.name != "check_privacy.py":  # that one also lists the images a person must look at
            continue
        print(f"--- {outcome.name}\n{outcome.output.strip()}\n")
    slowest = max(outcomes, key=lambda outcome: outcome.seconds)
    print(f"{len(outcomes)} checks, {sum(outcome.tests for outcome in outcomes)} tests "
          f"({sum(outcome.skipped for outcome in outcomes)} skipped), slowest {slowest.name} {slowest.seconds:.0f} s")
    print("FAILED: " + ", ".join(outcome.name for outcome in failed) if failed else "PASSED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
