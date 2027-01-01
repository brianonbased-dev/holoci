#!/usr/bin/env python3
"""Step-2 fault harness (BUILD-2): the N=1 halves of the §8
classes the single-node refactor genuinely exercises, proven
against the SHADOW store with the agent in-process.

  §8.3  store unreachable -> agent makes ZERO GitHub calls;
        store pause / local marker standing -> zero calls;
        on recovery the queued backlog drains in enqueue order
        (suite executor stubbed — queue behaviour only; the real
        executor is the replay verdict leg's proof)
  §8.6  a broker rate-limit stop inside a role lands the store
        pause (the production marker is never touched: the broker
        itself already stopped on its side; the harness injects
        the exception, it does not trip the real broker)
  §8.9  discoverer role lease: second holder stands off while the
        lease lives, takes over after expiry at epoch+1, and the
        enqueue under the new epoch lands exactly once
  §8.5a a poster that dies holding the post lease strands nothing:
        after expiry a second poster takes the lease (the step-2
        begin_post cure) and mark_posted lands
  §8.10 a corrupted pause payload stops the agent (doors_healthy
        false), never passes it

Run against a throwaway store (HOLOCI_MESH_DSN) with a Python
that has psycopg. Prints PASS/FAIL
per check; exit 1 if any FAIL.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

MESH_DIR = Path(__file__).resolve().parent
HOLOCI_DIR = MESH_DIR.parent
sys.path.insert(0, str(MESH_DIR))
sys.path.insert(0, str(HOLOCI_DIR))

import store  # noqa: E402
import holoci  # noqa: E402
import gh_broker as gb  # noqa: E402
import node_agent  # noqa: E402

REPO = "mesh-harness-suite"
NODE = "harness-node-1"
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


GH_CALLS = {"n": 0}
_orig_gh = holoci.gh


def _counting_gh(method, path, payload=None, **kw):
    GH_CALLS["n"] += 1
    return _orig_gh(method, path, payload, **kw)


holoci.gh = _counting_gh


def clean(conn):
    """Remove the harness's own rows, so every run starts from the
    same store: its work, and the discoverer lease its epochs count."""
    with conn.transaction():
        with conn.cursor() as cur:
            for table in ("claims", "results", "work"):
                cur.execute(f"DELETE FROM {table} WHERE repo=%s", [REPO])
            cur.execute("DELETE FROM roles WHERE name='discoverer' "
                        "OR name LIKE %s", [f"post:{REPO}:%"])


def main():
    conn = store.connect()
    with conn.cursor() as cur:
        cur.execute("SELECT current_database() AS db")
        assert "shadow" in cur.fetchone()["db"], "shadow store only"
    cfg = json.loads((HOLOCI_DIR / "config.json").read_text())
    cfg["runs_dir"] = str(MESH_DIR / "runs-shadow")
    # The agent claims work for the repo its config names, so the
    # config must name the repo this harness enqueues under.
    cfg_repo = cfg["repos"][0]
    cfg_repo["name"] = REPO
    cfg["repos"] = [cfg_repo]
    clean(conn)
    agent = node_agent.Agent(cfg, NODE, cfg["runs_dir"])

    # ------------------------------------------------ §8.3 store down
    def dead_factory():
        raise ConnectionError("injected: store down")

    before = GH_CALLS["n"]
    healthy, why = agent.standby_cycle(conn_factory=dead_factory)
    check("8.3 store-unreachable -> not healthy", not healthy, why)
    check("8.3 store-unreachable -> zero GitHub calls",
          GH_CALLS["n"] == before, f"delta={GH_CALLS['n'] - before}")

    # ------------------------------------------------ §8.3 store pause
    store.set_pause(conn, reason="harness §8.3", set_by="harness")
    before = GH_CALLS["n"]
    healthy, why = agent.standby_cycle()
    check("8.3 store-pause -> not healthy", not healthy, why)
    check("8.3 store-pause -> zero GitHub calls",
          GH_CALLS["n"] == before, f"delta={GH_CALLS['n'] - before}")
    store.lift_pause(conn, set_by="harness")

    # --------------------------------------- §8.3 local marker standing
    import tempfile
    marker = Path(tempfile.mkdtemp()) / "PAUSED.json"
    marker.write_text(json.dumps(
        {"paused_at": "2026-12-29T00:00:00Z", "reason": "harness"}))
    before = GH_CALLS["n"]
    healthy, why = node_agent.doors_healthy(conn, marker_path=marker)
    check("8.3 local-marker (injected path) -> not healthy",
          not healthy, why)
    check("8.3 local-marker -> zero GitHub calls",
          GH_CALLS["n"] == before, f"delta={GH_CALLS['n'] - before}")

    # --------------------------------------- §8.10 corrupted pause payload
    with conn.cursor() as cur:
        cur.execute("SELECT payload FROM roles WHERE name='pause'")
        saved = cur.fetchone()
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO roles(name, payload) VALUES ('pause', %s) "
                "ON CONFLICT (name) DO UPDATE SET payload = "
                "EXCLUDED.payload",
                [json.dumps({"paused": "banana"})])
    healthy, why = node_agent.doors_healthy(conn)
    check("8.10 corrupt pause payload -> agent stops (not healthy)",
          not healthy, why)
    with conn.transaction():
        with conn.cursor() as cur:
            if saved:
                cur.execute("UPDATE roles SET payload=%s WHERE name='pause'",
                            [json.dumps(saved["payload"])])
            else:
                cur.execute("DELETE FROM roles WHERE name='pause'")
    healthy, why = node_agent.doors_healthy(conn)
    check("8.10 pause payload restored -> healthy", healthy, why)

    # --------------------------------------- §8.3 drain in order (stubbed)
    sha_a, sha_b = "a" * 40, "b" * 40
    for sha in (sha_a, sha_b):  # clean slate for the stub drain
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("DELETE FROM work WHERE repo=%s AND sha=%s",
                            [REPO, sha])
                cur.execute("DELETE FROM results WHERE repo=%s AND sha=%s",
                            [REPO, sha])
    ph = node_agent.profile_hash(cfg_repo)
    store.enqueue(conn, repo=REPO, sha=sha_a, ref_label="main",
                  kind="main", suite_profile_hash=ph,
                  enqueued_by="harness")
    store.enqueue(conn, repo=REPO, sha=sha_b, ref_label="main",
                  kind="main", suite_profile_hash=ph,
                  enqueued_by="harness")
    order = []

    def fake_execute(claim):
        order.append(claim["sha"])
        c2 = store.connect()
        try:
            store.complete(c2, node_id=NODE, repo=REPO, sha=claim["sha"],
                           claim_epoch=claim["claim_epoch"],
                           verdict="GREEN", failure_set=[], counts={},
                           report_md="harness stub", kind="run")
        finally:
            c2.close()
        return {"verdict": "GREEN", "complete_outcome": "accepted"}

    agent.runner.execute = fake_execute
    agent.poster.post_for = lambda c, repo, sha: {"outcome": "stubbed",
                                                  "sha": sha}
    out = agent.cycle(conn, discover=False)
    check("8.3 recovery drains backlog in enqueue order",
          order == [sha_a, sha_b], f"order={[s[:6] for s in order]}")
    check("8.3 drain completed both heads",
          all(r.get("outcome") == "accepted" for r in out["ran"]),
          str(out["ran"]))

    # ------------------------------------------------ §8.6 rate-limit
    def boom(c):
        raise gb.RateLimitStop("injected harness stop")

    agent.discoverer.poll = boom
    out = agent.cycle(conn, discover=True)
    check("8.6 role rate-limit stop ends the cycle",
          "rate_limit_stop" in out, str(out.get("rate_limit_stop")))
    check("8.6 store pause stands after the stop",
          store.pause_standing(conn))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT payload FROM events WHERE kind='pause_set' "
            "ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
    payload = row["payload"] if row else {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    check("8.6 pause recorded with the node's name",
          payload.get("set_by") == NODE, str(payload.get("set_by")))
    store.lift_pause(conn, set_by="harness")

    # ------------------------------------------------ §8.9 role lease
    e1 = store.acquire_role(conn, role="discoverer", node_id="node-a",
                            lease_s=2)
    off = store.acquire_role(conn, role="discoverer", node_id="node-b",
                             lease_s=2)
    check("8.9 first holder takes the lease", e1 == 1, f"epoch={e1}")
    check("8.9 second holder stands off while lease lives", off is None)
    time.sleep(2.2)
    e2 = store.acquire_role(conn, role="discoverer", node_id="node-b",
                            lease_s=60)
    check("8.9 failover after expiry at epoch+1", e2 == 2, f"epoch={e2}")
    sha_c = "c" * 40
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("DELETE FROM work WHERE repo=%s AND sha=%s",
                        [REPO, sha_c])
    first = store.enqueue(conn, repo=REPO, sha=sha_c, ref_label="main",
                          kind="main", suite_profile_hash=ph,
                          enqueued_by="node-b")
    second = store.enqueue(conn, repo=REPO, sha=sha_c, ref_label="main",
                           kind="main", suite_profile_hash=ph,
                           enqueued_by="node-b")
    check("8.9 work under the new epoch enqueued exactly once",
          first is True and second is False)
    claim_c = store.claim(conn, node_id=NODE, repo=REPO)
    if claim_c and claim_c["sha"] == sha_c:
        store.complete(conn, node_id=NODE, repo=REPO, sha=sha_c,
                       claim_epoch=claim_c["claim_epoch"], verdict="GREEN",
                       failure_set=[], counts={}, report_md="harness §8.9",
                       kind="run")

    # --------------------------------------- §8.5a dead-poster recovery
    sha_d = "d" * 40
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("DELETE FROM work WHERE repo=%s AND sha=%s",
                        [REPO, sha_d])
            cur.execute("DELETE FROM results WHERE repo=%s AND sha=%s",
                        [REPO, sha_d])
            cur.execute("DELETE FROM roles WHERE name=%s",
                        [f"post:{REPO}:{sha_d}"])
    store.enqueue(conn, repo=REPO, sha=sha_d, ref_label="main",
                  kind="main", suite_profile_hash=ph,
                  enqueued_by="harness")
    claim = store.claim(conn, node_id=NODE, repo=REPO)
    store.complete(conn, node_id=NODE, repo=REPO, sha=sha_d,
                   claim_epoch=claim["claim_epoch"], verdict="GREEN",
                   failure_set=[], counts={}, report_md="harness",
                   kind="run")
    p1 = store.begin_post(conn, node_id="poster-1", repo=REPO,
                          sha=sha_d, post_lease_s=1)
    blocked = store.begin_post(conn, node_id="poster-2", repo=REPO,
                               sha=sha_d, post_lease_s=60)
    check("8.5a first poster takes the post lease", p1 == 1,
          f"epoch={p1}")
    check("8.5a second poster stands off while lease lives",
          blocked is None)
    time.sleep(1.3)  # poster-1 "dies": no mark_posted, lease expires
    p2 = store.begin_post(conn, node_id="poster-2", repo=REPO,
                          sha=sha_d, post_lease_s=60)
    check("8.5a after expiry a second poster takes the lease "
          "(step-2 begin_post cure)", p2 == 2, f"epoch={p2}")
    if p2:
        store.mark_posted(conn, node_id="poster-2", repo=REPO,
                          sha=sha_d, post_epoch=p2)
    w = store.work_row(conn, REPO, sha_d)
    check("8.5a head lands posted, never stranded",
          w is not None and w["state"] == "posted",
          f"state={w and w['state']}")

    # leave the shadow queue clean for the replay legs: remove the
    # harness's synthetic heads outright (they never existed on
    # GitHub; the replay works only on real recorded heads)
    clean(conn)
    conn.close()
    failed = [r for r in RESULTS if not r[1]]
    print(f"\nharness: {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
