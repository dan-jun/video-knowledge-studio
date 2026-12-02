#!/usr/bin/env python3
"""Run mutation testing over the modules that carry the riskiest logic.

Mutation testing answers a question coverage numbers cannot: if a bug is
planted in the code, does the suite notice? Every surviving mutant is a spot
where the tests run the line but assert nothing about it.

Usage:
    python scripts/mutation_score.py                  # default modules, 50% floor
    python scripts/mutation_score.py --min-score 60
    python scripts/mutation_score.py --module vks/auth.py:tests -p test_auth.py

The runner shells out to `cosmic-ray` (8.x) because the session database, the
worker pool and the score format all belong to that tool; this script only
picks the modules, wires the matching focused test file, and turns the result
into a pass/fail gate.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

# Module under test -> the focused test file that should catch its mutants.
# Mutating the whole package would take hours; these two hold the argument
# handling and persistence rules where a silent break is most expensive.
DEFAULT_TARGETS = (
    ("vks/auth.py", "test_auth.py"),
    ("vks/state.py", "test_state.py"),
)

CONFIG_TEMPLATE = """\
[cosmic-ray]
module-path = {module!r}
timeout = 30.0
test-command = {test_command!r}

[cosmic-ray.execution-engine]
name = "local"

[cosmic-ray.distributor]
name = "local"
"""


def _test_interpreter() -> str:
    """Command prefix that starts the interpreter for the test run.

    cosmic-ray launches the test command through a subprocess, and on Windows
    an interpreter path with non-ASCII characters (this repository can live in
    a path like ``D:/Users/联想/...``) makes that launch fail while recording
    the mutants as not-killed. When the interpreter path is not plain ASCII we
    fall back to ``python`` from PATH, which the CI runner and a normal shell
    both resolve.
    """
    executable = sys.executable
    if executable and executable.isascii() and " " not in executable:
        return executable
    return "python"


def _tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    # Console scripts live next to the interpreter in a plain venv install.
    sibling = Path(sys.executable).with_name(f"{name}.exe")
    if sibling.is_file():
        return str(sibling)
    sibling = Path(sys.executable).with_name(name)
    if sibling.is_file():
        return str(sibling)
    raise SystemExit(f"mutation_score: `{name}` is not installed or not on PATH")


def _run(command: list[str], workdir: Path) -> str:
    result = subprocess.run(
        command,
        cwd=workdir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(f"mutation_score: command failed ({result.returncode}): {' '.join(command)}")
    return result.stdout


def _score(dump_json: str) -> tuple[float, int, int]:
    """Return (score in percent, killed, total) from `cosmic-ray dump`.

    The gate reads the dumped session instead of `cr-rate` on purpose: in
    cosmic-ray 8.x `cr-rate` prints the *surviving* percentage, so a command
    named "rate" reports 31% for a suite that kills 69% of the mutants. The
    dump carries one outcome per mutant, so this counts exactly what it says.
    """
    total = killed = 0
    anomalies: list[str] = []
    for line in dump_json.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if not isinstance(record, list) or len(record) != 2:
            continue
        total += 1
        outcome = record[1].get("test_outcome")
        if outcome == "killed":
            killed += 1
        elif outcome != "survived":
            # "incompetent" and "timeout" mean the test run itself broke, so the
            # score would silently read 0% instead of reporting a harness fault.
            anomalies.append(f"{outcome}: {(record[1].get('output') or '').strip()[:160]}")
    if anomalies:
        raise SystemExit(
            "mutation_score: the test run did not execute for "
            f"{len(anomalies)} mutant(s):\n  " + "\n  ".join(anomalies[:3])
        )
    if total == 0:
        raise SystemExit("mutation_score: the session contains no mutants")
    return 100.0 * killed / total, killed, total


def run_module(module: str, test_pattern: str, workdir: Path) -> tuple[float, int, int]:
    cosmic_ray = _tool("cosmic-ray")
    stem = Path(module).stem
    config = workdir / f"cosmic-ray-{stem}.toml"
    session = workdir / f"{stem}.sqlite"
    config.write_text(
        CONFIG_TEMPLATE.format(
            # Forward slashes resolve on Windows too; rewriting them to
            # backslashes would need double escaping inside the TOML literal.
            module=module,
            test_command=f"{_test_interpreter()} -m unittest discover -s tests -p {test_pattern} -q",
        ),
        encoding="utf-8",
    )
    _run([cosmic_ray, "init", str(config), str(session)], ROOT)
    _run([cosmic_ray, "exec", str(config), str(session)], ROOT)
    return _score(_run([cosmic_ray, "dump", str(session)], ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Mutation-test selected modules and enforce a floor.")
    parser.add_argument("--min-score", type=float, default=50.0, help="lowest acceptable score, in percent")
    parser.add_argument(
        "--module",
        action="append",
        metavar="PATH:TEST_PATTERN",
        help="override the target list, for example vks/auth.py:test_auth.py",
    )
    args = parser.parse_args()

    targets = DEFAULT_TARGETS
    if args.module:
        targets = []
        for raw in args.module:
            module, _, pattern = raw.partition(":")
            targets.append((module, pattern or f"test_{Path(module).stem}.py"))

    print(f"Mutation testing with a {args.min_score:.0f}% floor:")
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="vks-mutation-") as tmp:
        workdir = Path(tmp)
        for module, pattern in targets:
            score, killed, total = run_module(module, pattern, workdir)
            flag = "ok" if score >= args.min_score else "BELOW FLOOR"
            print(f"  {module:<28} {score:6.2f}%  ({killed}/{total} mutants, {pattern}, {flag})")
            if score < args.min_score:
                failures.append(f"{module} scored {score:.2f}% (floor {args.min_score:.0f}%)")

    if failures:
        print("\nMutation score gate failed:", file=sys.stderr)
        for line in failures:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print("\nMutation score gate passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
