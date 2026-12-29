#!/usr/bin/env python3
"""Fault-first exercises for the mesh store protocol (MESH-DESIGN §8
classes 2, 4, 10 at the store level; §10.1 lives in init_store.py).
Runs against a throwaway repo name — never touches the gated
repository's rows.
Every check prints PASS/FAIL; the script exits nonzero on any FAIL.
"""
import json
import multiprocessing as mp
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

REPO = "mesh-build-test"
PROFILE = "test-profile-hash"
FAILURES = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")
    if not ok:
        FAILURES.append(name)


def _claimer(node_id: str, barrier, q) -> None:
    conn = store.connect()
    barrier.wait()
    got = store.claim(conn, node_id=node_id, repo=REPO)
    q.put(got["sha"] if got else None)
    conn.close()


def race_test(rounds: int = 15, racers: int = 8) -> None:
    conn = store.connect()
    wins_total = 0
    for r in range(rounds):
        sha = f"race-{r:02d}-" + "ab" * 16
        store.enqueue(conn, repo=REPO, sha=sha, ref_label="main", kind="main",
                      suite_profile_hash=PROFILE, enqueued_by="exercise")
        barrier = mp.Barrier(racers)
        q = mp.Queue()
        procs = [mp.Process(target=_claimer, args=(f"racer-{i}", barrier, q))
                 for i in range(racers)]
        for p in procs:
            p.start()
        results = [q.get() for _ in range(racers)]
        for p in procs:
            p.join()
        wins = [x for x in results if x == sha]
        wins_total += len(wins)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM claims WHERE repo=%s AND sha=%s",
                        [REPO, sha])
            n_claims = cur.fetchone()["n"]
        if len(wins) != 1 or n_claims != 1:
            check(f"race round {r}", False, f"wins={len(wins)} claims={n_claims}")
            conn.close()
            return
    check("§8.2 claim race: exactly one winner, one claim row, every round",
          wins_total == rounds, f"{rounds} rounds x {mp.cpu_count() and 8} racers")
    conn.close()


def stale_epoch_test() -> None:
    conn = store.connect()
    sha = "stale-" + "cd" * 18
    store.enqueue(conn, repo=REPO, sha=sha, ref_label="main", kind="main",
                  suite_profile_hash=PROFILE, enqueued_by="exercise")
    c1 = store.claim(conn, node_id="slow-node", repo=REPO, lease_s=1)
    time.sleep(2.0)  # lease expires; node 2 re-claims
    c2 = store.claim(conn, node_id="fast-node", repo=REPO, lease_s=600)
    ok = c1 and c2 and c2["claim_epoch"] == c1["claim_epoch"] + 1
    r2 = store.complete(conn, node_id="fast-node", repo=REPO, sha=sha,
                        claim_epoch=c2["claim_epoch"], verdict="green",
                        failure_set=[], counts={}, report_md=None)
    r1 = store.complete(conn, node_id="slow-node", repo=REPO, sha=sha,
                        claim_epoch=c1["claim_epoch"], verdict="green",
                        failure_set=[], counts={}, report_md=None)
    with conn.cursor() as cur:
        cur.execute("SELECT kind FROM results WHERE repo=%s AND sha=%s ORDER BY id",
                    [REPO, sha])
        kinds = [row["kind"] for row in cur.fetchall()]
        cur.execute("SELECT state FROM work WHERE repo=%s AND sha=%s", [REPO, sha])
        state = cur.fetchone()["state"]
    check("§8.4 stale epoch: re-claim increments epoch", bool(ok),
          f"epochs {c1['claim_epoch']} -> {c2['claim_epoch']}")
    check("§8.4 stale epoch: current completion accepted", r2 == "done")
    check("§8.4 stale epoch: superseded completion files as shadow", r1 == "shadow")
    check("§8.4 stale epoch: kinds + state", kinds == ["run", "shadow"] and state == "done",
          f"kinds={kinds} state={state}")
    conn.close()


def posting_test() -> None:
    conn = store.connect()
    sha = "post-" + "ef" * 18
    store.enqueue(conn, repo=REPO, sha=sha, ref_label="main", kind="main",
                  suite_profile_hash=PROFILE, enqueued_by="exercise")
    c = store.claim(conn, node_id="runner-1", repo=REPO)
    store.complete(conn, node_id="runner-1", repo=REPO, sha=sha,
                   claim_epoch=c["claim_epoch"], verdict="green",
                   failure_set=[], counts={}, report_md="r")
    p1 = store.begin_post(conn, node_id="poster-1", repo=REPO, sha=sha)
    p2 = store.begin_post(conn, node_id="poster-2", repo=REPO, sha=sha)
    wrong = False
    try:
        store.mark_posted(conn, node_id="poster-1", repo=REPO, sha=sha,
                          post_epoch=(p1 or 0) + 99)
    except store.StaleEpoch:
        wrong = True
    store.mark_posted(conn, node_id="poster-1", repo=REPO, sha=sha, post_epoch=p1)
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM work WHERE repo=%s AND sha=%s", [REPO, sha])
        state = cur.fetchone()["state"]
        cur.execute("SELECT posted_by FROM results WHERE repo=%s AND sha=%s",
                    [REPO, sha])
        posted_by = cur.fetchone()["posted_by"]
    check("§8.5 post lease: first poster wins, second stands off",
          p1 is not None and p2 is None, f"p1={p1} p2={p2}")
    check("§8.5 post lease: wrong epoch refused", wrong)
    check("§8.5 post lease: mark lands", state == "posted" and posted_by == "poster-1",
          f"state={state} posted_by={posted_by}")
    conn.close()


def attempts_test() -> None:
    conn = store.connect()
    sha = "attempts-" + "12" * 15
    store.enqueue(conn, repo=REPO, sha=sha, ref_label="main", kind="main",
                  suite_profile_hash=PROFILE, enqueued_by="exercise")
    for i in range(store.MAX_ATTEMPTS):
        got = store.claim(conn, node_id=f"dying-{i}", repo=REPO, lease_s=1)
        assert got, f"claim {i} should succeed"
        time.sleep(1.6)
    got = store.claim(conn, node_id="next", repo=REPO, lease_s=1)
    with conn.cursor() as cur:
        cur.execute("SELECT state, attempts FROM work WHERE repo=%s AND sha=%s",
                    [REPO, sha])
        w = cur.fetchone()
    check("§3 attempts cap: poison head goes failed, never loops",
          got is None and w["state"] == "failed" and w["attempts"] == store.MAX_ATTEMPTS,
          f"state={w['state']} attempts={w['attempts']}")
    conn.close()


def pause_test() -> None:
    conn = store.connect()
    store.set_pause(conn, reason="exercise", set_by="exercise")
    standing = store.pause_standing(conn)
    refused = False
    try:
        store.claim(conn, node_id="any", repo=REPO)
    except store.Paused:
        refused = True
    # any-form: corrupt the payload to a non-object; must still read standing
    with conn.cursor() as cur:
        cur.execute("UPDATE roles SET payload='\"garbage\"'::jsonb WHERE name='pause'")
    conn.commit()
    malformed = store.pause_standing(conn)
    store.lift_pause(conn, set_by="exercise")
    clear = not store.pause_standing(conn)
    check("§8.10 pause: set stands and claims refuse", standing and refused)
    check("§8.10 pause: malformed payload still reads standing", malformed)
    check("§8.10 pause: recorded lift clears", clear)
    conn.close()


def unreachable_test() -> None:
    refused = False
    try:
        bad = store.connect("postgres://postgres:x@127.0.0.1:1/railway")
        store.claim(bad, node_id="any", repo=REPO)
    except Exception:
        refused = True
    check("§8.3 stand-down precondition: no store, no claim (client level)", refused,
          "node-agent behaviour remains step-2 proof")


def cleanup() -> None:
    conn = store.connect()
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("DELETE FROM claims WHERE repo=%s", [REPO])
            cur.execute("DELETE FROM results WHERE repo=%s", [REPO])
            cur.execute("DELETE FROM work WHERE repo=%s", [REPO])
            cur.execute("DELETE FROM roles WHERE name LIKE %s", [f"post:{REPO}:%"])
    conn.close()


def main() -> None:
    race_test()
    stale_epoch_test()
    posting_test()
    attempts_test()
    pause_test()
    unreachable_test()
    cleanup()
    print("RESULT:", "ALL PASS" if not FAILURES else f"FAILURES: {FAILURES}")
    sys.exit(1 if FAILURES else 0)


if __name__ == "__main__":
    main()
