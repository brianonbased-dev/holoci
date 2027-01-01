#!/usr/bin/env python3
"""Step-3 protocol fault suite (BUILD-3): MESH-DESIGN §8 classes
2 and 8, plus class 4's step-3 half (§10.3 names class 4 inside
step 3's suite; its two-machine half rides step 4/5).

Runs against the SHADOW store only (refuses any other database)
under throwaway repos `mesh-fault-suite` / `mesh-fault-suite-plant`.
Zero GitHub calls: the poster's status read/post are replaced by
a local fake surface, and the real holoci.gh is armed to raise if
any exercised path reaches it.

Fault-first shape (house law): every class runs its scenario
against a deliberately broken variant of the one mechanism it
guards (the PLANT functions below — scratch logic inside this
file, never touching store.py) where the class's assertions must
FAIL in the named way (the red), and then against the real
protocol where the same assertions must hold (the green).

Re-run whole:
  provide HOLOCI_MESH_DSN naming a THROWAWAY store (the suite
  refuses any database whose name does not mark it as a shadow),
  then run this file with a Python that has psycopg.
Prints PASS/FAIL per check, writes results.json under
HOLOCI_FAULT_SUITE_OUT (default <tree>/fault-suite-results),
exit 1 if any check fails.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

MESH_DIR = Path(__file__).resolve().parent
HOLOCI_DIR = MESH_DIR.parent
sys.path.insert(0, str(MESH_DIR))
sys.path.insert(0, str(HOLOCI_DIR))

import store  # noqa: E402
import holoci  # noqa: E402
import node_agent  # noqa: E402

REPO = "mesh-fault-suite"
REPO_PLANT = "mesh-fault-suite-plant"
PROFILE = "fault-suite-profile"
OUT_DIR = Path(os.environ.get(
    "HOLOCI_FAULT_SUITE_OUT",
    str(HOLOCI_DIR / "fault-suite-results")))
RESULTS = []


def check(name, ok, detail="", kind="proof"):
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail,
                    "kind": kind})
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)


# ------------------------------------------------------------ GitHub guard

GH_REACHED = {"n": 0}


def _gh_guard(*a, **kw):
    GH_REACHED["n"] += 1
    raise AssertionError("real holoci.gh reached in the fault suite")


holoci.gh = _gh_guard


class FakeSurface:
    """The poster's GitHub surface, faked locally: a JSON file of
    posts. standing() mirrors Poster.standing_state's contract;
    post() mirrors holoci.post_status's (returns True)."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.write_text(json.dumps({"posts": []}))

    def _load(self):
        return json.loads(self.path.read_text())

    def standing(self, sha):
        mine = [p for p in self._load()["posts"] if p["sha"] == sha]
        return mine[-1]["state"] if mine else None

    def post(self, sha, state):
        data = self._load()
        data["posts"].append({"sha": sha, "state": state})
        self.path.write_text(json.dumps(data))
        return True

    def posts(self, sha=None):
        ps = self._load()["posts"]
        return [p for p in ps if sha is None or p["sha"] == sha]


def wire_poster(poster, surface):
    poster.standing_state = lambda sha: surface.standing(sha)
    return poster


def fake_post_status(surface):
    def _post(cfg_repo, sha, verdict, description):
        return surface.post(
            sha, "success" if verdict == "GREEN" else "failure")
    return _post


# ------------------------------------------------------------ fixtures

def ensure_node(conn, node_id):
    if store.node_row(conn, node_id) is None:
        store.enroll(conn, node_id=node_id, node_class="house",
                     enrolled_by="fault-suite:build-3",
                     budget_calls_hr=0)


def fixture_trusted(conn, node_id, why):
    """Stage-setting in the throwaway store ONLY: presuppose the
    standing §8.4/§8.8's scenarios name, by direct operator
    UPDATE, recorded as an event. Proves nothing about the trust
    ladder (class 7 / step 4); no production node is touched."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("UPDATE nodes SET status='trusted' "
                        "WHERE node_id=%s", [node_id])
    store.record_event(conn, "fixture_trusted_status",
                       {"node": node_id, "why": why,
                        "scope": "shadow fixture only; not a "
                                 "protocol promotion"},
                       node_id=node_id)


def clean_repos(conn):
    with conn.transaction():
        with conn.cursor() as cur:
            for repo in (REPO, REPO_PLANT):
                cur.execute("DELETE FROM claims WHERE repo=%s", [repo])
                cur.execute("DELETE FROM results WHERE repo=%s", [repo])
                cur.execute("DELETE FROM agreements WHERE repo=%s",
                            [repo])
                cur.execute("DELETE FROM work WHERE repo=%s", [repo])
                cur.execute("DELETE FROM events WHERE "
                            "payload->>'repo'=%s", [repo])
                cur.execute("DELETE FROM roles WHERE name LIKE %s",
                            [f"post:{repo}:%"])


def drop_fixture_nodes(conn, node_ids):
    with conn.transaction():
        with conn.cursor() as cur:
            for n in node_ids:
                cur.execute("DELETE FROM nodes WHERE node_id=%s", [n])


def enqueue(conn, repo, sha, by):
    return store.enqueue(conn, repo=repo, sha=sha, ref_label="main",
                         kind="main", suite_profile_hash=PROFILE,
                         enqueued_by=by)


# ================================================================ PLANTS
# Deliberately broken variants of the one mechanism each class
# guards. Scratch logic in this file only; store.py is untouched.

def _plant_claim_worker(node_id, sha, barrier, q, marker_dir):
    """PLANT (class 2): a claim that is only a read. It checks the
    work state, waits out a widened race window (the window the
    real claim's locking transaction exists to close), then
    executes — its claims insert is attempted but its failure
    does not gate execution. Both racers therefore execute."""
    conn = store.connect()
    barrier.wait(timeout=120)
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM work WHERE repo=%s AND sha=%s",
                    [REPO_PLANT, sha])
        state = cur.fetchone()["state"]
    won = state == "queued"
    if won:
        time.sleep(0.05)  # the widened window, labeled as such
        (Path(marker_dir) / f"{sha}.{node_id}.mark").write_text(node_id)
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """INSERT INTO claims(repo, sha, node_id,
                               claim_epoch, lease_expires_at, tenant_id)
                           VALUES (%s, %s, %s, 1,
                                   now() + interval '600 seconds',
                                   'house')""",
                        [REPO_PLANT, sha, node_id])
        except Exception:
            pass  # the insert is not the gate — the plant's defect
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO results(repo, sha, ref_label,
                           node_id, claim_epoch, verdict, failure_set,
                           counts, report_md, kind)
                       VALUES (%s, %s, 'main', %s, 1, 'GREEN', '[]',
                               '{}', 'plant', 'run')""",
                    [REPO_PLANT, sha, node_id])
                cur.execute(
                    "UPDATE work SET state='done' WHERE repo=%s "
                    "AND sha=%s", [REPO_PLANT, sha])
    q.put((node_id, won))
    conn.close()


def _plant_complete_no_fencing(conn, *, node_id, repo, sha,
                               claim_epoch, verdict, failure_set):
    """PLANT (class 4): store.complete with the epoch check
    removed — a superseded runner's write governs."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO results(repo, sha, ref_label, node_id,
                       claim_epoch, verdict, failure_set, counts,
                       report_md, kind)
                   SELECT %s, %s, ref_label, %s, %s, %s, %s,
                          '{}'::jsonb, 'plant', 'run'
                     FROM work WHERE repo=%s AND sha=%s""",
                [repo, sha, node_id, claim_epoch, verdict,
                 json.dumps(sorted(failure_set)), repo, sha])
            cur.execute("DELETE FROM claims WHERE repo=%s AND sha=%s",
                        [repo, sha])
            cur.execute(
                "UPDATE work SET state='done' WHERE repo=%s AND sha=%s",
                [repo, sha])


def _plant_completion_latest_any_kind(conn, repo, sha):
    """PLANT (class 8): store.completion with the kind filter
    removed — a shadow record can govern the gate."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM results WHERE repo=%s AND sha=%s "
            "ORDER BY id DESC LIMIT 1", [repo, sha])
        return cur.fetchone()


# ================================================================ class 2

def _race_worker(node_id, sha, barrier, q, marker_dir):
    """One node of the §8.2 race: the agent's claim discipline
    (Agent.cycle's store calls) with the suite execution stubbed
    to a run marker + completion — the Build-2 harness precedent.
    The loser gets None from store.claim and never executes."""
    conn = store.connect()
    barrier.wait(timeout=120)
    got = store.claim(conn, node_id=node_id, repo=REPO)
    if got:
        (Path(marker_dir) / f"{sha}.mark").write_text(node_id)
        store.complete(conn, node_id=node_id, repo=REPO, sha=sha,
                       claim_epoch=got["claim_epoch"], verdict="GREEN",
                       failure_set=[], counts={},
                       report_md="fault-suite stub execution",
                       kind="run")
    q.put((node_id, got["sha"] if got else None))
    conn.close()


def class2(conn, marker_dir, rounds=100, plant_rounds=10):
    print("\n== §8.2 simultaneous claim race ==", flush=True)
    for n in ("fs2-a", "fs2-b"):
        ensure_node(conn, n)
    ctx = mp.get_context("fork")

    # ---- RED first: the plant (claim that is only a read)
    plant_two = 0
    for r in range(plant_rounds):
        sha = f"fs2p-{r:03d}-" + "cd" * 16
        enqueue(conn, REPO_PLANT, sha, "fault-suite")
        barrier = ctx.Barrier(2)
        q = ctx.Queue()
        procs = [ctx.Process(target=_plant_claim_worker,
                             args=(n, sha, barrier, q, marker_dir))
                 for n in ("fs2-a", "fs2-b")]
        for p in procs:
            p.start()
        _ = [q.get() for _ in procs]
        for p in procs:
            p.join()
        marks = list(Path(marker_dir).glob(f"{sha}.*.mark"))
        if len(marks) == 2:
            plant_two += 1
    check("8.2 PLANT (claim without the lock): both racers execute "
          "— the exactly-one-execution check goes RED",
          plant_two == plant_rounds,
          f"double executions in {plant_two}/{plant_rounds} rounds")

    # ---- GREEN: the real claim, two nodes on a barrier, 100x
    bad = {"winners": 0, "claims": 0, "results": 0, "markers": 0,
           "state": 0}
    first_bad = {}
    for r in range(rounds):
        sha = f"fs2-{r:03d}-" + "ab" * 16
        enqueue(conn, REPO, sha, "fault-suite")
        barrier = ctx.Barrier(2)
        q = ctx.Queue()
        procs = [ctx.Process(target=_race_worker,
                             args=(n, sha, barrier, q, marker_dir))
                 for n in ("fs2-a", "fs2-b")]
        for p in procs:
            p.start()
        got = [q.get() for _ in procs]
        for p in procs:
            p.join()
        winners = [g for g in got if g[1] == sha]
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM claims "
                        "WHERE repo=%s AND sha=%s", [REPO, sha])
            n_claims = cur.fetchone()["n"]
            cur.execute("SELECT current_epoch, attempts FROM work "
                        "WHERE repo=%s AND sha=%s", [REPO, sha])
            wrow = cur.fetchone()
            # exactly one claim INSERT ever landed: the epoch and
            # the attempt counter each advanced exactly once. The
            # claims row itself is consumed by the single
            # completion (store.complete deletes it), so the
            # durable evidence is the counters, not the row.
            one_insert = (wrow["current_epoch"] == 1
                          and wrow["attempts"] == 1
                          and n_claims == 0)
            cur.execute("SELECT COUNT(*) AS n FROM results "
                        "WHERE repo=%s AND sha=%s AND kind='run'",
                        [REPO, sha])
            n_results = cur.fetchone()["n"]
            cur.execute("SELECT state FROM work WHERE repo=%s "
                        "AND sha=%s", [REPO, sha])
            state = cur.fetchone()["state"]
        n_marks = len(list(Path(marker_dir).glob(f"{sha}.mark")))
        for key, val, want in (("winners", len(winners), 1),
                               ("claims", one_insert, True),
                               ("results", n_results, 1),
                               ("markers", n_marks, 1),
                               ("state", state, "done")):
            if val != want:
                bad[key] += 1
                first_bad.setdefault(key, (r, val))
    check("8.2 exactly one claim insert wins, every round",
          bad["winners"] == 0,
          f"violations={bad['winners']}/{rounds} {first_bad.get('winners','')}")
    check("8.2 exactly one claim insert per head (epoch/attempt "
          "counters advanced once; the claim row is consumed by "
          "the single completion)", bad["claims"] == 0,
          f"violations={bad['claims']}/{rounds}")
    check("8.2 exactly one suite execution per head "
          "(run markers in the results)", bad["results"] == 0
          and bad["markers"] == 0,
          f"result violations={bad['results']}, marker "
          f"violations={bad['markers']} of {rounds}")
    check("8.2 every raced head lands done", bad["state"] == 0,
          f"violations={bad['state']}/{rounds}")


# ================================================================ class 4

def _stub_result(verdict, failure_set):
    return {"verdict": verdict, "failure_set": failure_set,
            "counts": {}, "report_md": "fault-suite stub",
            "suites": [], "new_failures": list(failure_set),
            "still": [], "gone": [], "registry": {},
            "run_dir": "", "tree_files": 0, "skipped_blobs": 0,
            "baseline_hash": "stub"}


def class4(conn, cfg, surface):
    print("\n== §8.4 slow node, stale epoch (step-3 half) ==",
          flush=True)
    for n in ("fs4-slow", "fs4-fast"):
        ensure_node(conn, n)
    fixture_trusted(conn, "fs4-fast",
                    "§8.4 scenario presupposes a posting node")
    cfg_repo = dict(cfg["repos"][0])
    cfg_repo["name"] = REPO

    # ---- RED first: completion without fencing (sequential
    # plant — the stale write landing after the governing one is
    # the whole fault; concurrency is the green run's to prove)
    sha_p = "fs4p-" + "ef" * 18
    enqueue(conn, REPO, sha_p, "fault-suite")
    c1 = store.claim(conn, node_id="fs4-slow", repo=REPO, lease_s=1)
    time.sleep(1.3)  # lease expires; the second node re-claims
    c2 = store.claim(conn, node_id="fs4-fast", repo=REPO)
    out2 = store.complete(conn, node_id="fs4-fast", repo=REPO,
                          sha=sha_p, claim_epoch=c2["claim_epoch"],
                          verdict="GREEN", failure_set=[], counts={},
                          report_md="plant scenario: fast", kind="run")
    _plant_complete_no_fencing(
        conn, node_id="fs4-slow", repo=REPO, sha=sha_p,
        claim_epoch=c1["claim_epoch"], verdict="RED",
        failure_set=["planted::slow-node-failure"])
    gov = store.completion(conn, REPO, sha_p)
    check("8.4 PLANT (complete without the epoch check): the "
          "superseded node's verdict governs — the fencing "
          "check goes RED",
          out2 == "done" and gov is not None
          and gov["node_id"] == "fs4-slow" and gov["verdict"] == "RED",
          f"governing={gov and (gov['node_id'], gov['verdict'])}")

    # ---- GREEN: two agent processes' discipline in threads,
    # the real Runner.execute (heartbeat + complete paths real;
    # compute stubbed — the slow runner's compute outlives its
    # lease, which is the plant's 'slowed 3x' in harness form)
    sha = "fs4-" + "ab" * 19
    enqueue(conn, REPO, sha, "fault-suite")
    slow = node_agent.Runner(cfg, cfg_repo, "fs4-slow",
                             str(MESH_DIR / "runs-fault-suite"))
    fast = node_agent.Runner(cfg, cfg_repo, "fs4-fast",
                             str(MESH_DIR / "runs-fault-suite"))

    def slow_compute(c, s, ref):
        time.sleep(6)
        return _stub_result("RED", ["planted::slow-node-failure"])

    def fast_compute(c, s, ref):
        return _stub_result("GREEN", [])

    slow.compute = slow_compute
    fast.compute = fast_compute
    c1 = store.claim(conn, node_id="fs4-slow", repo=REPO, lease_s=3)
    box = {}
    t = threading.Thread(
        target=lambda: box.setdefault("slow", slow.execute(c1)))
    t.start()
    time.sleep(3.6)  # slow lease (3s) expires mid-run
    c2 = store.claim(conn, node_id="fs4-fast", repo=REPO)
    check("8.4 re-claim increments the epoch",
          c2 is not None and c1 is not None
          and c2["claim_epoch"] == c1["claim_epoch"] + 1,
          f"epochs {c1 and c1['claim_epoch']} -> "
          f"{c2 and c2['claim_epoch']}")
    fast_res = fast.execute(c2)
    check("8.4 second node's completion is accepted",
          fast_res["complete_outcome"] == "done",
          fast_res["complete_outcome"])
    poster = wire_poster(
        node_agent.Poster(cfg, cfg_repo, "fs4-fast"), surface)
    pres = poster.post_for(conn, REPO, sha)
    check("8.4 second node posts its verdict", pres["outcome"] == "posted",
          str(pres))
    t.join(timeout=30)
    slow_res = box.get("slow", {})
    check("8.4 slow node's completion write is refused as "
          "governing — it files as shadow",
          slow_res.get("complete_outcome") == "shadow",
          str(slow_res.get("complete_outcome")))
    stale_hb = False
    try:
        store.heartbeat(conn, node_id="fs4-slow", repo=REPO, sha=sha,
                        claim_epoch=c1["claim_epoch"])
    except store.StaleEpoch:
        stale_hb = True
    check("8.4 slow node's heartbeat under the stale epoch is "
          "refused", stale_hb)
    slow_poster = wire_poster(
        node_agent.Poster(cfg, cfg_repo, "fs4-slow"), surface)
    spres = slow_poster.post_for(conn, REPO, sha)
    check("8.4 slow node's own post never happens (untrusted "
          "poster refused)", spres["outcome"] == "refused-untrusted",
          str(spres))
    bp = store.begin_post(conn, node_id="fs4-slow", repo=REPO, sha=sha)
    check("8.4 slow node cannot take the posting lease on a "
          "posted head", bp is None)
    posts = surface.posts(sha)
    check("8.4 exactly one status stands, and it is the second "
          "node's verdict",
          len(posts) == 1 and posts[0]["state"] == "success",
          f"posts={posts}")
    gov = store.completion(conn, REPO, sha)
    check("8.4 the governing completion is the second node's",
          gov is not None and gov["node_id"] == "fs4-fast"
          and gov["verdict"] == "GREEN",
          f"governing={gov and (gov['node_id'], gov['verdict'])}")
    with conn.cursor() as cur:
        cur.execute("SELECT kind FROM results WHERE repo=%s "
                    "AND sha=%s ORDER BY id", [REPO, sha])
        kinds = [r["kind"] for r in cur.fetchall()]
    check("8.4 result kinds are exactly [run, shadow]",
          kinds == ["run", "shadow"], f"kinds={kinds}")


# ================================================================ class 8

BASE_SET = ["suite::known-baseline-failure"]
PLANTED_ENV = "planted::env-specific-failure"
PLANTED_FLAKE = "planted::flake-failure"


def _form_pair(conn, sha, second_failure):
    """Form a shadow pair: node A claims,
    its lease expires, node B (trusted fixture) re-claims and
    completes accepted; A completes late and files as shadow —
    a shadow-pair (agreements.kind names the shape). Returns
    (accepted_row, shadow_row) as read back from results."""
    enqueue(conn, REPO, sha, "fault-suite")
    c1 = store.claim(conn, node_id="fs8-env", repo=REPO, lease_s=1)
    time.sleep(1.3)
    c2 = store.claim(conn, node_id="fs8-trusted", repo=REPO)
    store.complete(conn, node_id="fs8-trusted", repo=REPO, sha=sha,
                   claim_epoch=c2["claim_epoch"], verdict="GREEN",
                   failure_set=list(BASE_SET), counts={},
                   report_md="fault-suite: trusted side", kind="run")
    store.complete(conn, node_id="fs8-env", repo=REPO, sha=sha,
                   claim_epoch=c1["claim_epoch"], verdict="RED",
                   failure_set=list(BASE_SET) + [second_failure],
                   counts={}, report_md="fault-suite: env side",
                   kind="run")
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM results WHERE repo=%s AND sha=%s "
                    "ORDER BY id", [REPO, sha])
        rows = cur.fetchall()
    acc = [r for r in rows if r["kind"] == "run"]
    shd = [r for r in rows if r["kind"] == "shadow"]
    return (acc[0] if acc else None), (shd[0] if shd else None)


def _fs(row, key="failure_set"):
    v = row[key]
    return json.loads(v) if isinstance(v, str) else v


# Isolation re-run stand-ins: the disputed IDs are fabricated, so
# no real suite can re-run them; these stubs stand in for each
# node's isolated re-run of the disputed IDs on the same head and
# are labeled as such wherever the record cites them. What they
# establish is that §7's classification inputs are well-defined
# over the records — not that a classification act exists.
ISO_RERUNS = {}


def _iso_reproduces(node_id, sha, own_failure_set):
    got = ISO_RERUNS.get((node_id, sha), set())
    return set(got) == set(own_failure_set)


def class8(conn, cfg, surface):
    print("\n== §8.8 divergence plant ==", flush=True)
    for n in ("fs8-env", "fs8-trusted"):
        ensure_node(conn, n)
    fixture_trusted(conn, "fs8-trusted",
                    "§8.8 scenario presupposes a trusted side")
    cfg_repo = dict(cfg["repos"][0])
    cfg_repo["name"] = REPO

    # ---- a shadow pair carrying the planted disagreement
    sha = "fs8-" + "ab" * 19
    acc, shd = _form_pair(conn, sha, PLANTED_ENV)
    check("8.8 the pair forms: an accepted record and a "
          "divergent shadow record for one head",
          acc is not None and shd is not None
          and acc["node_id"] == "fs8-trusted"
          and shd["node_id"] == "fs8-env",
          f"kinds={[r['kind'] for r in (acc, shd) if r]}")
    disagree = (_fs(acc) != _fs(shd)
                and acc["verdict"] != shd["verdict"])
    check("8.8 the pair disagrees on the house comparison rule "
          "(failure sets and verdicts differ) — read over the "
          "records", disagree,
          f"trusted={acc['verdict']}/{_fs(acc)} "
          f"env={shd['verdict']}/{_fs(shd)}")

    # ---- RED: the gate leg against the plant completion()
    plant_gov = _plant_completion_latest_any_kind(conn, REPO, sha)
    check("8.8 PLANT (completion without the kind filter): the "
          "divergent shadow record governs — the gate check "
          "goes RED",
          plant_gov is not None
          and plant_gov["node_id"] == "fs8-env"
          and plant_gov["verdict"] == "RED",
          f"plant governing={plant_gov and (plant_gov['node_id'], plant_gov['verdict'])}")

    # ---- GREEN: the gate follows the trusted side
    gov = store.completion(conn, REPO, sha)
    check("8.8 the governing completion is the trusted side's "
          "accepted record, never the shadow",
          gov is not None and gov["node_id"] == "fs8-trusted"
          and gov["verdict"] == "GREEN",
          f"governing={gov and (gov['node_id'], gov['verdict'])}")
    poster = wire_poster(
        node_agent.Poster(cfg, cfg_repo, "fs8-trusted"), surface)
    pres = poster.post_for(conn, REPO, sha)
    env_poster = wire_poster(
        node_agent.Poster(cfg, cfg_repo, "fs8-env"), surface)
    eres = env_poster.post_for(conn, REPO, sha)
    posts = surface.posts(sha)
    check("8.8 exactly one status stands — the trusted side's "
          "verdict; the advisory side's poster is refused",
          pres["outcome"] in ("posted", "already-standing")
          and eres["outcome"] == "refused-untrusted"
          and len(posts) == 1 and posts[0]["state"] == "success",
          f"trusted={pres['outcome']} env={eres['outcome']} "
          f"posts={posts}")

    # ---- isolation re-runs: §7's classification INPUTS, both
    # branches (stubbed re-runs, labeled; the classification
    # act itself is not exercised here)
    ISO_RERUNS[("fs8-env", sha)] = set(BASE_SET) | {PLANTED_ENV}
    ISO_RERUNS[("fs8-trusted", sha)] = set(BASE_SET)
    both_repro = (_iso_reproduces("fs8-env", sha, _fs(shd))
                  and _iso_reproduces("fs8-trusted", sha, _fs(acc)))
    check("8.8 isolation re-runs, environment-truth branch: "
          "both sides reproduce their own failure sets "
          "(stubbed re-runs — the classification's inputs)",
          both_repro)
    sha_f = "fs8f-" + "cd" * 18
    acc_f, shd_f = _form_pair(conn, sha_f, PLANTED_FLAKE)
    ISO_RERUNS[("fs8-env", sha_f)] = set(BASE_SET)  # flake: gone
    ISO_RERUNS[("fs8-trusted", sha_f)] = set(BASE_SET)
    flake_side = (not _iso_reproduces("fs8-env", sha_f, _fs(shd_f))
                  and _iso_reproduces("fs8-trusted", sha_f,
                                      _fs(acc_f)))
    check("8.8 isolation re-runs, flake branch: the env side "
          "cannot reproduce its own failure set; the trusted "
          "side reproduces its own (stubbed re-runs — inputs)",
          flake_side and acc_f is not None and shd_f is not None)

    # ---- a shadow pair is not a verification: forming and
    # posting it wrote no agreement and opened no case
    check("8.8 the shadow pair alone writes no agreement row and "
          "opens no divergence case",
          _agreements(conn) == [] and _cases(conn) == [],
          f"agreements={len(_agreements(conn))} "
          f"cases={len(_cases(conn))}")
    verification(conn)


def _agreements(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM agreements WHERE repo=%s ORDER BY id",
                    [REPO])
        return cur.fetchall()


def _cases(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM events WHERE kind='divergence_case' "
                    "AND payload->>'repo'=%s", [REPO])
        return cur.fetchall()


def verification(conn):
    """The verification route (step 4). Until it was built, this
    class held two gap witnesses saying it was not."""
    sha, fresh = "fs8v-" + "ef" * 17, "fs8g-" + "01" * 17
    enqueue(conn, REPO, sha, "fault-suite")
    c = store.claim(conn, node_id="fs8-trusted", repo=REPO)
    check("8.8 no verification item before a first result stands",
          store.enqueue_verification(conn, repo=REPO, sha=sha,
                                     enqueued_by="fault-suite") is None)
    store.complete(conn, node_id="fs8-trusted", repo=REPO, sha=sha,
                   claim_epoch=c["claim_epoch"], verdict="GREEN",
                   failure_set=list(BASE_SET), counts={},
                   report_md="fault-suite: first result", kind="run")
    added = [store.enqueue_verification(conn, repo=REPO, sha=sha,
                                        enqueued_by="fault-suite")
             for _ in range(2)]
    check("8.8 a verification item is admitted beside the gate row, "
          "once", added == [True, False], f"added={added}")
    own = store.claim(conn, node_id="fs8-trusted", repo=REPO)
    check("8.8 the node that made the first result cannot verify it",
          own is None, f"claim={own}")
    enqueue(conn, REPO, fresh, "fault-suite")
    order = [store.claim(conn, node_id="fs8-env", repo=REPO)
             for _ in range(2)]
    check("8.8 fresh gate work is claimed before an older "
          "verification item",
          [(o or {}).get("kind") for o in order]
          == ["main", "verification"], f"order={order}")
    v = order[1]
    if v:
        store.complete(conn, node_id="fs8-env", repo=REPO, sha=sha,
                       claim_epoch=v["claim_epoch"], verdict="RED",
                       failure_set=list(BASE_SET) + [PLANTED_ENV],
                       counts={}, report_md="fault-suite: verifier",
                       kind="verification", work_kind="verification")
    for _ in range(2):
        store.record_agreement(conn, repo=REPO, sha=sha,
                               recorded_by="fault-suite")
    rows, cases = _agreements(conn), _cases(conn)
    check("8.8 a disagreeing verification is recorded once as a "
          "disagreement",
          [(r["sha"], r["agree"]) for r in rows] == [(sha, False)],
          f"rows={[(r['sha'], r['agree']) for r in rows]}")
    case = _fs(cases[0], "payload") if len(cases) == 1 else {}
    check("8.8 and opens one divergence case naming exactly the "
          "disputed test",
          case.get("disputed") == [PLANTED_ENV],
          f"cases={len(cases)} disputed={case.get('disputed')}")
    gov = store.completion(conn, REPO, sha)
    check("8.8 the gate verdict stays the first result's, not the "
          "verifier's",
          gov is not None and gov["node_id"] == "fs8-trusted"
          and gov["verdict"] == "GREEN",
          f"governing={gov and (gov['node_id'], gov['verdict'])}")


# ================================================================ main

FIXTURE_NODES = ["fs2-a", "fs2-b", "fs4-slow", "fs4-fast",
                 "fs8-env", "fs8-trusted"]


def main():
    conn = store.connect()
    with conn.cursor() as cur:
        cur.execute("SELECT current_database() AS db")
        db = cur.fetchone()["db"]
    assert "shadow" in db, f"shadow store only, got {db}"
    assert not store.pause_standing(conn), "pause standing at start"
    cfg = json.loads((HOLOCI_DIR / "config.json").read_text())
    tmp = Path(tempfile.mkdtemp(prefix="fault-suite-"))
    marker_dir = tmp / "markers"
    marker_dir.mkdir()
    surface = FakeSurface(tmp / "surface.json")
    holoci.post_status = fake_post_status(surface)
    clean_repos(conn)
    try:
        class2(conn, str(marker_dir))
        class4(conn, cfg, surface)
        class8(conn, cfg, surface)
    finally:
        clean_repos(conn)
        drop_fixture_nodes(conn, FIXTURE_NODES)
        conn.close()
    check("suite made zero GitHub calls (guard never reached)",
          GH_REACHED["n"] == 0, f"reached={GH_REACHED['n']}")
    failed = [r for r in RESULTS if not r["ok"]]
    print(f"\nfault suite: {len(RESULTS) - len(failed)}/"
          f"{len(RESULTS)} checks PASS")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "results.json").write_text(json.dumps(
        {"checks": RESULTS,
         "failed": [r["name"] for r in failed]}, indent=1))
    print(f"results: {OUT_DIR / 'results.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
