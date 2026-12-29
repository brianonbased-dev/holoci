"""Mesh protocol fault suite — integration leg of the test gate.

Runs mesh/fault_suite.py against a THROWAWAY store when
HOLOCI_MESH_TEST_DSN names one (the suite itself refuses any
database whose name does not mark it as a shadow). Without a DSN
this leg skips, and pytest prints the skip: the suite needs a live
Postgres, and a green-by-absence would be a false claim.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOLOCI_MESH_TEST_DSN"),
    reason="HOLOCI_MESH_TEST_DSN not set — the mesh fault suite "
           "needs a throwaway store")


def test_mesh_fault_suite():
    pytest.importorskip("psycopg")
    env = dict(os.environ)
    env["HOLOCI_MESH_DSN"] = env["HOLOCI_MESH_TEST_DSN"]
    r = subprocess.run(
        [sys.executable, str(ROOT / "mesh" / "fault_suite.py")],
        cwd=ROOT / "mesh", env=env, capture_output=True, text=True,
        timeout=1800)
    assert r.returncode == 0, (
        r.stdout[-4000:] + "\n" + r.stderr[-2000:])
