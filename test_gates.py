"""tools/gates.py must not call a run green unless every test ran."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import gates  # noqa: E402

PASS = "def test_a(): pass\n"
SKIP = "import pytest\n@pytest.mark.skip(reason='no store')\ndef test_s(): pass\n"
CASES = {
    "all passed": (PASS, 0, "gates: GREEN (1 tests"),
    "one skipped": (PASS + SKIP, 3, "INCOMPLETE (1 of 2"),
    "expected failure": (
        PASS + "import pytest\n@pytest.mark.xfail\ndef test_x(): assert 0\n",
        3, "INCOMPLETE (1 of 2"),
    "file skipped whole": (
        "import pytest\npytest.skip('no', allow_module_level=True)\n",
        1, "RED"),
    "one failed": (PASS + SKIP + "def test_f(): assert 0\n", 1, "RED"),
    "setup error": (
        "import pytest\n@pytest.fixture\ndef f(): raise OSError\n"
        "def test_e(f): pass\n", 1, "RED"),
    "no tests": ("", 1, "RED"),
}


@pytest.mark.parametrize("name", CASES)
def test_answer(name, tmp_path, capsys):
    body, code, line = CASES[name]
    (tmp_path / "test_it.py").write_text(body)
    assert gates.run_tests(tmp_path) == code
    out = capsys.readouterr().out
    assert line in out
    assert ("GREEN" in out) is (code == 0)
    if code == 3 and name == "one skipped":
        assert "test_s: no store" in out


def test_outside_options_cannot_hide_a_failure(tmp_path, monkeypatch):
    (tmp_path / "test_it.py").write_text(PASS + "def test_f(): assert 0\n")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_a")
    assert gates.run_tests(tmp_path) == 1


def test_listing_the_tests_is_not_running_them(tmp_path):
    (tmp_path / "test_it.py").write_text(PASS)
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --collect-only\n")   # exits 0
    assert gates.run_tests(tmp_path) == 1


def test_a_failing_leg_before_the_tests_is_red(monkeypatch, capsys):
    monkeypatch.setattr(gates, "COMMANDS", [[sys.executable, "-c",
                                             "raise SystemExit(3)"]])
    monkeypatch.setattr(gates, "run_tests", lambda: 0)
    assert gates.main() == 1
    assert "RED" in capsys.readouterr().out


@pytest.mark.parametrize("answer", [0, 1, 3])
def test_main_passes_the_test_answer_on(monkeypatch, answer):
    monkeypatch.setattr(gates, "COMMANDS", [])
    monkeypatch.setattr(gates, "run_tests", lambda: answer)
    assert gates.main() == answer
