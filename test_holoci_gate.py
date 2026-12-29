"""audit_merges returns {complete, retry_owed, filed} since the
2026-12-13 economy swap; filed carries the old list.

The merge-gate additions to HoloCI (2026-12-07): the docs-only
skip classifier and the break-glass audit. The planted cases are
the point — a code file anywhere in the diff must fire the full
run, and a refused break-glass status write must leave the PR
unaudited so the next pass retries."""
import sys, os
import urllib.error

import pytest
sys.path.insert(0, os.path.dirname(__file__))
import holoci
from holoci import is_docs_only, audit_decision


def test_docs_only_prose_and_images():
    assert is_docs_only(["docs/PLANS.md", "research/note-2026-12-07.md"])
    assert is_docs_only(["reports/doctor/2026-12-07.md",
                         "reports/doctor/terms/publicnode.txt"])
    assert is_docs_only(["docs/mockups/chart.png", "README.md"])


def test_code_anywhere_fires_the_run():
    # a .py under a "docs" tree is code (research/ holds .py)
    assert not is_docs_only(["research/grade.py", "research/note.md"])
    assert not is_docs_only(["docs/mockups/telescope/build_mockups.py"])
    # fixtures and data are code class
    assert not is_docs_only(["tests/fixtures/btc_reference_cases.json"])
    assert not is_docs_only(["tests/fixtures/settlement.csv"])
    assert not is_docs_only(["calls/poster/forecast.py"])
    assert not is_docs_only(["live-window/service/client/src/App.tsx"])
    assert not is_docs_only(["public/ride.html"])
    # extensionless and unknown fail toward the run
    assert not is_docs_only(["docs/legal/sources/SHA256SUMS"])
    assert not is_docs_only(["ops/run.sh", "docs/x.md"])
    assert not is_docs_only([])
    assert not is_docs_only(None)


def test_audit_decision():
    assert audit_decision("success", []) == "clean"
    assert audit_decision("failure", []) == "file"
    assert audit_decision(None, []) == "file"
    assert audit_decision("pending", []) == "file"
    assert audit_decision("failure",
                          [{"body": "BREAK-GLASS: runner down, urgent fix"}]) == "clean"
    assert audit_decision("failure",
                          [{"body": "merging now, will explain later"}]) == "file"
    assert audit_decision(None, None) == "file"


def _audit_harness(monkeypatch, tmp_path, refuse, reads=None):
    """One merged PR whose head HoloCI status failed and which
    carries no BREAK-GLASS: comment. `refuse` is a mutable dict:
    while refuse["write"] is true, the status POST is refused
    with a planted 403. `reads` is a mutable dict with the status
    and comments payloads; an exception value is raised instead,
    so a test can plant an unreadable leg and then repair it."""
    head, merge = "a" * 40, "b" * 40
    pr = {"number": 123, "title": "planted merge",
          "merged_at": "2026-12-09T00:00:00Z",
          "head": {"sha": head}, "merge_commit_sha": merge}
    calls = []
    if reads is None:
        reads = {}
    reads.setdefault("status", {"statuses": [{"context": "HoloCI",
                                                "state": "failure"}]})
    reads.setdefault("comments", [])

    def fake_gh(method, path, payload=None, slug=None, **kw):
        calls.append((method, path, payload))
        if method == "GET" and "/pulls?state=closed" in path:
            prs = [pr]
            if reads.get("second"):
                prs.append({"number": 124, "title": "following",
                            "merged_at": "2026-12-09T00:00:00Z",
                            "head": {"sha": "c" * 40},
                            "merge_commit_sha": "d" * 40})
            return prs
        if method == "GET" and path.endswith("/status"):
            if isinstance(reads["status"], Exception):
                raise reads["status"]
            return reads["status"]
        if method == "GET" and "/comments" in path:
            if "/issues/124/" in path:
                return []
            if isinstance(reads["comments"], Exception):
                raise reads["comments"]
            return reads["comments"]
        if method == "POST" and "/statuses/" in path:
            if refuse["write"]:
                raise urllib.error.HTTPError(
                    path, refuse.get("code", 403), "Forbidden",
                    refuse.get("headers"), None)
            return {"id": 1}
        raise AssertionError(f"unexpected gh call: {method} {path}")

    def fake_gh_or_none(method, path, payload=None, **kw):
        # The pre-fix shape: any exception becomes None. Kept so
        # these tests read red on code that still routes the audit
        # inputs through gh_or_none.
        try:
            return fake_gh(method, path, payload)
        except Exception:
            return None

    monkeypatch.setattr(holoci, "gh", fake_gh)
    monkeypatch.setattr(holoci, "gh_or_none", fake_gh_or_none)
    cfg_repo = {"name": "example-repo",
                "slug": "owner/example-repo",
                "status_context": "HoloCI",
                "enforce_from": "2026-12-08T01:22:00Z"}
    state = holoci.State(tmp_path / "state.json")
    return cfg_repo, state, calls, merge


def test_break_glass_finding_is_a_failing_status_on_the_merge_commit(
        monkeypatch, tmp_path):
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False})
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == [123]
    writes = [c for c in calls if c[0] == "POST"]
    # The gate's token has no Issues write, by design: the one write
    # is the failing HoloCI/break-glass status on the merge commit.
    assert len(writes) == 1
    method, path, payload = writes[0]
    assert path == ("/repos/owner/example-repo"
                    f"/statuses/{merge}")
    assert payload["state"] == "failure"
    assert payload["context"] == "HoloCI/break-glass"
    assert "PR #123" in payload["description"]
    assert "failure" in payload["description"]
    assert "BREAK-GLASS:" in payload["description"]
    assert len(payload["description"]) <= 140
    audited = state.repo("example-repo")["audited_merges"]
    assert audited["123"]["verdict"] == "file"


def test_refused_break_glass_write_leaves_the_pr_unaudited(
        monkeypatch, tmp_path, capsys):
    refuse = {"write": True}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, refuse)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == []
    audited = state.repo("example-repo")["audited_merges"]
    assert "123" not in audited
    assert "PR #123" in capsys.readouterr().err
    # The next pass retries the same PR once the write is accepted.
    refuse["write"] = False
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == [123]
    assert audited["123"]["verdict"] == "file"
    status_posts = [c for c in calls
                    if c[0] == "POST" and "/statuses/" in c[1]]
    assert len(status_posts) == 2


def _http(code, headers=None):
    return urllib.error.HTTPError("/planted", code, "planted",
                                  headers, None)


def test_unreadable_status_is_unknown_never_absent(
        monkeypatch, tmp_path, capsys):
    # Review fault: an unreadable status read must not
    # become "(absent)" — no failing POST, no audited mark, retry.
    reads = {"status": _http(500)}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == []
    assert [c for c in calls if c[0] == "POST"] == []
    audited = state.repo("example-repo")["audited_merges"]
    assert "123" not in audited
    err = capsys.readouterr().err
    assert "PR #123" in err and "UNREADABLE" in err
    reads["status"] = {"statuses": [{"context": "HoloCI",
                                      "state": "failure"}]}
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == [123]


def test_unreadable_comments_leave_the_pr_unaudited(
        monkeypatch, tmp_path, capsys):
    # A plain 403 (no rate-limit signal) on comments is unreadable,
    # not "no BREAK-GLASS: reason": the reason may be sitting there.
    reads = {"comments": _http(403)}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == []
    assert [c for c in calls if c[0] == "POST"] == []
    audited = state.repo("example-repo")["audited_merges"]
    assert "123" not in audited
    assert "UNREADABLE" in capsys.readouterr().err
    reads["comments"] = [{"body": "BREAK-GLASS: runner down"}]
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == []
    assert audited["123"]["verdict"] == "clean"
    assert [c for c in calls if c[0] == "POST"] == []


def test_malformed_status_payload_is_unreadable(
        monkeypatch, tmp_path, capsys):
    reads = {"status": None}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == []
    assert [c for c in calls if c[0] == "POST"] == []
    assert "123" not in state.repo(
        "example-repo")["audited_merges"]
    assert "UNREADABLE" in capsys.readouterr().err


def test_successfully_read_absent_status_still_files(
        monkeypatch, tmp_path):
    # Absence is a successful read with no HoloCI status in it.
    reads = {"status": {"statuses": []}, "comments": []}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == [123]
    writes = [c for c in calls if c[0] == "POST"]
    assert len(writes) == 1
    assert "(absent)" in writes[0][2]["description"]


def test_rate_limit_stops_the_pass_dead(monkeypatch, tmp_path):
    # 429, and 403 carrying a rate-limit signal: no further reads,
    # no POST, no audited mark, no alternate route — it propagates.
    reads = {"status": _http(429)}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    with pytest.raises(urllib.error.HTTPError):
        holoci.audit_merges({}, cfg_repo, state)
    assert [c for c in calls if "/comments" in c[1]] == []
    assert [c for c in calls if c[0] == "POST"] == []
    assert "123" not in state.repo(
        "example-repo")["audited_merges"]

    reads = {"comments": _http(403, {"X-RateLimit-Remaining": "0"})}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    with pytest.raises(urllib.error.HTTPError):
        holoci.audit_merges({}, cfg_repo, state)
    assert [c for c in calls if c[0] == "POST"] == []
    assert "123" not in state.repo(
        "example-repo")["audited_merges"]


def test_rate_limited_write_stops_the_pass_dead(monkeypatch, tmp_path):
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": True, "code": 429})
    with pytest.raises(urllib.error.HTTPError):
        holoci.audit_merges({}, cfg_repo, state)
    assert "123" not in state.repo(
        "example-repo")["audited_merges"]


@pytest.mark.parametrize("comments", [
    [None], [{"body": 3}], ["text"], [[]], [{}],
    [{"body": None}], [{"body": ["BREAK-GLASS: x"]}],
    [{"body": "ok"}, None], {"body": "not a list"}, "text", None,
])
def test_malformed_comment_entries_are_unreadable_and_pass_continues(
        monkeypatch, tmp_path, capsys, comments):
    # Review fault: malformed entries must not raise
    # through the pass; PR 123 unknown/unaudited, PR 124 processes.
    reads = {"comments": comments, "second": True}
    cfg_repo, state, calls, merge = _audit_harness(
        monkeypatch, tmp_path, {"write": False}, reads)
    assert holoci.audit_merges({}, cfg_repo, state)["filed"] == [124]
    audited = state.repo("example-repo")["audited_merges"]
    assert "123" not in audited and audited["124"]["verdict"] == "file"
    writes = [c for c in calls if c[0] == "POST"]
    assert len(writes) == 1 and "PR #124" in writes[0][2]["description"]
    err = capsys.readouterr().err
    assert "PR #123" in err and "UNREADABLE" in err and "unknown" in err
