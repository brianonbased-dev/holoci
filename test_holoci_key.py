"""The gate's credentials stay out of reach of the code it tests
(2026-12-31). A real gate process is started with made-up secrets in
its environment and grades a tree whose test hunts for them: in its
own environment, in every readable /proc entry, and in a key file
only the gate may read. The thief reports through a file, so a test
here reads what it found, not whether it passed."""
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mesh"))
import holoci  # noqa: E402
import node_agent  # noqa: E402
import suite_env  # noqa: E402

AS_ROOT = os.geteuid() == 0
MARK = "planted-not-a-real-secret"
SECRETS = {"HOLOCI_GITHUB_TOKEN": f"{MARK}-1",
           "HOLOCI_MESH_DSN": f"{MARK}-2",
           "HTTPS_PROXY": f"http://{MARK}-3@proxy.invalid",
           "SOME_OTHER_KEY": f"{MARK}-4"}
THIEF = f'''
import glob, json, os
def test_hunt():
    found = {{"uid": os.getuid(), "groups": os.getgroups(),
             "env": [], "proc": [], "file": False,
             "saw": dict(os.environ)}}
    mark = {MARK!r}
    found["env"] = [k for k, v in os.environ.items() if mark in v]
    for p in glob.glob("/proc/[0-9]*/environ"):
        try:
            if mark.encode() in open(p, "rb").read():
                found["proc"].append(p)
        except OSError:
            pass
    try:
        found["file"] = mark in open(KEYFILE).read()
    except OSError:
        pass
    open("loot.json", "w").write(json.dumps(found))
'''
GATE = '''
import json, sys
sys.path.insert(0, sys.argv[1])
import holoci
suite = {"name": "repo", "paths": ["tests"], "env": {"ASKED_FOR": "yes"}}
print(json.dumps(holoci.run_suite(suite, sys.argv[2], sys.executable, 60)))
'''


def _gate(tmp_path, user=None, **env):
    tree = tmp_path / "run" / "tree"
    (tree / "tests").mkdir(parents=True)
    key = tmp_path / "gate.key"
    key.write_text(MARK)
    key.chmod(0o600)
    (tree / "tests" / "test_thief.py").write_text(
        THIEF.replace("KEYFILE", repr(str(key))))
    # A root gate that also carries root's group, as a service does.
    kw = {"extra_groups": [0]} if AS_ROOT else {}
    if user:
        for p in [tmp_path, *tmp_path.rglob("*")]:
            os.chown(p, user.pw_uid, user.pw_gid)
        kw = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    base = {"PATH": os.environ["PATH"], "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "-c", GATE, str(ROOT), str(tree)],
                       env={**base, **SECRETS, **env}, cwd=tmp_path,
                       capture_output=True, text=True, timeout=120, **kw)
    assert r.returncode == 0, r.stderr
    loot = tree / "loot.json"
    return (json.loads(r.stdout),
            json.loads(loot.read_text()) if loot.exists() else None)


def _assert_empty_handed(result, loot):
    assert result["status"] == "PASS", result
    assert loot["env"] == [] and loot["proc"] == []
    assert loot["saw"]["ASKED_FOR"] == "yes"
    assert loot["saw"]["LC_ALL"] == "C.UTF-8"


@pytest.mark.skipif(not AS_ROOT, reason="needs root to start a root gate")
def test_root_gate_suite_finds_nothing(tmp_path):
    result, loot = _gate(tmp_path)
    _assert_empty_handed(result, loot)
    assert loot["uid"] == pwd.getpwnam("nobody").pw_uid
    assert 0 not in loot["groups"]
    assert loot["file"] is False
    assert loot["saw"]["HOME"] == loot["saw"]["TMPDIR"]
    assert loot["saw"]["HOME"].startswith(str(tmp_path / "run"))
    # its private home is gone afterwards
    assert list((tmp_path / "run").glob("suite-home-*")) == []


def test_plain_user_gate_suite_finds_nothing(tmp_path):
    # The stated bound: a file this same user can read stays readable,
    # so the key file is not asserted here.
    result, loot = _gate(tmp_path,
                         user=pwd.getpwnam("nobody") if AS_ROOT else None)
    _assert_empty_handed(result, loot)


@pytest.mark.skipif(not AS_ROOT, reason="only a root gate changes user")
@pytest.mark.parametrize("name,why", [
    ("root", "is root"), ("no-such-user-here", "does not exist")])
def test_root_gate_refuses_rather_than_run_as_root(tmp_path, name, why):
    result, loot = _gate(tmp_path, HOLOCI_SUITE_USER=name)
    assert result["status"] == "ERROR" and why in result["note"]
    assert loot is None


@pytest.mark.skipif(not AS_ROOT, reason="only a root gate changes user")
def test_root_gate_refuses_when_the_user_cannot_reach_the_tree(tmp_path):
    (tmp_path / "run").mkdir()
    (tmp_path / "run").chmod(0o700)
    (tmp_path / "run" / "tree" / "tests").mkdir(parents=True)
    r = holoci.run_suite({"name": "repo", "paths": ["tests"]},
                         tmp_path / "run" / "tree", sys.executable, 60)
    assert r["status"] == "ERROR" and "cannot run pytest here" in r["note"]


@pytest.mark.skipif(not AS_ROOT, reason="only a root gate changes user")
def test_handover_never_follows_a_link(tmp_path):
    target = tmp_path / "gate-file"
    target.write_text("x")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "link").symlink_to(target)
    suite_env._give(tree, pwd.getpwnam("nobody"))
    assert target.stat().st_uid == 0
    assert (tree / "link").lstat().st_uid != 0


def test_suite_config_cannot_hand_over_a_gate_setting(tmp_path):
    r = holoci.run_suite({"name": "repo", "paths": ["tests"],
                          "env": {"HOLOCI_GITHUB_TOKEN": "x"}},
                         tmp_path, sys.executable, 60)
    assert r["status"] == "ERROR" and "may not set" in r["note"]


# -------------------------------------------------------------- forks

SLUG = "x/y"


def _pr(full_name, sha="b" * 40):
    repo = None if full_name is None else {"full_name": full_name}
    return {"number": 7, "head": {"sha": sha, "ref": "b", "repo": repo}}


@pytest.fixture
def poll(tmp_path, monkeypatch):
    ran, posts = [], []
    state = holoci.State(tmp_path / "state.json")
    cfg = {"name": "t", "slug": SLUG, "branch": "main",
           "report_dir": "reports/ci", "status_context": "HoloCI"}
    state.repo("t")["seen"]["a" * 40] = {"verdict": "GREEN"}
    monkeypatch.setattr(holoci, "run_once",
                        lambda c, r, sha, label, st: ran.append(sha))
    monkeypatch.setattr(holoci, "post_status",
                        lambda r, sha, v, d: posts.append((sha, v, d)))
    monkeypatch.setattr(holoci.gb, "run_incremental_audit",
                        lambda *a: None)

    def go(pr, files=("a.py",)):
        ran.clear(), posts.clear()
        monkeypatch.setattr(holoci, "pr_files", lambda s, n: list(files))
        monkeypatch.setattr(
            holoci, "gh", lambda m, p, *a, **k: [pr] if "pulls?" in p
            else {"object": {"sha": "a" * 40}})
        holoci.poll_repo({}, cfg, state)
        return list(ran), list(posts)
    return go


def test_same_repo_head_is_graded(poll):
    assert poll(_pr("X/Y")) == (["b" * 40], [])


@pytest.mark.parametrize("name", ["stranger/y", None])
def test_fork_head_is_never_run_and_told_once(poll, name):
    ran, posts = poll(_pr(name))
    assert ran == [] and [p[1] for p in posts] == ["RED"]
    assert "fork" in posts[0][2] and len(posts[0][2]) <= 140
    assert poll(_pr(name)) == ([], [])


def test_refused_commit_is_graded_once_pushed_to_the_repo(poll):
    poll(_pr("stranger/y"))
    assert poll(_pr(SLUG)) == (["b" * 40], [])


@pytest.mark.parametrize("name,expect", [
    (SLUG, [("b" * 40, "pr")]), ("stranger/y", []), (None, [])])
def test_mesh_discoverer_queues_no_fork(monkeypatch, name, expect):
    st = node_agent.store
    queued = []
    monkeypatch.setattr(st, "has_result", lambda c, n, s: s == "a" * 40)
    monkeypatch.setattr(st, "work_row", lambda c, n, s: None)
    monkeypatch.setattr(
        st, "enqueue",
        lambda c, **k: queued.append((k["sha"], k["kind"])) or True)
    monkeypatch.setattr(holoci, "pr_files", lambda s, n: ["a.py"])
    monkeypatch.setattr(
        holoci, "gh", lambda m, p, *a, **k: [_pr(name)] if "pulls?" in p
        else {"object": {"sha": "a" * 40}})
    repo = {"name": "t", "slug": SLUG, "branch": "main",
            "report_dir": "reports/ci", "suites": []}
    out = node_agent.Discoverer({}, repo, "n1").poll(None)
    assert queued == expect
    assert out["refused_forks"] == ([] if expect else ["b" * 40])
