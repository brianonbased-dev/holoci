"""Mesh protocol suites — integration leg of the test gate.

Runs the three mesh suites, each on a fresh database of a throwaway
Postgres (mesh_test_store.py). Without a Postgres this leg skips, and
tools/gates.py then refuses to say GREEN: the suites need a live store,
and a green-by-absence would be a false claim.
"""
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

import mesh_test_store

# How many checks each suite must report as passed. A suite that stops
# early or loses checks is red even when it exits 0. Raise the number
# when checks are added.
SUITES = {"fault_suite": 32, "harness_faults": 21, "exercise_claims": 13}


def run_twice(store, suite, database):
    # Twice: a suite that only passes on an untouched store leaves
    # something behind.
    return [store.run([f"mesh/{suite}.py"], database) for _ in range(2)]


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """Every suite started at once (they mostly wait on leases)."""
    pytest.importorskip("psycopg")
    try:
        with mesh_test_store.server(tmp_path_factory.mktemp("mesh")) as s, \
                ThreadPoolExecutor() as pool:
            yield {suite: pool.submit(run_twice, s, suite,
                                      s.fresh_database())
                   for suite in SUITES}
    except mesh_test_store.Unavailable as why:
        pytest.skip(str(why))


def judge(result, expected):
    """Why this suite run is not a pass, or None."""
    lines = result.stdout.splitlines()
    passed = sum(line.startswith("PASS  ") for line in lines)
    failed = [line for line in lines if line.startswith("FAIL  ")]
    if result.returncode or failed or passed < expected:
        return (f"exit {result.returncode}, {passed} checks passed of "
                f"{expected} expected, failed: {failed}\n"
                + result.stdout[-3000:] + result.stderr[-3000:])
    return None


@pytest.mark.parametrize("suite", SUITES)
def test_mesh_fault_suite(runs, suite):
    for attempt, result in zip(("first", "second"), runs[suite].result()):
        why = judge(result, SUITES[suite])
        assert why is None, f"{attempt} run: {why}"


@pytest.mark.parametrize("code, out, good", [
    (0, "PASS  a  \nPASS  b  \n", True),
    (1, "PASS  a  \nPASS  b  \n", False),     # crashed after passing
    (0, "PASS  a  \nPASS  b  \nFAIL  c  \n", False),
    (0, "PASS  a  \n", False),               # a check went missing
    (0, "", False),                          # nothing ran
])
def test_judge(code, out, good):
    result = subprocess.CompletedProcess([], code, out, "")
    assert (judge(result, 2) is None) is good


def test_a_named_store_that_is_not_a_shadow_is_refused(
        monkeypatch, tmp_path):
    pytest.importorskip("psycopg")
    monkeypatch.setenv("HOLOCI_MESH_TEST_DSN",
                       "postgresql://u@127.0.0.1:1/railway")
    with pytest.raises(RuntimeError, match="shadow"):
        with mesh_test_store.server(tmp_path):
            pass


def test_a_named_store_that_does_not_answer_is_an_error_not_a_skip(
        monkeypatch, tmp_path):
    psycopg = pytest.importorskip("psycopg")
    monkeypatch.setenv("HOLOCI_MESH_TEST_DSN",
                       "postgresql://u@127.0.0.1:1/a_shadow")
    with pytest.raises(psycopg.OperationalError):
        with mesh_test_store.server(tmp_path):
            pass
