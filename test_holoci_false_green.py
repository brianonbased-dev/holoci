"""False greens (2026-12-31): each plant is a head that must not be
called GREEN, driven through the real verdict path of BOTH graders —
the daemon's run_once and the mesh node's Runner.compute — with real
pytest runs and only the GitHub wire stubbed. The controls prove the
same harness still says GREEN for good heads."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mesh"))
import holoci  # noqa: E402
import node_agent  # noqa: E402  (needs psycopg: requirements.txt)

GOOD = "def test_a():\n    assert True\n"
BAD = "def test_a():\n    assert False\n"
KNOWN = "tests/test_a.py::test_known"
KNOWN_BAD = "def test_known():\n    assert False\n"
SKIP_ALL = ("import pytest\n"
            "def pytest_collection_modifyitems(items):\n"
            "    for i in items:\n"
            "        i.add_marker(pytest.mark.skip)\n")
BROKEN_FIXTURE = ("import pytest\n"
                  "@pytest.fixture\n"
                  "def x():\n    raise RuntimeError('setup')\n"
                  "def test_a(x):\n    pass\n")
BROKEN_TEARDOWN = ("import pytest\n"
                   "@pytest.fixture\n"
                   "def x():\n    yield\n    raise RuntimeError('teardown')\n"
                   "def test_a(x):\n    pass\n")
SUBTEST = ("import unittest\n"
           "class T(unittest.TestCase):\n"
           "    def test_sub(self):\n"
           "        with self.subTest(msg='a b', i=1):\n"
           "            self.fail('x')\n")
NO_REGISTRY = {"entries": [], "absent": True}


def _registry(guard):
    return {"entries": [{"id": "demo", "guard_test": guard, "files": []}]}


@pytest.fixture(params=["daemon", "node"])
def grade(request, tmp_path, monkeypatch):
    """grade(files, ...) -> (verdict, ungradeable, new, report, posts)."""
    def run(files, baseline=(), registry=NO_REGISTRY, skipped=(),
            ref="main"):
        base = {"failed_ids": list(baseline), "source": "plant"}
        (tmp_path / "baseline.json").write_text(json.dumps(base))
        posts = []

        def checkout(slug, sha, dest):
            for name, body in files.items():
                f = Path(dest) / name
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(body)
            return len(files), list(skipped)

        monkeypatch.setattr(holoci, "checkout", checkout)
        monkeypatch.setattr(holoci, "load_registry", lambda *a: registry)
        monkeypatch.setattr(
            holoci, "post_status",
            lambda repo, sha, verdict, desc: posts.append((verdict, desc)))
        repo = {"name": "t", "slug": "x/y", "branch": "main",
                "python": sys.executable, "status_context": "HoloCI",
                "baseline_file": str(tmp_path / "baseline.json"),
                "reports_local_dir": str(tmp_path / "reports"),
                "suites": [{"name": "repo", "paths": ["tests"]}]}
        cfg = {"runs_dir": str(tmp_path / "runs"), "suite_timeout": 60}
        monkeypatch.delenv("HOLOCI_REPORTS_DIR", raising=False)
        if request.param == "daemon":
            out = holoci.run_once(cfg, repo, "a" * 40, ref,
                                  holoci.State(tmp_path / "state.json"))
            report = Path(out["report_path"]).read_text()
            assert [v for v, _ in posts] == [out["verdict"]]
            why = out["ungradeable"]
        else:
            st = node_agent.store
            monkeypatch.setattr(st, "get_baseline", lambda c, n: (base, "h"))
            monkeypatch.setattr(st, "node_row", lambda c, n: None)
            monkeypatch.setattr(st, "node_delta", lambda c, n: set())
            monkeypatch.setattr(st, "test_floor", lambda c, n, b: {})
            out = node_agent.Runner(cfg, repo, "n1",
                                    tmp_path / "runs").compute(
                                        None, "a" * 40, ref)
            report, why = out["report_md"], out["counts"]["ungradeable"]
        return out["verdict"], why, out["new_failures"], report, posts
    return run


# ------------------------------------------------------------ controls

def test_control_good_head_is_green(grade):
    verdict, why, new, _, _ = grade({"tests/test_a.py": GOOD})
    assert (verdict, why, new) == ("GREEN", [], [])


def test_control_known_failure_and_a_skip_stay_green(grade):
    files = {"tests/test_a.py": KNOWN_BAD + GOOD
             + "import pytest\n@pytest.mark.skip\ndef test_s():\n    pass\n"}
    verdict, why, new, _, _ = grade(files, baseline=[KNOWN])
    assert (verdict, why, new) == ("GREEN", [], [])


@pytest.mark.parametrize("addopts", ["-q", "-v", "-x --color=yes"])
def test_control_good_head_with_its_own_settings_is_green(grade, addopts):
    verdict, why, new, _, _ = grade(
        {"tests/test_a.py": GOOD,
         "pytest.ini": f"[pytest]\naddopts = {addopts}\n"})
    assert (verdict, why, new) == ("GREEN", [], [])


def test_control_passing_guard_is_green(grade):
    verdict, why, new, _, _ = grade(
        {"tests/test_a.py": GOOD},
        registry=_registry("tests/test_a.py::test_a"))
    assert (verdict, why, new) == ("GREEN", [], [])


# ------------------------------------- failures that were not counted

@pytest.mark.parametrize("body,test_id", [
    (BROKEN_FIXTURE, "tests/test_a.py::test_a"),
    (BROKEN_TEARDOWN, "tests/test_a.py::test_a"),
    (SUBTEST, "tests/test_a.py::T::test_sub"),
], ids=["setup-error", "teardown-error", "failed-subtest"])
def test_uncounted_failure_is_red_and_named(grade, body, test_id):
    # The baseline failure beside it is what used to hide it.
    verdict, _, new, _, _ = grade({"tests/test_a.py": KNOWN_BAD + body},
                                  baseline=[KNOWN])
    assert verdict == "RED" and new == [test_id]


def test_setup_error_recorded_in_the_baseline_stays_green(grade):
    verdict, why, _, _, _ = grade({"tests/test_a.py": BROKEN_FIXTURE},
                                  baseline=["tests/test_a.py::test_a"])
    assert (verdict, why) == ("GREEN", [])


@pytest.mark.parametrize("addopts", ["-x", "-rN", "-q -q", "--color=yes"])
def test_repo_settings_cannot_hide_a_new_failure(grade, addopts):
    files = {"tests/test_a.py": KNOWN_BAD + BAD,
             "pytest.ini": f"[pytest]\naddopts = {addopts}\n"}
    verdict, why, new, _, _ = grade(files, baseline=[KNOWN])
    assert verdict == "RED" and new == ["tests/test_a.py::test_a"], why


def test_unlisted_failure_is_ungradeable(grade):
    # A repo hook drops the listing: counted, but nobody can name it.
    hook = ("import pytest\n"
            "@pytest.hookimpl(tryfirst=True)\n"
            "def pytest_terminal_summary(terminalreporter):\n"
            "    terminalreporter.reportchars = ''\n")
    verdict, why, _, _, _ = grade({"tests/test_a.py": GOOD + KNOWN_BAD,
                                   "conftest.py": hook})
    assert verdict == "RED" and "listed" in why[0]


# --------------------------------------------- runs that prove nothing

@pytest.mark.parametrize("files,reason", [
    ({"tests/test_a.py": BAD, "conftest.py": SKIP_ALL},
     "no test passed or failed"),
    ({"tests/test_a.py": BAD, "conftest.py": "import os\nos._exit(0)\n"},
     "ended before finishing"),
    ({"tests/test_a.py": GOOD + "def test_b():\n    import os\n"
                                "    os._exit(0)\n"},
     "ended before finishing"),
    ({"tests/test_a.py": "import module_that_is_missing\n"}, "exit code 2"),
    ({"tests/note.txt": ""}, "exit code 5"),
], ids=["all-skipped", "exit-at-start", "exit-midway", "import-error",
        "no-tests"])
def test_run_that_proves_nothing_is_ungradeable(grade, files, reason):
    verdict, why, _, report, posts = grade(files)
    assert verdict == "RED" and reason in why[0]
    assert "## Ungradeable" in report and reason in report
    for _, desc in posts:
        assert reason in desc[:140]


def test_test_file_left_out_of_checkout_is_ungradeable(grade):
    verdict, why, _, _, _ = grade({"tests/test_a.py": GOOD},
                                  skipped=["tests/test_big.py"])
    assert verdict == "RED" and "tests/test_big.py" in why[0]


def test_large_data_file_left_out_stays_green(grade):
    verdict, why, _, _, _ = grade({"tests/test_a.py": GOOD},
                                  skipped=["data/big.json"])
    assert (verdict, why) == ("GREEN", [])


# --------------------------------------------------- the fix registry

def test_unreadable_registry_is_ungradeable(grade):
    verdict, why, _, _, _ = grade({"tests/test_a.py": GOOD}, registry=None)
    assert verdict == "RED" and "registry unreadable" in why[0]


@pytest.mark.parametrize("guard", ["tests/test_g.py",
                                   "tests/test_g.py::test_g"])
def test_skipped_guard_is_red(grade, guard):
    files = {"tests/test_a.py": GOOD,
             "tests/test_g.py": "import pytest\n@pytest.mark.skip\n"
                                "def test_g():\n    pass\n"}
    verdict, _, new, _, _ = grade(files, registry=_registry(guard))
    assert verdict == "RED" and "no test passed or failed" in new[0]


@pytest.mark.parametrize("lost", ["pull", "tip", "compare", "files"])
def test_unreadable_revert_check_is_ungradeable(grade, monkeypatch, lost):
    def gh(method, path, payload=None, **kw):
        kind = ("files" if "/files" in path else "compare"
                if "/compare/" in path else "tip" if "/git/ref/" in path
                else "pull")
        if kind == lost:
            return None
        return {"files": [], "compare": {"files": []},
                "tip": {"object": {"sha": "c" * 40}},
                "pull": {"base": {"sha": "b" * 40}}}[kind]
    monkeypatch.setattr(holoci, "gh_or_none", gh)
    verdict, why, _, _, _ = grade({"tests/test_a.py": GOOD},
                                  ref="PR #7 (x)")
    assert verdict == "RED" and "revert check" in why[0]


def _wire(monkeypatch, tree, blob=b""):
    seen = []

    def gh(method, path, payload=None, **kw):
        seen.append(path)
        return ({"object": {"sha": "c" * 40}} if "/git/ref/" in path
                else tree)
    monkeypatch.setattr(holoci, "gh_or_none", gh)
    monkeypatch.setattr(holoci, "_cached_blob", lambda slug, sha: blob)
    return seen


def test_loader_tells_absent_from_unreadable(monkeypatch):
    seen = _wire(monkeypatch, {"tree": []})
    assert holoci.load_registry("x/y", "trunk") == NO_REGISTRY
    assert seen[0].endswith("/heads/trunk")
    _wire(monkeypatch, {"tree": [], "truncated": True})
    assert holoci.load_registry("x/y") is None
    _wire(monkeypatch, None)
    assert holoci.load_registry("x/y") is None


@pytest.mark.parametrize("blob", [b"not json", b"[]", b"{}"])
def test_malformed_registry_is_unreadable(monkeypatch, blob):
    _wire(monkeypatch, {"tree": [{"path": "ops/fix-registry.json",
                                  "type": "blob", "sha": "d" * 40}]}, blob)
    assert holoci.load_registry("x/y") is None
