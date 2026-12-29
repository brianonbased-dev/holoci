"""The fix-registry leg (2026-12-07): presence, guard pass, and
revert naming. The plants are the approved ones — a deleted guard
goes red, a revert of a registered invariant goes red AND named,
a clean PR is untouched."""
import base64, json, os, sys
sys.path.insert(0, os.path.dirname(__file__))
import holoci

REG = {"entries": [{
    "id": "demo-invariant",
    "invariant": "demo",
    "guard_test": "tests/test_guard_demo.py::test_the_guard",
    "files": ["src/thing.py"],
    "landed_pr": 1, "date": "2026-12-07"}]}

CFG = {"runs_dir": "/tmp", "suite_timeout": 60}
REPO = {"name": "example-repo", "slug": "x/y", "branch": "main",
        "python": sys.executable, "baseline_file": "/dev/null",
        "status_context": "HoloCI"}


def _tree(tmp_path, with_guard=True):
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "thing.py").write_text("x = 1\n")
    if with_guard:
        (tmp_path / "tests" / "test_guard_demo.py").write_text(
            "def test_the_guard():\n    assert True\n")
    return str(tmp_path)


def _blobs_route(payload):
    def fake(method, path, payload=None, **kw):
        if "git/ref/heads/main" in path: return {"object": {"sha": "c" * 40}}
        if "git/trees/" in path:
            return {"tree": [{"path": "ops/fix-registry.json",
                              "type": "blob", "sha": "d" * 40}]}
        if "git/blobs/" in path: return {"content": payload}
        return None
    return fake


def _stub_registry(monkeypatch):
    payload = base64.b64encode(json.dumps(REG).encode()).decode()
    monkeypatch.setattr(holoci, "gh_or_none", _blobs_route(payload))
    monkeypatch.setattr(holoci, "_cached_blob",
                        lambda slug, sha: base64.b64decode(payload))


def test_registry_reads_blobs_route_not_contents(monkeypatch):
    # The contents API serves cached copies of heavily-fetched paths
    # (house rule, 2026-12-07). This stub serves a STALE registry via
    # contents and the real one via the blobs route; the loader must
    # return the blobs one. Reverting the loader to the contents read
    # turns this test red.
    fresh = base64.b64encode(json.dumps(REG).encode()).decode()
    stale = base64.b64encode(json.dumps({"entries": []}).encode()).decode()
    blobs = _blobs_route(fresh)
    def fake(method, path, payload=None, **kw):
        if "/contents/" in path: return {"content": stale}
        return blobs(method, path)
    monkeypatch.setattr(holoci, "gh_or_none", fake)
    monkeypatch.setattr(holoci, "_cached_blob",
                        lambda slug, sha: base64.b64decode(fresh))
    reg = holoci.load_registry("x/y")
    assert reg is not None and len(reg["entries"]) == 1


def test_guard_present_and_passing_is_clean(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main", _tree(tmp_path))
    assert out["failures"] == [] and out["warnings"] == [] and out["checked"] == 1


def test_guard_deleted_goes_red(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main",
                              _tree(tmp_path, with_guard=False))
    assert len(out["failures"]) == 1 and "guard missing" in out["failures"][0]


def test_guard_failing_goes_red(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    tree = _tree(tmp_path)
    (tmp_path / "tests" / "test_guard_demo.py").write_text(
        "def test_the_guard():\n    assert False\n")
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main", tree)
    assert len(out["failures"]) == 1 and "guard failed" in out["failures"][0]


def _stub_pr(monkeypatch, pr_files, main_files):
    payload = base64.b64encode(json.dumps(REG).encode()).decode()
    blobs = _blobs_route(payload)
    def fake(method, path, payload=None, **kw):
        if "git/ref/heads/main" in path or "git/trees/" in path or "git/blobs/" in path:
            return blobs(method, path)
        if "/pulls/7" in path and "files" not in path:
            return {"base": {"sha": "b" * 40}}
        if "git/ref" in path: return {"object": {"sha": "c" * 40}}
        if "compare" in path: return {"files": [{"filename": f} for f in main_files]}
        if "files" in path: return pr_files
        return None
    monkeypatch.setattr(holoci, "gh_or_none", fake)
    monkeypatch.setattr(holoci, "_cached_blob",
                        lambda slug, sha: base64.b64decode(payload))


def test_invariant_revert_is_red_and_named(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    _stub_pr(monkeypatch,
             pr_files=[{"filename": "src/thing.py", "deletions": 5}],
             main_files=["src/thing.py"])
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "PR #7 (x)", _tree(tmp_path))
    assert len(out["failures"]) == 1
    assert "demo-invariant" in out["failures"][0] and "src/thing.py" in out["failures"][0]


def test_stale_base_deletion_elsewhere_warns_only(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    _stub_pr(monkeypatch,
             pr_files=[{"filename": "src/other.py", "deletions": 5}],
             main_files=["src/other.py"])
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "PR #7 (x)", _tree(tmp_path))
    assert out["failures"] == [] and len(out["warnings"]) == 1


def test_clean_docs_pr_untouched(tmp_path, monkeypatch):
    _stub_registry(monkeypatch)
    _stub_pr(monkeypatch,
             pr_files=[{"filename": "docs/note.md", "deletions": 0}],
             main_files=["src/thing.py"])
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "PR #7 (x)", _tree(tmp_path))
    assert out["failures"] == [] and out["warnings"] == []


REG_JS = {"entries": [{
    "id": "js-guard-invariant",
    "invariant": "demo js guard",
    "guard_test": "client/test/demo.test.mjs",
    "files": ["src/thing.py"],
    "landed_pr": 2, "date": "2026-12-09"}]}


def _stub_registry_js(monkeypatch):
    payload = base64.b64encode(json.dumps(REG_JS).encode()).decode()
    monkeypatch.setattr(holoci, "gh_or_none", _blobs_route(payload))
    monkeypatch.setattr(holoci, "_cached_blob",
                        lambda slug, sha: base64.b64decode(payload))


def _tree_js(tmp_path, present=True, shaped=True):
    (tmp_path / "client" / "test").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "thing.py").write_text("x = 1\n")
    if present:
        body = ('import { test } from "node:test";\n' if shaped
                else "// not a test file\n")
        (tmp_path / "client" / "test" / "demo.test.mjs").write_text(body)
    return str(tmp_path)


def test_js_guard_present_and_shaped_warns_not_fails(tmp_path, monkeypatch):
    _stub_registry_js(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main",
                              _tree_js(tmp_path))
    assert out["failures"] == [], out
    assert any("presence-verified" in w for w in out["warnings"]), out


def test_js_guard_deleted_goes_red(tmp_path, monkeypatch):
    _stub_registry_js(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main",
                              _tree_js(tmp_path, present=False))
    assert any("guard missing" in f for f in out["failures"]), out


def test_js_guard_shapeless_goes_red(tmp_path, monkeypatch):
    _stub_registry_js(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main",
                              _tree_js(tmp_path, shaped=False))
    assert any("guard missing" in f for f in out["failures"]), out


REG_PY_FILE = {"entries": [{
    "id": "py-file-guard-invariant",
    "invariant": "demo whole-file python guard",
    "guard_test": "tests/test_guard_demo.py",
    "files": ["src/thing.py"],
    "landed_pr": 3, "date": "2026-12-11"}]}


def _stub_registry_py_file(monkeypatch):
    payload = base64.b64encode(json.dumps(REG_PY_FILE).encode()).decode()
    monkeypatch.setattr(holoci, "gh_or_none", _blobs_route(payload))
    monkeypatch.setattr(holoci, "_cached_blob",
                        lambda slug, sha: base64.b64decode(payload))


def test_plain_python_guard_file_runs_whole_file(tmp_path, monkeypatch):
    # A registered guard file with no ::target: the leg called a
    # runnable Python file "unrunnable" and every head went
    # registry-red. A plain .py guard runs as a whole pytest file.
    _stub_registry_py_file(monkeypatch)
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main", _tree(tmp_path))
    assert out["failures"] == [] and out["warnings"] == [], out


def test_plain_python_guard_file_failing_goes_red(tmp_path, monkeypatch):
    _stub_registry_py_file(monkeypatch)
    tree = _tree(tmp_path)
    (tmp_path / "tests" / "test_guard_demo.py").write_text(
        "def test_the_guard():\n    assert True\n"
        "def test_second_guard():\n    assert False\n")
    out = holoci.registry_leg(CFG, REPO, "a" * 40, "main", tree)
    assert any("guard failed" in f for f in out["failures"]), out
