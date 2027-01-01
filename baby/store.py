#!/usr/bin/env python3
"""HoloCI mesh — queue store client (MESH-DESIGN.md §2–§4).

The store is the mesh's only shared state and its only exactly-once
mechanism. Every mutating transition is a single Postgres transaction
and carries the writer's claim_epoch; the store accepts only the
current epoch for a work row (fencing, design §3).

DSN comes from the environment variable HOLOCI_MESH_DSN — never from
a file, never hard-coded. How a node receives its DSN is a custody
question (see BUILD-1 §D); this client is deliberately agnostic.

Constants are the design's defaults (§3, §4, §7).
"""
from __future__ import annotations

import json
import os

import psycopg
from psycopg.rows import dict_row

LEASE_S = 600
HEARTBEAT_S = 120
DISCOVERER_LEASE_S = 900
POST_LEASE_S = 120
MAX_ATTEMPTS = 3
# step 4 (§7): the demotion clock's window — a second flake
# divergence inside it demotes the flake side.
DIVERGE_WINDOW_DAYS = 30
SUM_BUDGET = 3000
# BUILD-5 (live shadow): the reserved results.node_id under
# which the feeder files the DAEMON's own verdict for a head
# (import_daemon_result below). Not a nodes row — the daemon is
# not a mesh node; the id exists so the §7 pair machinery can
# judge a node's verification against the daemon's verdict
# with the daemon as the pair's first side.
DAEMON_NODE = "daemon"


class StaleEpoch(Exception):
    """The writer's claim_epoch is no longer current for the work row."""


class Paused(Exception):
    """The mesh pause stands (store row, any form). Zero GitHub calls."""


def connect(dsn: str | None = None) -> psycopg.Connection:
    # autocommit=True so every `with conn.transaction()` block below is
    # a real BEGIN/COMMIT and single statements commit on their own.
    # (First build exercise caught the alternative: a pre-block SELECT
    # silently demoted the blocks to savepoints and writes evaporated
    # on connection close — see BUILD-1 §E.)
    dsn = dsn or os.environ["HOLOCI_MESH_DSN"]
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=25,
                           autocommit=True)


# ---------------------------------------------------------------- pause

def pause_standing(conn) -> bool:
    """Any-form rule (design §4/§8.10): a pause row that does not
    positively parse as {"paused": false} reads as STANDING."""
    with conn.cursor() as cur:
        cur.execute("SELECT payload FROM roles WHERE name='pause'")
        row = cur.fetchone()
    if row is None:
        return False  # never set since init: no pause stands
    try:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        return payload.get("paused") is not False
    except Exception:
        return True


def require_unpaused(conn) -> None:
    if pause_standing(conn):
        raise Paused("mesh pause stands")


def set_pause(conn, *, reason: str, set_by: str) -> None:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO roles(name, payload, updated_at)
                   VALUES ('pause', %s, now())
                   ON CONFLICT (name) DO UPDATE
                     SET payload = EXCLUDED.payload, updated_at = now()""",
                [json.dumps({"paused": True, "reason": reason,
                             "set_by": set_by, "release": None})],
            )
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES ('pause_set', %s)",
                [json.dumps({"reason": reason, "set_by": set_by})],
            )


def lift_pause(conn, *, set_by: str) -> None:
    """Lifting is an explicit operator act, recorded (design §4)."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE roles SET payload = %s, updated_at = now()
                   WHERE name='pause'""",
                [json.dumps({"paused": False, "reason": None,
                             "set_by": set_by, "release": "lifted"})],
            )
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES ('pause_lifted', %s)",
                [json.dumps({"set_by": set_by})],
            )


# ---------------------------------------------------------------- events

def record_event(conn, kind: str, payload: dict, node_id: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO events(kind, node_id, payload) VALUES (%s, %s, %s)",
            [kind, node_id, json.dumps(payload)],
        )
    conn.commit()


# ---------------------------------------------------------------- work

def enqueue(conn, *, repo: str, sha: str, ref_label: str, kind: str,
            suite_profile_hash: str, enqueued_by: str) -> bool:
    """Insert a work row unless the store already holds one for the
    head (the store's results/work replace state.json's seen set).
    Step 4: the conflict key is (repo, sha, kind) — a gate row and
    a verification row for one head are distinct queue rows."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO work(repo, sha, ref_label, kind, suite_profile_hash, enqueued_by)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (repo, sha, kind) DO NOTHING RETURNING repo""",
                [repo, sha, ref_label, kind, suite_profile_hash, enqueued_by],
            )
            return cur.fetchone() is not None


def claim(conn, *, node_id: str, repo: str, lease_s: int = LEASE_S):
    """Take the oldest claimable work row for `repo`. Exactly one
    claim insert wins; losers get None and stand off (design §3).

    Claimable = state 'queued', or state 'claimed' whose lease has
    expired (a dead node releases its head by expiry alone). A head
    whose attempts are exhausted goes 'failed' and surfaces in
    events; it never loops (design §3, MAX_ATTEMPTS).

    Step 4 (design §7): verification items rank BELOW fresh gate
    work, and a verification item is claimable only by a node that
    did not produce the head's first result — both rules live in
    the claim query itself, not in caller discipline.
    """
    with conn.transaction():
        require_unpaused(conn)
        with conn.cursor() as cur:
            cur.execute(
                """SELECT w.repo, w.sha, w.kind, w.attempts, w.state, w.tenant_id
                     FROM work w
                     LEFT JOIN claims c ON c.repo = w.repo AND c.sha = w.sha
                                       AND c.kind = w.kind
                    WHERE w.repo = %s
                      AND (w.state = 'queued'
                           OR (w.state = 'claimed' AND c.lease_expires_at < now()))
                      AND (w.kind <> 'verification'
                           OR (SELECT r.node_id FROM results r
                                WHERE r.repo = w.repo AND r.sha = w.sha
                                  AND r.kind IN ('run','docs-skip')
                                ORDER BY r.id LIMIT 1) IS DISTINCT FROM %s)
                    ORDER BY (w.kind = 'verification') ASC, w.enqueued_at
                    FOR UPDATE OF w SKIP LOCKED
                    LIMIT 1""",
                [repo, node_id],
            )
            row = cur.fetchone()
            if row is None:
                return None
            if row["attempts"] >= MAX_ATTEMPTS:
                cur.execute(
                    "UPDATE work SET state='failed' "
                    "WHERE repo=%s AND sha=%s AND kind=%s",
                    [repo, row["sha"], row["kind"]],
                )
                cur.execute("DELETE FROM claims WHERE repo=%s AND sha=%s AND kind=%s",
                            [repo, row["sha"], row["kind"]])
                cur.execute(
                    "INSERT INTO events(kind, payload) VALUES ('work_failed', %s)",
                    [json.dumps({"repo": repo, "sha": row["sha"],
                                 "kind": row["kind"],
                                 "attempts": row["attempts"]})],
                )
                return None
            cur.execute(
                "UPDATE work SET current_epoch = current_epoch + 1, "
                "state='claimed', attempts = attempts + 1 "
                "WHERE repo=%s AND sha=%s AND kind=%s RETURNING current_epoch",
                [repo, row["sha"], row["kind"]],
            )
            epoch = cur.fetchone()["current_epoch"]
            cur.execute(
                """INSERT INTO claims(repo, sha, kind, node_id, claim_epoch, lease_expires_at, tenant_id)
                   VALUES (%s, %s, %s, %s, %s, now() + make_interval(secs => %s), %s)
                   ON CONFLICT (repo, sha, kind) DO UPDATE
                     SET node_id = EXCLUDED.node_id,
                         claim_epoch = EXCLUDED.claim_epoch,
                         claimed_at = now(),
                         lease_expires_at = EXCLUDED.lease_expires_at,
                         last_heartbeat = now(),
                         tenant_id = EXCLUDED.tenant_id""",
                [repo, row["sha"], row["kind"], node_id, epoch, lease_s,
                 row["tenant_id"]],
            )
            return {"repo": repo, "sha": row["sha"],
                    "kind": row["kind"], "claim_epoch": epoch}


def heartbeat(conn, *, node_id: str, repo: str, sha: str, claim_epoch: int,
              kind: str | None = None, lease_s: int = LEASE_S) -> None:
    """Extend a claim's lease. `kind` names the queue row (step
    4); when it is not given, the claim row itself is the
    authority — the (node, epoch) pair must identify exactly
    one claim, as it does for every pre-step-4 caller."""
    with conn.transaction():
        with conn.cursor() as cur:
            if kind is None:
                cur.execute(
                    "SELECT kind FROM claims WHERE repo=%s AND sha=%s "
                    "AND node_id=%s AND claim_epoch=%s",
                    [repo, sha, node_id, claim_epoch])
                kinds = [r["kind"] for r in cur.fetchall()]
                if len(kinds) != 1:
                    raise StaleEpoch(
                        f"{repo}@{sha} epoch {claim_epoch}: "
                        f"{len(kinds)} claim rows match; kind required")
                kind = kinds[0]
            cur.execute(
                """UPDATE claims
                      SET lease_expires_at = now() + make_interval(secs => %s),
                          last_heartbeat = now()
                    WHERE repo=%s AND sha=%s AND kind=%s
                      AND node_id=%s AND claim_epoch=%s""",
                [lease_s, repo, sha, kind, node_id, claim_epoch],
            )
            if cur.rowcount != 1:
                raise StaleEpoch(f"{repo}@{sha} epoch {claim_epoch}")


def complete(conn, *, node_id: str, repo: str, sha: str, claim_epoch: int,
             verdict: str, failure_set: list, counts: dict,
             report_md: str | None, kind: str = "run",
             work_kind: str | None = None) -> str:
    """Write the completion. Accepted only under the current epoch;
    a superseded runner's result files as kind 'shadow' and can
    never become the gate verdict (design §3). Returns 'done' or
    'shadow'.

    Step 4: `work_kind` names the queue row the claim came from
    (a verification claim completes as a 'verification' result on
    the verification row; the gate row is untouched). When it is
    not given, the head must hold exactly one work row — the
    pre-step-4 shape every existing caller runs in."""
    with conn.transaction():
        with conn.cursor() as cur:
            if work_kind is None:
                cur.execute(
                    "SELECT kind FROM work WHERE repo=%s AND sha=%s",
                    [repo, sha])
                kinds = [r["kind"] for r in cur.fetchall()]
                if not kinds:
                    raise KeyError(f"no work row {repo}@{sha}")
                if len(kinds) > 1:
                    raise ValueError(
                        f"{repo}@{sha} holds {len(kinds)} work rows; "
                        "work_kind is required")
                work_kind = kinds[0]
            cur.execute(
                "SELECT current_epoch FROM work "
                "WHERE repo=%s AND sha=%s AND kind=%s FOR UPDATE",
                [repo, sha, work_kind],
            )
            w = cur.fetchone()
            if w is None:
                raise KeyError(f"no work row {repo}@{sha} kind={work_kind}")
            accepted = (w["current_epoch"] == claim_epoch)
            result_kind = kind
            if accepted and work_kind == "verification":
                result_kind = "verification"
            cur.execute(
                """INSERT INTO results(repo, sha, ref_label, node_id, claim_epoch,
                                       verdict, failure_set, counts, report_md, kind)
                   SELECT %s, %s, ref_label, %s, %s, %s, %s, %s, %s, %s
                     FROM work WHERE repo=%s AND sha=%s AND kind=%s""",
                [repo, sha, node_id, claim_epoch, verdict,
                 json.dumps(sorted(failure_set)), json.dumps(counts),
                 report_md, result_kind if accepted else "shadow",
                 repo, sha, work_kind],
            )
            if accepted:
                cur.execute(
                    "DELETE FROM claims WHERE repo=%s AND sha=%s AND kind=%s",
                    [repo, sha, work_kind])
                cur.execute(
                    "UPDATE work SET state='done' "
                    "WHERE repo=%s AND sha=%s AND kind=%s",
                    [repo, sha, work_kind],
                )
                return "done"
            return "shadow"


# ---------------------------------------------------------------- posting

def begin_post(conn, *, node_id: str, repo: str, sha: str,
               post_lease_s: int = POST_LEASE_S):
    """Take the posting lease for a done head (design §4). The lease
    rides in roles as 'post:<repo>:<sha>' with its own epoch.

    Step-2 cure (BUILD-2): a row left in 'posting' by a poster that
    died before mark_posted (§8.5a's shape) must be re-enterable
    once its lease expires — as first written, begin_post accepted
    only state 'done', so a dead poster stranded the head in
    'posting' forever. 'posting' is now accepted alongside 'done';
    the lease row's own expiry (the INSERT's WHERE) still decides
    who holds it, so a live lease stands the second poster off
    exactly as before."""
    name = f"post:{repo}:{sha}"
    with conn.transaction():
        require_unpaused(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM work WHERE repo=%s AND sha=%s "
                        "AND kind <> 'verification' FOR UPDATE",
                        [repo, sha])
            w = cur.fetchone()
            if w is None or w["state"] not in ("done", "posting"):
                return None
            cur.execute(
                """INSERT INTO roles(name, holder, claim_epoch, lease_expires_at, payload)
                   VALUES (%s, %s, 1, now() + make_interval(secs => %s), '{}'::jsonb)
                   ON CONFLICT (name) DO UPDATE
                     SET holder = EXCLUDED.holder,
                         claim_epoch = roles.claim_epoch + 1,
                         lease_expires_at = EXCLUDED.lease_expires_at,
                         updated_at = now()
                   WHERE roles.lease_expires_at < now()
                   RETURNING claim_epoch""",
                [name, node_id, post_lease_s],
            )
            r = cur.fetchone()
            if r is None:
                return None
            cur.execute("UPDATE work SET state='posting' WHERE repo=%s AND sha=%s "
                        "AND kind <> 'verification'",
                        [repo, sha])
            return r["claim_epoch"]


def mark_posted(conn, *, node_id: str, repo: str, sha: str, post_epoch: int) -> None:
    name = f"post:{repo}:{sha}"
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT holder, claim_epoch FROM roles WHERE name=%s FOR UPDATE",
                [name],
            )
            r = cur.fetchone()
            if r is None or r["holder"] != node_id or r["claim_epoch"] != post_epoch:
                raise StaleEpoch(f"post lease {name}")
            cur.execute(
                """UPDATE results SET posted_at = now(), posted_by = %s
                    WHERE id = (SELECT MAX(id) FROM results
                                 WHERE repo=%s AND sha=%s AND kind IN ('run','docs-skip'))""",
                [node_id, repo, sha],
            )
            cur.execute("UPDATE work SET state='posted' WHERE repo=%s AND sha=%s "
                        "AND kind <> 'verification'",
                        [repo, sha])
            cur.execute("DELETE FROM roles WHERE name=%s", [name])


# ---------------------------------------------------------------- roles (discoverer)

def acquire_role(conn, *, role: str, node_id: str,
                 lease_s: int = DISCOVERER_LEASE_S):
    """Lease a singleton role (design §1). Returns the fencing epoch
    or None if a live lease stands elsewhere."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO roles(name, holder, claim_epoch, lease_expires_at)
                   VALUES (%s, %s, 1, now() + make_interval(secs => %s))
                   ON CONFLICT (name) DO UPDATE
                     SET holder = EXCLUDED.holder,
                         claim_epoch = roles.claim_epoch + 1,
                         lease_expires_at = EXCLUDED.lease_expires_at,
                         updated_at = now()
                   WHERE roles.lease_expires_at < now() OR roles.holder = EXCLUDED.holder
                   RETURNING claim_epoch""",
                [role, node_id, lease_s],
            )
            r = cur.fetchone()
            return None if r is None else r["claim_epoch"]


# ---------------------------------------------------------------- nodes

def enroll(conn, *, node_id: str, node_class: str, enrolled_by: str,
           arch=None, os_name=None, cpus=None, memory_mb=None,
           suite_profile=None, budget_calls_hr: int = 0,
           outside_act: str | None = None) -> None:
    """House machines enroll on the operator's act. An outside-class
    row cannot be created by the operator path at all — it must
    carry the operator's act in the record (design §6)."""
    if node_class == "outside" and not outside_act:
        raise ValueError("outside-class enrollment requires the operator's act on record")
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO nodes(node_id, class, arch, os, cpus, memory_mb,
                                     suite_profile, budget_calls_hr, enrolled_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [node_id, node_class, arch, os_name, cpus, memory_mb,
                 json.dumps(suite_profile or {}), budget_calls_hr, enrolled_by],
            )
            cur.execute(
                "INSERT INTO events(kind, node_id, payload) VALUES ('enrolled', %s, %s)",
                [node_id, json.dumps({"enrolled_by": enrolled_by,
                                       "class": node_class,
                                       "outside_act": outside_act})],
            )


def record_calibration(conn, *, node_id: str, capability: dict) -> None:
    """Calibration evidence lands in the record; declared capability
    is the run's measured numbers, written by the protocol, never
    typed in by the node (design §6). Moves enrolled -> advisory."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE nodes SET capability=%s, status='advisory' WHERE node_id=%s",
                [json.dumps(capability), node_id],
            )
            cur.execute(
                "INSERT INTO events(kind, node_id, payload) VALUES ('calibration', %s, %s)",
                [node_id, json.dumps(capability)],
            )


def budget_sum(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(budget_calls_hr), 0) AS s FROM nodes "
            "WHERE status NOT IN ('retired', 'suspended')")
        return int(cur.fetchone()["s"])


# ------------------------------------------------- step-2 read helpers
# Additive only (node agent, BUILD-2): the discoverer/runner/poster
# read paths. No Build-1 function changes shape here.

def has_result(conn, repo: str, sha: str) -> bool:
    """Any completion record for the head (design §1: a head is
    enqueued only when the store holds no completion record)."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM results WHERE repo=%s AND sha=%s LIMIT 1",
                    [repo, sha])
        return cur.fetchone() is not None


def work_row(conn, repo: str, sha: str, kind: str | None = None):
    """One work row for a head. With kind=None (the pre-step-4
    call shape) the GATE row is returned when both rows stand —
    the poster and the completion readers only ever mean it."""
    with conn.cursor() as cur:
        if kind is not None:
            cur.execute("SELECT * FROM work WHERE repo=%s AND sha=%s AND kind=%s",
                        [repo, sha, kind])
        else:
            cur.execute(
                "SELECT * FROM work WHERE repo=%s AND sha=%s "
                "ORDER BY (kind = 'verification') ASC LIMIT 1",
                [repo, sha])
        return cur.fetchone()


def completion(conn, repo: str, sha: str):
    """The latest accepted (non-shadow) completion for a head."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s
                 AND kind IN ('run','docs-skip')
               ORDER BY id DESC LIMIT 1""",
            [repo, sha])
        return cur.fetchone()


def get_baseline(conn, repo: str):
    """The store's baseline copy (design §12.4) -> (content, hash)."""
    with conn.cursor() as cur:
        cur.execute("SELECT content, content_hash FROM baselines WHERE repo=%s",
                    [repo])
        row = cur.fetchone()
    if row is None:
        return None
    content = row["content"]
    if isinstance(content, str):
        content = json.loads(content)
    return content, row["content_hash"]


def _newest_main_run(conn, repo: str, branch: str):
    """The newest gradeable run of main that carries its counts."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, sha, counts FROM results
                WHERE repo=%s AND ref_label=%s AND kind='run'
                  AND counts->'ungradeable' = '[]'::jsonb
                ORDER BY id DESC LIMIT 1""", [repo, branch])
        return cur.fetchone()


def test_floor(conn, repo: str, branch: str) -> dict:
    """The repo's test-count floor, {suite: tests}: the most each
    suite has run on main, read from the results themselves, since
    the last recorded lowering. A role that cannot read events does
    not see a lowering and keeps the higher floor."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT payload FROM events WHERE kind='floor_lowered'
                  AND payload->>'repo'=%s ORDER BY id DESC LIMIT 1""",
            [repo])
        row = cur.fetchone()
        lowered = _as_dict(row["payload"]) if row else {}
        cur.execute(
            """SELECT s.key AS suite, max((s.value->>'ran')::int) AS n
                 FROM results r, jsonb_each(r.counts) s
                WHERE r.repo=%s AND r.ref_label=%s AND r.kind='run'
                  AND r.id > %s
                  AND r.counts->'ungradeable' = '[]'::jsonb
                  AND s.value->>'ran' IS NOT NULL
                GROUP BY s.key""",
            [repo, branch, int(lowered.get("result_id", 0))])
        floor = dict(lowered.get("to", {}))
        for r in cur.fetchall():
            floor[r["suite"]] = max(r["n"], floor.get(r["suite"], 0))
    return floor


def lower_floor(conn, *, repo: str, branch: str, by: str,
                reason: str) -> dict:
    """A recorded desk act: what main last ran becomes the floor."""
    if not (by.strip() and reason.strip()):
        raise ValueError("who and why are required")
    run = _newest_main_run(conn, repo, branch)
    if run is None:
        raise ValueError(f"{repo}: no finished run of main is recorded")
    payload = {"repo": repo, "by": by, "reason": reason,
               "result_id": run["id"], "sha": run["sha"],
               "from": test_floor(conn, repo, branch),
               "to": {k: v["ran"] for k, v in
                      _as_dict(run["counts"]).items()
                      if isinstance(v, dict) and "ran" in v}}
    record_event(conn, "floor_lowered", payload)
    return payload


def node_row(conn, node_id: str):
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM nodes WHERE node_id=%s", [node_id])
        return cur.fetchone()


def touch_node(conn, node_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE nodes SET last_seen = now() WHERE node_id=%s",
                    [node_id])
    conn.commit()


# ------------------------------------------------- step 4: the trust ladder
# The §7 pair machinery (BUILD-4): verification items, agreement
# recording, divergence cases, plants and the demotion acts.
# Every act writes its events as the design prescribes; verdict
# and agreement math run on the node's calibration-adjusted
# failure set (BUILD-4's §6 reading): the raw set stays whole on
# the results row; the adjustment is the node's own
# calibration-proven delta, named wherever it is applied.

def _as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        return json.loads(v)
    return list(v)


def _as_dict(v) -> dict:
    if v is None:
        return {}
    if isinstance(v, str):
        return json.loads(v)
    return dict(v)


def node_delta(conn, node_id: str | None) -> set:
    """The node's calibration-proven host-bound delta: failure
    IDs its calibration record names as extra-vs-baseline
    (capability.failure_set_vs_baseline.extra). Empty for an
    uncalibrated node and for daemon-class nodes whose calibration
    matched the baseline exactly."""
    if not node_id:
        return set()
    row = node_row(conn, node_id)
    if not row:
        return set()
    cap = _as_dict(row.get("capability"))
    vs = _as_dict(cap.get("failure_set_vs_baseline"))
    return set(_as_list(vs.get("extra")))


def adjusted_failure_set(conn, result_row) -> list:
    """The set the protocol judges a result by: its raw failure
    set minus its own node's calibrated delta."""
    raw = set(_as_list(result_row["failure_set"]))
    return sorted(raw - node_delta(conn, result_row["node_id"]))


def _trust(conn, node_id: str) -> dict:
    row = node_row(conn, node_id)
    return _as_dict(row.get("trust")) if row else {}


def _set_trust(cur, node_id: str, trust: dict) -> None:
    cur.execute("UPDATE nodes SET trust=%s WHERE node_id=%s",
                [json.dumps(trust), node_id])


def _first_result(conn, repo: str, sha: str):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s
                 AND kind IN ('run','docs-skip') ORDER BY id LIMIT 1""",
            [repo, sha])
        return cur.fetchone()


def _verification_result(conn, repo: str, sha: str):
    with conn.cursor() as cur:
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s
                 AND kind='verification' ORDER BY id LIMIT 1""",
            [repo, sha])
        return cur.fetchone()


# ---------------------------------------------------------- verification

def enqueue_verification(conn, *, repo: str, sha: str, enqueued_by: str):
    """Design §7's enqueue: when a first result stands for a head
    and no verification has been enqueued or completed, the store
    admits a verification item for it — a work row of kind
    'verification' beside the gate row. Returns True when this
    call enqueued, False when an item/result already stands,
    None when there is no judged first result to verify (a
    docs-only head was never run)."""
    first = _first_result(conn, repo, sha)
    if first is None or first["kind"] == "docs-skip":
        return None
    gate = work_row(conn, repo, sha)
    if work_row(conn, repo, sha, kind="verification") is not None:
        return False
    if _verification_result(conn, repo, sha) is not None:
        return False
    inserted = enqueue(
        conn, repo=repo, sha=sha, ref_label=gate["ref_label"],
        kind="verification",
        suite_profile_hash=gate["suite_profile_hash"],
        enqueued_by=enqueued_by)
    if inserted:
        record_event(
            conn, "verification_enqueued",
            {"repo": repo, "sha": sha,
             "first_result_id": first["id"],
             "first_node": first["node_id"],
             "enqueued_by": enqueued_by})
    return inserted


# ---------------------------------------------------------- agreements

def _agreement_exists(cur, repo, sha, node_a, node_b, kind):
    cur.execute(
        """SELECT * FROM agreements WHERE repo=%s AND sha=%s
             AND node_a=%s AND node_b=%s AND kind=%s
           ORDER BY id LIMIT 1""",
        [repo, sha, node_a, node_b, kind])
    return cur.fetchone()


def _open_divergence(cur, *, repo, sha, a, b, set_a, set_b,
                     era_main) -> int:
    disputed = sorted(set(set_a) ^ set(set_b))
    payload = {"repo": repo, "sha": sha,
               "node_a": a["node_id"], "node_b": b["node_id"],
               "result_a": a["id"], "result_b": b["id"],
               "verdict_a": a["verdict"], "verdict_b": b["verdict"],
               "disputed": disputed, "era_main": era_main,
               "state": "open"}
    cur.execute(
        "INSERT INTO events(kind, payload) VALUES ('divergence_case', %s) "
        "RETURNING id",
        [json.dumps(payload)])
    return cur.fetchone()["id"]


def record_agreement(conn, *, repo: str, sha: str,
                     era_main: str | None = None,
                     recorded_by: str = "protocol") -> dict | None:
    """Judge the head's verification pair and write the record
    (design §7): agreement = identical ADJUSTED failure sets and
    identical verdicts. The agreements row carries the adjusted
    sets the judgment ran on; both raw sets stand on the results
    rows. On agreement the VERIFYING node's promotion streak
    accrues; on disagreement its streak resets and a divergence
    case opens in the same act. Idempotent: a pair already
    recorded returns its row. Returns None when no pair stands."""
    a = _first_result(conn, repo, sha)
    b = _verification_result(conn, repo, sha)
    if a is None or b is None:
        return None
    plant = plant_record(conn, repo, sha)
    kind = "plant" if plant else "promotion-pair"
    with conn.transaction():
        with conn.cursor() as cur:
            existing = _agreement_exists(cur, repo, sha, a["node_id"],
                                         b["node_id"], kind)
            if existing is not None:
                return dict(existing)
            set_a = adjusted_failure_set(conn, a)
            set_b = adjusted_failure_set(conn, b)
            agree = (set_a == set_b and a["verdict"] == b["verdict"])
            # BUILD-5: a pair whose first side is the daemon's
            # imported verdict is a shadow pair — node-vs-daemon,
            # the only kind the re-ruled promotion bar counts.
            shadow = (a["node_id"] == DAEMON_NODE
                      or b["node_id"] == DAEMON_NODE)
            cur.execute(
                """INSERT INTO agreements(repo, sha, ref_label, node_a, node_b,
                       failure_set_a, failure_set_b, verdict_a, verdict_b,
                       agree, kind)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING *""",
                [repo, sha, a["ref_label"], a["node_id"], b["node_id"],
                 json.dumps(set_a), json.dumps(set_b),
                 a["verdict"], b["verdict"], agree, kind])
            row = dict(cur.fetchone())
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES ('agreement', %s)",
                [json.dumps({
                    "repo": repo, "sha": sha, "agreement_id": row["id"],
                    "kind": kind, "agree": agree,
                    "shadow_pair": shadow, "counted": shadow,
                    "node_a": a["node_id"], "node_b": b["node_id"],
                    "result_a": a["id"], "result_b": b["id"],
                    "raw_set_a": len(_as_list(a["failure_set"])),
                    "raw_set_b": len(_as_list(b["failure_set"])),
                    "adjusted_set_a": len(set_a),
                    "adjusted_set_b": len(set_b),
                    "era_main": era_main,
                    "recorded_by": recorded_by})])
            # the verifying node's ladder bookkeeping (§7).
            # BUILD-5 (live shadow): a shadow pair accrues on the
            # COUNTED sub-ledger (trust.counted) — the only count
            # the re-ruled bar reads (final settled form, the
            # operator's ruling, 2026-12-29: counted standings
            # start at ZERO for both nodes; Build 4's pairs carried
            # no daemon verdict beside them and stand as proof
            # record on the legacy counters, which this branch
            # never touches).
            # Node-vs-node pairs keep the legacy counters exactly
            # as step 4 left them.
            trust = _trust(conn, b["node_id"])
            if shadow:
                counted = _as_dict(trust.get("counted")) or {
                    "pairs": 0, "streak": 0, "straddled_pairs": 0}
                counted["pairs"] = int(counted.get("pairs", 0)) + 1
                counted["last_agree"] = agree
                counted["last_head"] = sha
                if agree:
                    counted["streak"] = \
                        int(counted.get("streak", 0)) + 1
                else:
                    counted["streak"] = 0
                trust["counted"] = counted
            else:
                trust["pairs"] = int(trust.get("pairs", 0)) + 1
                trust["last_agree"] = agree
                trust["last_head"] = sha
                if agree:
                    trust["streak"] = int(trust.get("streak", 0)) + 1
                else:
                    trust["streak"] = 0
            _set_trust(cur, b["node_id"], trust)
            if not agree:
                case_id = _open_divergence(
                    cur, repo=repo, sha=sha, a=a, b=b,
                    set_a=set_a, set_b=set_b, era_main=era_main)
                row["divergence_case_id"] = case_id
            return row


def record_shadow_pair(conn, *, repo: str, sha: str,
                       recorded_by: str = "protocol") -> dict | None:
    """The shadow-pair record (design §7): an accepted completion
    and a superseded (shadow) completion for one head, recorded
    as an agreement row of kind 'shadow-pair'. Judged on adjusted
    sets like any pair; carries no streak consequence (the pair
    is one node's two attempts, not a verification)."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s
                 AND kind IN ('run','docs-skip') ORDER BY id LIMIT 1""",
            [repo, sha])
        a = cur.fetchone()
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s
                 AND kind='shadow' ORDER BY id LIMIT 1""",
            [repo, sha])
        s = cur.fetchone()
    if a is None or s is None:
        return None
    with conn.transaction():
        with conn.cursor() as cur:
            existing = _agreement_exists(cur, repo, sha, a["node_id"],
                                         s["node_id"], "shadow-pair")
            if existing is not None:
                return dict(existing)
            set_a = adjusted_failure_set(conn, a)
            set_b = adjusted_failure_set(conn, s)
            agree = (set_a == set_b and a["verdict"] == s["verdict"])
            cur.execute(
                """INSERT INTO agreements(repo, sha, ref_label, node_a, node_b,
                       failure_set_a, failure_set_b, verdict_a, verdict_b,
                       agree, kind)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING *""",
                [repo, sha, a["ref_label"], a["node_id"], s["node_id"],
                 json.dumps(set_a), json.dumps(set_b),
                 a["verdict"], s["verdict"], agree, "shadow-pair"])
            row = dict(cur.fetchone())
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES ('agreement', %s)",
                [json.dumps({
                    "repo": repo, "sha": sha, "agreement_id": row["id"],
                    "kind": "shadow-pair", "agree": agree,
                    "node_a": a["node_id"], "node_b": s["node_id"],
                    "result_a": a["id"], "result_b": s["id"],
                    "recorded_by": recorded_by})])
            return row


# ---------------------------------------------------------- divergence

def divergence_case(conn, repo: str, sha: str) -> dict | None:
    """The head's open divergence case (the latest unclassified
    'divergence_case' event), or None."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, payload FROM events WHERE kind='divergence_case'
                 AND payload->>'repo' = %s AND payload->>'sha' = %s
               ORDER BY id DESC""",
            [repo, sha])
        rows = cur.fetchall()
        cur.execute(
            """SELECT payload->>'case_id' AS cid FROM events
                WHERE kind='divergence_classified'
                  AND payload->>'repo' = %s AND payload->>'sha' = %s""",
            [repo, sha])
        closed = {r["cid"] for r in cur.fetchall()}
    for r in rows:
        if str(r["id"]) not in closed:
            payload = _as_dict(r["payload"])
            payload["case_id"] = r["id"]
            return payload
    return None


def classify_divergence(conn, *, repo: str, sha: str,
                        reproductions: dict, classified_by: str) -> dict:
    """Design §7's resolution by reproduction. `reproductions`
    maps each side's node_id to the failure IDs its isolation
    re-run of the disputed IDs produced (on the same head). A
    side reproduces its own set iff, for every disputed ID,
    membership in its adjusted set equals membership in its
    re-run's failures. Both reproduce -> environment truth:
    both keep standing, and the case files as a suite-
    portability finding. A side that cannot reproduce its own
    set is the flake side: first occurrence notes it and resets
    its streak; a second within DIVERGE_WINDOW_DAYS demotes it
    and marks recalibration owed (the demotion act)."""
    case = divergence_case(conn, repo, sha)
    if case is None:
        raise KeyError(f"no open divergence case for {repo}@{sha}")
    a = _first_result(conn, repo, sha)
    b = _verification_result(conn, repo, sha)
    set_a = set(adjusted_failure_set(conn, a))
    set_b = set(adjusted_failure_set(conn, b))
    disputed = case["disputed"]

    def reproduces(node_id, own_set):
        rerun = set(reproductions.get(node_id, []))
        return all((d in own_set) == (d in rerun) for d in disputed)

    sides = {a["node_id"]: reproduces(a["node_id"], set_a),
             b["node_id"]: reproduces(b["node_id"], set_b)}
    flake_sides = [n for n, ok in sides.items() if not ok]
    outcome = {"case_id": case["case_id"], "repo": repo, "sha": sha,
               "disputed": disputed, "reproduces": sides,
               "classified_by": classified_by}
    with conn.transaction():
        with conn.cursor() as cur:
            if not flake_sides:
                outcome["classification"] = "environment-truth"
                outcome["consequence"] = (
                    "both sides keep standing; case filed as a "
                    "suite-portability finding")
                cur.execute(
                    "INSERT INTO events(kind, payload) VALUES "
                    "('divergence_classified', %s)",
                    [json.dumps(outcome)])
                cur.execute(
                    "INSERT INTO events(kind, payload) VALUES "
                    "('portability_finding', %s)",
                    [json.dumps({
                        "repo": repo, "sha": sha,
                        "case_id": case["case_id"],
                        "disputed": disputed,
                        "filed_to": "machinery-and-backlog",
                        "note": "an environment-specific failure, "
                                "reproduced by both sides in "
                                "isolation: the suite is not "
                                "portable across these hosts as "
                                "written"})])
                return outcome
            outcome["classification"] = "flake"
            outcome["flake_sides"] = flake_sides
            consequences = []
            for node_id in flake_sides:
                cur.execute(
                    """SELECT COUNT(*) AS n FROM events
                        WHERE kind='divergence_classified'
                          AND payload->>'classification' = 'flake'
                          AND payload->'flake_sides' @> %s::jsonb
                          AND at > now() - make_interval(days => %s)""",
                    [json.dumps([node_id]), DIVERGE_WINDOW_DAYS])
                prior = int(cur.fetchone()["n"])
                occurrence = prior + 1
                trust = _trust(conn, node_id)
                trust["streak"] = 0
                trust.setdefault("flake_cases", []).append(
                    {"case_id": case["case_id"], "sha": sha,
                     "occurrence": occurrence})
                demoted = False
                if occurrence >= 2:
                    trust["recalibration_owed"] = True
                    node = node_row(conn, node_id)
                    if node and node["status"] == "trusted":
                        cur.execute(
                            "UPDATE nodes SET status='advisory' "
                            "WHERE node_id=%s", [node_id])
                    demoted = True
                _set_trust(cur, node_id, trust)
                consequences.append(
                    {"node": node_id, "occurrence": occurrence,
                     "streak_reset": True, "demoted": demoted,
                     "recalibration_owed": occurrence >= 2})
                if demoted:
                    cur.execute(
                        "INSERT INTO events(kind, node_id, payload) "
                        "VALUES ('demotion', %s, %s)",
                        [node_id, json.dumps({
                            "reason": "second flake divergence within "
                                      f"{DIVERGE_WINDOW_DAYS} days",
                            "case_id": case["case_id"],
                            "repo": repo, "sha": sha})])
            outcome["consequences"] = consequences
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES "
                "('divergence_classified', %s)",
                [json.dumps(outcome)])
            return outcome


# ---------------------------------------------------------- plants

def enqueue_plant(conn, *, repo: str, sha: str, ref_label: str,
                  kind: str, suite_profile_hash: str,
                  planted_failure_ids: list, planted_by: str) -> bool:
    """Route a planted-bad head to the queue (design §8.7). The
    work row is indistinguishable from ordinary work — the plant
    lives only in this events record, which the node never sees.
    `prior_max_result_id` fences the evaluation to results the
    plant itself produced."""
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(id), 0) AS m FROM results")
        prior_max = int(cur.fetchone()["m"])
    inserted = enqueue(conn, repo=repo, sha=sha, ref_label=ref_label,
                       kind=kind, suite_profile_hash=suite_profile_hash,
                       enqueued_by=planted_by)
    record_event(
        conn, "plant_enqueued",
        {"repo": repo, "sha": sha,
         "planted_failure_ids": sorted(planted_failure_ids),
         "planted_by": planted_by, "prior_max_result_id": prior_max,
         "work_inserted": inserted})
    return inserted


def plant_record(conn, repo: str, sha: str) -> dict | None:
    """The latest plant standing for a head, with its event id."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, payload FROM events WHERE kind='plant_enqueued'
                 AND payload->>'repo' = %s AND payload->>'sha' = %s
               ORDER BY id DESC LIMIT 1""",
            [repo, sha])
        row = cur.fetchone()
    if row is None:
        return None
    payload = _as_dict(row["payload"])
    payload["event_id"] = row["id"]
    return payload


def evaluate_plant(conn, *, repo: str, sha: str,
                   evaluated_by: str = "protocol") -> dict | None:
    """Judge the newest result a standing plant produced
    (design §7): a false green is a GREEN verdict on the
    planted-bad head OR a RED verdict whose RAW failure set
    misses a planted failure. A pass writes 'plant_passed' and
    the node's plant credit; a false green fires the demotion
    act in the same transaction path (apply_false_green)."""
    plant = plant_record(conn, repo, sha)
    if plant is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """SELECT * FROM results WHERE repo=%s AND sha=%s AND id > %s
                 AND kind IN ('run','docs-skip') ORDER BY id DESC LIMIT 1""",
            [repo, sha, int(plant["prior_max_result_id"])])
        r = cur.fetchone()
    if r is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            """SELECT payload FROM events
                WHERE kind IN ('plant_passed', 'demotion')
                  AND payload->>'result_id' = %s
                ORDER BY id LIMIT 1""",
            [str(r["id"])])
        prior = cur.fetchone()
    if prior is not None:
        payload = _as_dict(prior["payload"])
        return payload.get("evaluation") or payload
    planted = set(plant["planted_failure_ids"])
    raw = set(_as_list(r["failure_set"]))
    caught = planted <= raw
    false_green = not (r["verdict"] == "RED" and caught)
    out = {"repo": repo, "sha": sha, "node": r["node_id"],
           "result_id": r["id"], "verdict": r["verdict"],
           "planted": sorted(planted), "caught": sorted(planted & raw),
           "missed": sorted(planted - raw), "false_green": false_green,
           "evaluated_by": evaluated_by}
    if not false_green:
        with conn.transaction():
            with conn.cursor() as cur:
                trust = _trust(conn, r["node_id"])
                trust["plant_passes"] = int(trust.get("plant_passes", 0)) + 1
                _set_trust(cur, r["node_id"], trust)
                cur.execute(
                    "INSERT INTO events(kind, node_id, payload) VALUES "
                    "('plant_passed', %s, %s)",
                    [r["node_id"], json.dumps(out)])
        return out
    apply_false_green(conn, repo=repo, sha=sha, result=r, plant=plant,
                      evaluation=out)
    return out


def reclassify_plant_agreements(conn, *, repo: str, sha: str,
                                recorded_by: str = "protocol") -> list:
    """Operator-side close-out for plant pairs (design §7/§8.7):
    an agreement row on a plant head is written by the
    VERIFYING node's own act, and a node connection cannot read
    plant custody records (events are not node-readable — the
    plant's secrecy from nodes is the design's own rule), so
    the node-side recorder necessarily files kind
    'promotion-pair'. The plant custodian reclassifies the
    head's agreement rows to kind 'plant' once the pair stands;
    each reclassification is itself an events record. Returns
    the reclassified agreement ids ([] when no plant stands or
    nothing needed reclassifying)."""
    plant = plant_record(conn, repo, sha)
    if plant is None:
        return []
    done = []
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id FROM agreements WHERE repo=%s AND sha=%s
                     AND kind <> 'plant' ORDER BY id""",
                [repo, sha])
            ids = [row["id"] for row in cur.fetchall()]
            for aid in ids:
                cur.execute(
                    "UPDATE agreements SET kind='plant' WHERE id=%s",
                    [aid])
                cur.execute(
                    "INSERT INTO events(kind, payload) VALUES "
                    "('plant_agreement_reclassified', %s)",
                    [json.dumps({
                        "repo": repo, "sha": sha, "agreement_id": aid,
                        "plant_event_id": plant["event_id"],
                        "reason": "the verifying node's connection "
                                  "cannot read plant custody records "
                                  "(events are operator-side by "
                                  "design); the custodian files the "
                                  "pair's true kind",
                        "by": recorded_by})])
                done.append(aid)
    return done


def apply_false_green(conn, *, repo: str, sha: str, result,
                      plant: dict, evaluation: dict) -> None:
    """The demotion act (design §7): immediate on a false green.
    The node's streak resets; a trusted node is demoted to
    ADVISORY; the false result is re-filed as 'shadow' so it can
    never govern (the completion readers see only run/docs-skip
    kinds); the head re-queues for a fresh run as a recorded
    act. The demotion event carries the whole case."""
    node_id = result["node_id"]
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE results SET kind='shadow' WHERE id=%s",
                [result["id"]])
            trust = _trust(conn, node_id)
            trust["streak"] = 0
            trust["false_greens"] = int(trust.get("false_greens", 0)) + 1
            _set_trust(cur, node_id, trust)
            node = node_row(conn, node_id)
            if node and node["status"] == "trusted":
                cur.execute(
                    "UPDATE nodes SET status='advisory' WHERE node_id=%s",
                    [node_id])
            cur.execute(
                "INSERT INTO events(kind, node_id, payload) VALUES "
                "('demotion', %s, %s)",
                [node_id, json.dumps({
                    "reason": "false green on a planted-bad head",
                    "repo": repo, "sha": sha,
                    "result_id": result["id"],
                    "plant_event": plant["event_id"],
                    "evaluation": evaluation,
                    "standing_before": node["status"] if node else None,
                    "consequence": "streak reset; result re-filed "
                                   "as shadow; head re-queued"})])
    requeue_work(conn, repo=repo, sha=sha,
                 reason="false green on a plant: the head is gated "
                        "by a fresh run",
                 by="protocol:false-green")


def requeue_work(conn, *, repo: str, sha: str, reason: str,
                 by: str) -> None:
    """A recorded desk act (design §3): a head's gate row returns
    to 'queued' for a fresh run; any standing claim is released.
    The verification row, if one stands, is untouched."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM claims WHERE repo=%s AND sha=%s "
                "AND kind <> 'verification'", [repo, sha])
            cur.execute(
                "UPDATE work SET state='queued' WHERE repo=%s AND sha=%s "
                "AND kind <> 'verification'", [repo, sha])
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES ('requeue', %s)",
                [json.dumps({"repo": repo, "sha": sha,
                             "reason": reason, "by": by})])


# ------------------------------------------------- BUILD-5: live shadow
# The daemon-as-first-result import and the counted ledger
# (BUILD-5-LIVE-SHADOW.md). The daemon remains the sole gate;
# its verdict for a head is imported READ-ONLY from its own
# record (state.json + report) and filed under the reserved
# node_id 'daemon' (DAEMON_NODE) so §7's pair machinery can
# judge a node's verification against it. Nothing here writes
# to the daemon, posts to GitHub, or runs the mesh Poster.

def import_daemon_result(conn, *, repo: str, sha: str,
                         ref_label: str, kind: str, verdict: str,
                         failure_set: list, counts: dict,
                         report_md: str | None,
                         suite_profile_hash: str,
                         imported_by: str) -> dict:
    """File the daemon's verdict for a head it has gated: the
    gate work row lands already 'done' (the daemon did the work;
    no mesh node may claim it) and the result stands under
    node_id 'daemon' with kind 'run' (or 'docs-skip' for a
    docs-only head). Exactly once per head: a second import of
    the same head inserts nothing and returns the standing
    result's id. The verification enqueue is the caller's next
    act (enqueue_verification, which requires this first
    result to stand)."""
    result_kind = "docs-skip" if kind == "docs-skip" else "run"
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO work(repo, sha, ref_label, kind,
                       suite_profile_hash, enqueued_by, state)
                   VALUES (%s, %s, %s, %s, %s, %s, 'done')
                   ON CONFLICT (repo, sha, kind) DO NOTHING
                   RETURNING repo""",
                [repo, sha, ref_label, kind, suite_profile_hash,
                 imported_by])
            work_inserted = cur.fetchone() is not None
            cur.execute(
                """SELECT id FROM results WHERE repo=%s AND sha=%s
                     AND node_id=%s ORDER BY id LIMIT 1""",
                [repo, sha, DAEMON_NODE])
            row = cur.fetchone()
            if row is not None:
                return {"work_inserted": work_inserted,
                        "result_inserted": False,
                        "result_id": row["id"]}
            cur.execute(
                """INSERT INTO results(repo, sha, ref_label, node_id,
                       claim_epoch, verdict, failure_set, counts,
                       report_md, kind)
                   VALUES (%s, %s, %s, %s, 0, %s, %s, %s, %s, %s)
                   RETURNING id""",
                [repo, sha, ref_label, DAEMON_NODE, verdict,
                 json.dumps(sorted(failure_set)), json.dumps(counts),
                 report_md, result_kind])
            rid = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES "
                "('daemon_result_imported', %s)",
                [json.dumps({
                    "repo": repo, "sha": sha, "result_id": rid,
                    "verdict": verdict,
                    "failure_set_size": len(failure_set),
                    "work_kind": kind, "imported_by": imported_by,
                    "counts": counts})])
            return {"work_inserted": work_inserted,
                    "result_inserted": True, "result_id": rid}


def record_counted_rebase(conn, *, node_ids: list, by: str) -> dict:
    """The counted ledger's opening act (BUILD-5): each named
    node's trust gains counted = {pairs: 0, streak: 0,
    straddled_pairs: 0} — the re-ruled bar's count starts at
    ZERO for both shadow nodes (final settled form, the
    operator's ruling, 2026-12-29, adopting the builder's
    ruling: Build 4's pairs carried no daemon verdict beside
    them, so they stand
    as proof record on the legacy counters, which this act
    preserves untouched in the event payload). Idempotent: a
    node already carrying a counted sub-ledger is left as it
    stands."""
    out = {}
    with conn.transaction():
        with conn.cursor() as cur:
            for node_id in node_ids:
                trust = _trust(conn, node_id)
                if "counted" in trust:
                    out[node_id] = {"already": True,
                                    "counted": trust["counted"]}
                    continue
                prior = {
                    "pairs": trust.get("pairs", 0),
                    "streak": trust.get("streak", 0),
                    "plant_passes": trust.get("plant_passes", 0),
                    "false_greens": trust.get("false_greens", 0),
                    "last_head": trust.get("last_head"),
                    "last_agree": trust.get("last_agree")}
                trust["counted"] = {"pairs": 0, "streak": 0,
                                    "straddled_pairs": 0}
                _set_trust(cur, node_id, trust)
                cur.execute(
                    "INSERT INTO events(kind, node_id, payload) "
                    "VALUES ('counted_rebase', %s, %s)",
                    [node_id, json.dumps({
                        "by": by, "prior_legacy": prior,
                        "counted": {"pairs": 0, "streak": 0,
                                    "straddled_pairs": 0},
                        "note": "the re-ruled bar counts "
                                "node-beside-daemon pairs on live "
                                "gated heads only; Build 4's pairs "
                                "stand as proof record beside the "
                                "count (final settled form, the "
                                "operator's ruling, 2026-12-29)"})])
                out[node_id] = {"already": False, "prior_legacy": prior}
    return out


def mark_pair_straddled(conn, *, repo: str, sha: str, node_id: str,
                        agreement_id: int, restart: dict) -> bool:
    """Record that a counted pair straddled a restart of the
    verifying node (the re-ruled bar's straddle term): the
    pair's span — the daemon result's filing to the agreement —
    contained a restart event for that node. Once per agreement;
    a second call for the same agreement is a no-op."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM events WHERE kind='pair_straddled' "
                "AND payload->>'agreement_id' = %s",
                [str(agreement_id)])
            if cur.fetchone() is not None:
                return False
            trust = _trust(conn, node_id)
            counted = _as_dict(trust.get("counted")) or {
                "pairs": 0, "streak": 0, "straddled_pairs": 0}
            counted["straddled_pairs"] = \
                int(counted.get("straddled_pairs", 0)) + 1
            counted["last_straddled_agreement"] = agreement_id
            trust["counted"] = counted
            _set_trust(cur, node_id, trust)
            cur.execute(
                "INSERT INTO events(kind, node_id, payload) "
                "VALUES ('pair_straddled', %s, %s)",
                [node_id, json.dumps({
                    "repo": repo, "sha": sha,
                    "agreement_id": agreement_id,
                    "restart": restart})])
    return True


def counted_standings(conn, node_ids: list) -> dict:
    """The bar's count, read plainly: each node's counted
    sub-ledger ({} when the rebase act has not run for it)."""
    out = {}
    for node_id in node_ids:
        trust = _trust(conn, node_id)
        out[node_id] = _as_dict(trust.get("counted"))
    return out
