#!/usr/bin/env python3
"""Canonical local gates for this repository. Stdlib only; the
test leg runs the public suites (they stub every wire — no network,
no live store except the mesh fault suite, which runs only when
HOLOCI_MESH_TEST_DSN names a throwaway store and reports itself
skipped otherwise).

Hosted CI is an adapter and should call this command instead of
maintaining a second definition of the gates.
"""
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

COMMANDS = [
    [sys.executable, "tools/secret_scan.py", "--selftest"],
    [sys.executable, "tools/secret_scan.py", "."],
    [sys.executable, "tools/validate_tree.py", "--selftest"],
    [sys.executable, "tools/validate_tree.py", "."],
    [sys.executable, "-m", "pytest", "-q"],
]


def main() -> int:
    for command in COMMANDS:
        print("+", " ".join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT)
        if result.returncode != 0:
            print(f"gates: RED ({command[1]} exited "
                  f"{result.returncode})")
            return result.returncode
    print("gates: GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
