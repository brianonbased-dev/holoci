"""Gap G8 (token scope, by design):
the report leg is disk-only. The design scopes the gate's token
to Commit statuses write, Contents read, Pull requests read — no
Contents write — so file_report writes to the local reports
directory (path from env) and the daemon makes no contents-API
writes and creates no branches. The plants are the point: every
test here fails on the old branch-push code and passes on the
local path."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import holoci


def _no_github(monkeypatch):
    calls = []

    def rec(method, path, payload=None, **kw):
        calls.append((method, path))
        raise AssertionError(f"report leg must not call GitHub: {method} {path}")

    monkeypatch.setattr(holoci, "gh", rec)
    monkeypatch.setattr(holoci, "gh_or_none", rec)
    return calls


def test_file_report_writes_to_local_dir_and_makes_no_github_calls(monkeypatch, tmp_path):
    _no_github(monkeypatch)
    monkeypatch.setenv("HOLOCI_REPORTS_DIR", str(tmp_path))
    cfg, repo = {}, {"slug": "x/y"}
    assert holoci.file_report(cfg, repo, "r1.md", "# verdict") == "written"
    assert (tmp_path / "r1.md").read_text() == "# verdict"
    assert holoci.file_report(cfg, repo, "r1.md", "# verdict") == "unchanged"
    assert holoci.file_report(cfg, repo, "sub/r2.md", "x") == "written"
    assert (tmp_path / "sub" / "r2.md").read_text() == "x"


def test_run_once_makes_no_contents_or_refs_writes(monkeypatch, tmp_path):
    calls = []

    def rec(method, path, payload=None, **kw):
        calls.append((method, path))
        return {}

    monkeypatch.setattr(holoci, "gh", rec)
    monkeypatch.setattr(holoci, "gh_or_none", rec)
    monkeypatch.setattr(holoci, "checkout", lambda slug, sha, dest: (0, 0))
    monkeypatch.setattr(holoci, "registry_leg", lambda *a, **k: {"failures": []})
    monkeypatch.delenv("HOLOCI_REPORTS_DIR", raising=False)

    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"failed_ids": [], "source": "test"}))
    cfg = {"runs_dir": str(tmp_path / "runs"), "suite_timeout": 60}
    repo = {"name": "t", "slug": "x/y", "branch": "main",
            "baseline_file": str(baseline), "python": "python3",
            "suites": [], "status_context": "HoloCI",
            "report_dir": "reports/ci",
            "reports_local_dir": str(tmp_path / "reports")}
    state = holoci.State(str(tmp_path / "state.json"))
    out = holoci.run_once(cfg, repo, "a" * 40, "main", state)

    assert out["verdict"] == "GREEN"
    filed = list((tmp_path / "reports").glob("*.md"))
    assert len(filed) == 1 and "aaaa" in filed[0].name
    writes = [(m, p) for (m, p) in calls
              if m in ("PUT", "POST", "PATCH", "DELETE") and "/contents/" in p]
    assert writes == [], f"contents-API writes during a run: {writes}"
    ref_creates = [(m, p) for (m, p) in calls if m == "POST" and "/git/refs" in p]
    assert ref_creates == [], f"branch creation during a run: {ref_creates}"
    # the one GitHub write the daemon keeps: the commit status
    assert any(m == "POST" and "/statuses/" in p for (m, p) in calls)


def test_configs_carry_no_report_branch_setting():
    # Public adaptation: the original form of this
    # test reads the operator's live configs (config.json,
    # config.railway.json), which never ship. The public tree's
    # shipped config is config.example.json; the same assertions
    # run over it.
    here = os.path.dirname(__file__)
    for fname in ("config.example.json",):
        cfg = json.loads(open(os.path.join(here, fname)).read())
        for repo in cfg["repos"]:
            assert "report_branch" not in repo, f"{fname} still sets report_branch"
            assert repo.get("reports_local_dir"), f"{fname} lacks reports_local_dir"
