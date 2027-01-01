"""The test-count floor and the docs-only verdict, in the daemon and
in the mesh node. Real pytest runs; only the GitHub wire is stubbed.
The node's half runs on a real throwaway Postgres."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mesh"))
import count_floor  # noqa: E402
import holoci  # noqa: E402
import mesh_test_store  # noqa: E402

MAIN, PR = "main", "PR #7 (x)"
IMPORT = "import pytest\n"


def body(n, prefix="ok"):
    return "".join(f"def test_{prefix}{i}():\n    pass\n" for i in range(n))


def suite(name, n, status="PASS"):
    return {"name": name, "status": status, "counts": {"ran": n}}


# ------------------------------------------------------- what "ran" means

@pytest.mark.parametrize("extra,ran", [
    ("", 2),
    ("def test_x():\n    assert 0\n", 3),
    (IMPORT + "@pytest.mark.skip\ndef test_x():\n    pass\n", 2),
    (IMPORT + "@pytest.mark.xfail\ndef test_x():\n    assert 0\n", 2),
    (IMPORT + "@pytest.fixture\ndef f():\n    raise OSError\n"
     "def test_x(f):\n    pass\n", 3),
    (IMPORT + "@pytest.fixture\ndef f():\n    yield\n    raise OSError\n"
     "def test_x(f):\n    pass\n", 3),
    ("import unittest\nclass T(unittest.TestCase):\n"
     "    def test_x(self):\n        for i in range(4):\n"
     "            with self.subTest(i=i):\n                assert i > 1\n", 3),
    (IMPORT + "@pytest.mark.parametrize('a', [1, 2, 'x - y'])\n"
     "def test_x(a):\n    pass\n", 5),
], ids=["passes", "failure", "skip", "xfail", "setup-error",
        "teardown-error", "subtests", "parameters"])
def test_each_test_that_ran_counts_once(tmp_path, extra, ran):
    (tmp_path / "test_a.py").write_text(body(2) + extra)
    out = holoci.run_suite({"name": "s", "paths": ["test_a.py"]},
                           tmp_path, sys.executable, 60)
    assert out["status"] != "ERROR" and out["counts"]["ran"] == ran


# ------------------------------------------------------- the floor rule

@pytest.mark.parametrize("suites,floor,is_main,short", [
    ([suite("a", 5)], {"a": 5}, False, None),
    ([suite("a", 6)], {"a": 5}, False, None),
    ([suite("a", 4)], {"a": 5}, False, "a: 4 tests ran, its floor is 5"),
    ([suite("a", 4)], {"a": 5}, True, "its floor is 5"),
    ([suite("a", 9)], {"a": 5, "b": 1}, False, "b: not run"),
    ([suite("a", 9), suite("b", 0)], {"a": 5, "b": 1}, False, "b: 0"),
    ([suite("a", 5)], {}, False, "no floor recorded"),
    ([suite("a", 5)], {}, True, None),
    ([], {}, False, "no suite is configured"),
    ([suite("a", 0, "ERROR")], {"a": 5}, False, None),  # ungradeable
])
def test_shortfalls(suites, floor, is_main, short):
    out = count_floor.shortfalls(suites, floor, is_main)
    assert (out == []) if short is None else (short in out[0])


# ------------------------------------------------------- the daemon

@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A gated repo on a stubbed wire. `trees` maps sha -> test file;
    `prs` is the open list; `poll()` returns what was posted."""
    class Repo:
        trees, prs, files, main, posts = {}, [], {}, "a" * 40, []
        cfg = {"runs_dir": str(tmp_path / "runs"), "suite_timeout": 60,
               "state_path": str(tmp_path / "state.json")}
        cfg_repo = {
            "name": "t", "slug": "x/y", "branch": "main",
            "python": sys.executable, "status_context": "HoloCI",
            "baseline_file": str(tmp_path / "baseline.json"),
            "report_dir": "reports/ci",
            "reports_local_dir": str(tmp_path / "reports"),
            "suites": [{"name": "repo", "paths": ["tests"]}]}
        state = holoci.State(tmp_path / "state.json")

        def pr(self, number, sha, files, base="main"):
            self.files[number] = files
            return {"number": number, "base": {"ref": base},
                    "head": {"sha": sha, "ref": "b",
                             "repo": {"full_name": "x/y"}}}

        def poll(self):
            self.posts.clear()
            holoci.poll_repo(self.cfg, self.cfg_repo, self.state)
            return [(p["sha"][0], p["state"]) for p in self.posts]

        @property
        def rs(self):
            return self.state.repo("t")

    r = Repo()
    r.cfg["repos"] = [r.cfg_repo]
    (tmp_path / "baseline.json").write_text(
        json.dumps({"failed_ids": [], "source": "plant"}))
    (tmp_path / "config.json").write_text(json.dumps(r.cfg))

    def checkout(slug, sha, dest):
        f = Path(dest) / "tests" / "test_a.py"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(r.trees[sha])
        return 1, []

    def gh(method, path, payload=None, **kw):
        if method == "POST":
            r.posts.append({"sha": path.rsplit("/", 1)[1], **payload})
            return {"id": 1}
        if "/git/ref/" in path:
            return {"object": {"sha": r.main}}
        if "pulls?state=open" in path:
            return r.prs
        if "/files" in path:
            return r.files[int(path.split("/pulls/")[1].split("/")[0])]
        raise AssertionError(path)

    monkeypatch.delenv("HOLOCI_REPORTS_DIR", raising=False)
    monkeypatch.setattr(holoci, "checkout", checkout)
    monkeypatch.setattr(holoci, "gh", gh)
    monkeypatch.setattr(holoci, "commit_files", lambda s, c: ["a.py"])
    monkeypatch.setattr(holoci, "registry_leg", lambda *a: {
        "failures": [], "warnings": [], "note": "", "checked": 0,
        "unverified": []})
    monkeypatch.setattr(holoci.gb, "run_incremental_audit", lambda *a: None)
    return r


CODE = [{"filename": "a.py"}]
DOCS = [{"filename": "a.md"}]
B, C, D = "b" * 40, "c" * 40, "d" * 40


def test_deleting_a_test_is_red_and_says_why(repo):
    repo.trees = {repo.main: body(3), B: body(2), C: body(3),
                  D: body(2) + IMPORT + "@pytest.mark.skip\n"
                  "def test_ok2():\n    pass\n"}
    repo.prs = [repo.pr(1, B, CODE), repo.pr(2, C, CODE),
                repo.pr(3, D, CODE)]
    assert repo.poll() == [("a", "success"), ("b", "failure"),
                           ("c", "success"), ("d", "failure")]
    said = repo.posts[1]["description"]
    assert "repo: 2 tests ran, its floor is 3" in said and len(said) <= 140
    report = Path(repo.rs["seen"][B]["report"]).read_text()
    assert "## Fewer tests than the floor" in report
    assert repo.poll() == []          # settled: nothing is graded twice


def test_floor_rises_with_main_and_not_with_a_pull_request(repo):
    repo.trees = {repo.main: body(3), B: body(9), C: body(5),
                  D: body(4)}
    repo.prs = [repo.pr(1, B, CODE)]
    repo.poll()
    assert count_floor.of(repo.rs) == {"repo": 3}
    repo.main, repo.prs = C, [repo.pr(2, D, CODE)]
    assert repo.poll() == [("c", "success"), ("d", "failure")]
    assert count_floor.of(repo.rs) == {"repo": 5}


def test_a_drop_on_main_is_red_and_does_not_lower_the_floor(repo):
    repo.trees = {repo.main: body(3), B: body(2), C: body(2)}
    repo.poll()
    repo.main = B
    assert repo.poll() == [("b", "failure")]
    repo.main = C
    assert repo.poll() == [("c", "failure")]
    assert count_floor.of(repo.rs) == {"repo": 3}


def test_a_red_main_still_sets_the_floor(repo):
    repo.trees = {repo.main: body(3) + "def test_x():\n    assert 0\n",
                  B: body(3)}
    repo.prs = [repo.pr(1, B, CODE)]
    assert repo.poll() == [("a", "failure"), ("b", "failure")]
    assert count_floor.of(repo.rs) == {"repo": 4}


def test_main_seen_before_floors_existed_is_graded_once_more(repo):
    repo.trees = {repo.main: body(3), B: body(3)}
    repo.rs["seen"][repo.main] = {"verdict": "GREEN"}
    repo.prs = [repo.pr(1, B, CODE)]
    assert repo.poll() == [("a", "success"), ("b", "success")]
    assert repo.poll() == []


def test_no_floor_is_not_green_and_heals_when_main_can_be_graded(repo):
    repo.trees = {repo.main: "import nothing_here\n", B: body(3),
                  C: body(3)}
    repo.prs = [repo.pr(1, B, CODE)]
    assert repo.poll() == [("a", "failure"), ("b", "failure")]
    assert "no floor recorded" in repo.posts[1]["description"]
    assert repo.poll() == []          # no endless regrading
    repo.main = C
    assert ("c", "success") in repo.poll()
    repo.poll()
    assert repo.rs["seen"][B]["verdict"] == "GREEN"


def _lower(repo, tmp_path, monkeypatch, *extra):
    monkeypatch.setattr(sys, "argv", [
        "holoci.py", "--config", str(tmp_path / "config.json"), *extra])
    holoci.main()


def test_floor_is_lowered_by_a_recorded_act_and_regrades(
        repo, tmp_path, monkeypatch):
    repo.trees = {repo.main: body(3), B: body(2), C: body(2)}
    repo.poll()
    repo.main, repo.prs = B, [repo.pr(1, C, CODE)]
    assert repo.poll() == [("b", "failure"), ("c", "failure")]
    _lower(repo, tmp_path, monkeypatch, "--repo", "t",
           "--lower-floor", "merged two tests into one")
    assert repo.poll() == [("b", "success"), ("c", "success")]
    event = [e for e in repo.rs["events"] if e["type"] == "floor-lowered"]
    assert [(e["from"], e["to"], e["reason"]) for e in event] == [
        ({"repo": 3}, {"repo": 2}, "merged two tests into one")]
    repo.poll()                       # the note is used once
    assert sum(e["type"].startswith("floor-lower")
               for e in repo.rs["events"]) == 1


def test_a_lowering_written_for_another_main_is_refused(
        repo, tmp_path, monkeypatch):
    repo.trees = {repo.main: body(3), B: body(2), C: body(1)}
    repo.poll()
    repo.main = B
    repo.poll()
    _lower(repo, tmp_path, monkeypatch, "--repo", "t", "--lower-floor", "x")
    repo.rs["main_ran"] = {"sha": C, "counts": {"repo": 1}}
    repo.poll()
    assert count_floor.of(repo.rs) == {"repo": 3}
    assert repo.rs["events"][-1]["type"] == "floor-lowering-refused"


@pytest.mark.parametrize("extra,why", [
    (["--lower-floor", "why"], "configured repo"),
    (["--repo", "nope", "--lower-floor", "why"], "configured repo"),
    (["--repo", "t", "--lower-floor", " "], "reason is required")])
def test_lowering_needs_a_repo_and_a_reason(
        repo, tmp_path, monkeypatch, extra, why):
    repo.trees = {repo.main: body(3)}
    repo.poll()
    with pytest.raises(SystemExit) as e:
        _lower(repo, tmp_path, monkeypatch, *extra)
    assert why in str(e.value.code)
    assert not count_floor.request_path(repo.cfg["state_path"],
                                        "t").exists()


# ------------------------------------------------------- docs-only

def test_docs_only_is_pending_never_green_or_red(repo):
    repo.trees = {repo.main: body(1)}
    repo.prs = [repo.pr(1, B, DOCS)]
    assert repo.poll() == [("b", "pending"), ("a", "success")]
    said = repo.posts[0]["description"]
    assert said.startswith("NOT JUDGED") and len(said) <= 140
    assert repo.poll() == []


def test_docs_only_green_from_before_this_rule_is_replaced(repo):
    repo.trees = {repo.main: body(1)}
    repo.rs["seen"][B] = {"verdict": "skipped-docs-only"}
    repo.prs = [repo.pr(1, B, DOCS)]
    assert ("b", "pending") in repo.poll()
    assert repo.poll() == []


@pytest.mark.parametrize("number,base", [(1, "main"), (2, "other")],
                         ids=["base-moved", "second-pr"])
def test_same_head_with_code_in_another_pr_is_run(repo, number, base):
    repo.trees = {repo.main: body(1), B: body(1)}
    repo.prs = [repo.pr(1, B, DOCS, base="other")]
    repo.poll()
    repo.prs = [repo.pr(number, B, CODE, base=base)]
    assert repo.poll() == [("b", "success")]


def test_code_renamed_to_a_document_is_not_docs_only(repo):
    repo.trees = {repo.main: body(2), B: body(1)}
    repo.prs = [repo.pr(1, B, [{"filename": "a.md", "status": "renamed",
                                "previous_filename": "test_a.py"}])]
    assert repo.poll() == [("a", "success"), ("b", "failure")]


@pytest.mark.parametrize("state,note,files,comments,expect", [
    ("pending", holoci.DOCS_ONLY_NOTE, DOCS, [], "not-judged"),
    ("pending", holoci.DOCS_ONLY_NOTE, CODE, [], "file"),
    ("pending", holoci.DOCS_ONLY_NOTE, CODE, ["BREAK-GLASS: y"], "clean"),
    ("pending", "something else", DOCS, [], "file"),
    ("failure", holoci.DOCS_ONLY_NOTE, DOCS, [], "file"),
    ("pending", holoci.DOCS_ONLY_NOTE, [], [], None),
    ("success", "GREEN", CODE, [], "clean"),
], ids=["docs", "code-after-all", "break-glass", "foreign-pending", "red",
        "unreadable", "green"])
def test_merge_audit(tmp_path, monkeypatch, state, note, files, comments,
                     expect):
    posts = []

    def gh(method, path, payload=None, **kw):
        if method == "POST":
            posts.append(payload)
            return {"id": 1}
        if "state=closed" in path:
            return [{"number": 5, "merged_at": "2027-01-02T00:00:00Z",
                     "merge_commit_sha": C, "head": {"sha": B}}]
        if path.endswith("/status"):
            return {"statuses": [{"context": "HoloCI", "state": state,
                                  "description": note}]}
        return files if "/files" in path else [
            {"body": c} for c in comments]

    monkeypatch.setattr(holoci, "gh", gh)
    st = holoci.State(tmp_path / "state.json")
    out = holoci.audit_merges({}, {
        "name": "t", "slug": "x/y", "status_context": "HoloCI",
        "enforce_from": "2027-01-01T00:00:00Z"}, st)
    audited = st.repo("t")["audited_merges"].get("5", {}).get("verdict")
    assert audited == expect
    assert len(posts) == (expect == "file")
    assert out["complete"] is (expect is not None)


# ------------------------------------------------------- the mesh node

@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pytest.importorskip("psycopg")
    try:
        with mesh_test_store.server(tmp_path_factory.mktemp("mesh")) as s:
            yield s
    except mesh_test_store.Unavailable as why:
        pytest.skip(str(why))


@pytest.fixture
def node(server, repo):
    import node_agent
    import store
    from psycopg.conninfo import make_conninfo
    dsn = make_conninfo(server.dsn, dbname=server.fresh_database())
    conn = store.connect(dsn)
    store.enroll(conn, node_id="n1", node_class="house", enrolled_by="t",
                 budget_calls_hr=0)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO baselines(repo, content, content_hash, updated_by)"
            " VALUES ('t', %s, 'h', 't')",
            [json.dumps({"failed_ids": [], "source": "plant"})])
    runner = node_agent.Runner(repo.cfg, repo.cfg_repo, "n1",
                               repo.cfg["runs_dir"])
    poster = node_agent.Poster(repo.cfg, repo.cfg_repo, "n1",
                               single_node_mode=True)
    poster.standing_state = lambda sha: None

    class Node:
        pass
    n = Node()
    n.conn, n.store, n.poster = conn, store, poster

    def grade(sha, label, kind="pr"):
        repo.posts.clear()
        store.enqueue(conn, repo="t", sha=sha, ref_label=label, kind=kind,
                      suite_profile_hash="p", enqueued_by="t")
        out = runner.execute(store.claim(conn, node_id="n1", repo="t"),
                             conn_factory=lambda: store.connect(dsn))
        assert poster.post_for(conn, "t", sha)["outcome"] == "posted"
        return out["verdict"], repo.posts[0]["state"], \
            repo.posts[0]["description"]
    n.grade = grade
    yield n
    conn.close()


def test_node_floor(node, repo):
    E = "e" * 40
    repo.trees = {repo.main: body(3), B: body(2), C: body(9),
                  D: body(2), E: body(2)}
    floor = lambda: node.store.test_floor(node.conn, "t", "main")  # noqa: E731
    verdict, _, said = node.grade(D, PR)
    assert verdict == "RED" and "no floor recorded" in said
    assert node.grade(repo.main, MAIN, "main")[:2] == ("GREEN", "success")
    verdict, state, said = node.grade(B, PR)
    assert (verdict, state) == ("RED", "failure")
    assert "repo: 2 tests ran, its floor is 3" in said
    assert node.grade(C, PR)[0] == "GREEN" and floor() == {"repo": 3}
    assert node.grade(E, MAIN, "main")[0] == "RED"
    assert floor() == {"repo": 3}
    with pytest.raises(ValueError):
        node.store.lower_floor(node.conn, repo="t", branch="main",
                               by="t", reason=" ")
    act = node.store.lower_floor(node.conn, repo="t", branch="main",
                                 by="t", reason="merged two")
    assert (act["from"], act["to"]) == ({"repo": 3}, {"repo": 2})
    assert floor() == {"repo": 2}


def test_node_floor_ignores_runs_that_did_not_finish(node, repo):
    bad = {"repo": {"ran": 50}, "ungradeable": ["x"]}
    for sha, counts in ((B, bad), (C, {"repo": {"ran": 60}})):
        node.store.enqueue(node.conn, repo="t", sha=sha, ref_label=MAIN,
                           kind="main", suite_profile_hash="p",
                           enqueued_by="t")
        c = node.store.claim(node.conn, node_id="n1", repo="t")
        node.store.complete(node.conn, node_id="n1", repo="t", sha=sha,
                            claim_epoch=c["claim_epoch"], verdict="RED",
                            failure_set=[], counts=counts, report_md="")
    assert node.store.test_floor(node.conn, "t", "main") == {}


def test_node_docs_only_is_not_judged_and_not_verified(node):
    verdict, state, said = node.grade(B, PR, "docs-skip")
    assert (verdict, state) == ("NOT JUDGED", "pending")
    assert said == holoci.DOCS_ONLY_NOTE
    row = node.store.completion(node.conn, "t", B)
    assert "NOT JUDGED" in row["report_md"]
    assert "GREEN" not in row["report_md"]
    assert node.store.enqueue_verification(
        node.conn, repo="t", sha=B, enqueued_by="t") is None


def test_the_three_store_copies_are_the_same():
    copies = {(ROOT / d / "store.py").read_bytes()
              for d in ("mesh", "baby", "center")}
    assert len(copies) == 1
