#!/usr/bin/env python3
"""Canonical local gates for this repository. Stdlib only; the
test leg runs the public suites (they stub every wire — no network,
no live store; the mesh suites run on a throwaway Postgres, see
mesh_test_store.py).

Three answers, never two:
  GREEN       exit 0  every check ran and passed
  RED         exit 1  a check failed, or no test ran at all
  INCOMPLETE  exit 3  nothing failed, but some tests did not run

Hosted CI is an adapter and should call this command instead of
maintaining a second definition of the gates.
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent

COMMANDS = [
    [sys.executable, "tools/secret_scan.py", "--selftest"],
    [sys.executable, "tools/secret_scan.py", "."],
    [sys.executable, "tools/validate_tree.py", "--selftest"],
    [sys.executable, "tools/validate_tree.py", "."],
]
RED, INCOMPLETE = 1, 3


def run_tests(root=ROOT) -> int:
    """Run the whole suite and read pytest's own record of it: its
    exit code is 0 for skipped tests too."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
    with tempfile.TemporaryDirectory() as tmp:
        record = pathlib.Path(tmp, "tests.xml")
        command = [sys.executable, "-m", "pytest", "-q",
                   f"--junitxml={record}"]
        print("+", " ".join(command), flush=True)
        code = subprocess.run(command, cwd=root, env=env).returncode
        if code != 0:
            print(f"gates: RED (pytest exited {code})")
            return RED
        try:
            cases = list(ET.parse(record).getroot().iter("testcase"))
        except (OSError, ET.ParseError) as e:
            print(f"gates: RED (pytest left no readable record: {e})")
            return RED
    if not cases:
        print("gates: RED (no test ran)")
        return RED
    missed = [(c, c.find("skipped")) for c in cases
              if c.find("skipped") is not None]
    if missed:
        for case, skip in missed:
            print(f"not run: {case.get('classname')}::{case.get('name')}: "
                  f"{skip.get('message')}")
        print(f"gates: INCOMPLETE ({len(missed)} of {len(cases)} tests "
              "did not run; this is not a green)")
        return INCOMPLETE
    print(f"gates: GREEN ({len(cases)} tests, none skipped)")
    return 0


def main() -> int:
    for command in COMMANDS:
        print("+", " ".join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT)
        if result.returncode != 0:
            print(f"gates: RED ({command[1]} exited "
                  f"{result.returncode})")
            return RED
    return run_tests()


if __name__ == "__main__":
    raise SystemExit(main())
