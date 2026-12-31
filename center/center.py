#!/usr/bin/env python3
"""holoci-center — the Railway center's coordination executor
(RAILWAY-CENTER-DESIGN.md §§2-3). A standing service in the
operator's hosting project, enrolled in the mesh store as a
node of kind `center`, ADVISORY, call budget 0.

What it does, on cadence (COMPUTE_S): it computes the baby
watch into the store — one `center_board` event per round and
`center_finding` events on transitions only:

  * heartbeat freshness per baby (store-clock ages against
    SILENCE_BOUND_S), the silence board;
  * silence disambiguation per the baby design's rule: the
    store read comes first (this round IS a live store read),
    then the silent baby's ring voice — a fresh crosscheck of
    the baby's project from outside it reads the silence as
    baby_down / project_down_evidence; no voice in window
    reads silence_undisambiguated;
  * cross-check agreement, computed here and nowhere else:
    a baby's latest report against its ring voice's latest
    crosscheck of that project, inside a two-round window;
  * movement: deployment-id changes across a baby's reports,
    surface flips in its watch states, and the baby_movement
    events babies file themselves, observed in the window;
  * accuracy tallies, carried in the board payload (a baby's
    record is its reports' accuracy + heartbeat — the center
    computes the tallies; it never writes another node's
    trust row).

THE SELF-AGREEMENT EXCLUSION (§2(c), mechanized): the center's
own project (OWN_PROJECT, from the ring configuration) gets
NO verdict from this process. Its board rows carry evidence and verdict: null; no
verdict-class finding is ever filed with that project as
subject or with the center / its baby as subject node; the
agreement and disambiguation functions are never called on
it. The authoritative read of the center is outside it: the
center's own heartbeat in the store, read against a live
store and its ring voice's crosschecks.

Authority, exactly: the center files computations and
findings into the store under its own identity. It gates
nothing, posts nothing, claims no work, runs no suites,
enrolls nobody, and writes no node's row but its own
last_seen (store.touch_node).

Reads ride the store's RLS surface under the center's own
role: nodes under tenant isolation; events under the
tenant-events read policy (its own tenant's node-authored
events). Writes are its own events only.

Failure shape: a failed round files nothing and logs the
error; the heartbeat touch is attempted on its own cadence
regardless, so a compute failure does not fake a silence —
and a dead store takes both down together, which is the
designed global read, never a verdict on the center alone.
"""
import html
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

NODE_ID = os.environ.get("CENTER_NODE_ID", "center-1")
COMPUTE_S = 300
TOUCH_S = 120
SILENCE_BOUND_S = 600
VOICE_WINDOW_S = 600  # two rounds: a voice is a standing witness

# The cross-check ring is CONFIGURATION, not a constant of the
# system (parameterization P20 in the bundle record): which
# projects a deployment watches, and which project's baby
# cross-checks which, are the operator's deployment data.
# THE convention: "A -> B" means A's baby cross-checks B (the
# checker points at the checked). The voice map is the
# inverse: voice(P) is the project whose baby cross-checks P.
# A deployment's ring is a single cycle over its projects
# (RAILWAY-CENTER-DESIGN.md §2(b)).
#
# The configuration arrives as JSON in the HOLOCI_CENTER_RING
# environment variable:
#   {"own_project": "<this service's own project>",
#    "voice_of": {"<project>": "<project whose baby
#                  cross-checks it>", ...}}
# A malformed value raises at startup — fail closed: a center
# that cannot name its own project must not compute verdicts.
# With nothing configured, the EXAMPLE ring below applies. It
# names nobody's projects: against a real store its projects
# match no enrolled baby (every agreement reads "voice baby
# not enrolled") and its self-exclusion never triggers, so
# configure the ring before standing the service up.
EXAMPLE_OWN_PROJECT = "example-hub"
EXAMPLE_VOICE_OF = {
    "example-hub": "example-c",
    "example-a": "example-hub",
    "example-b": "example-a",
    "example-c": "example-b",
}


def _load_ring():
    raw = os.environ.get("HOLOCI_CENTER_RING")
    if raw is None:
        return EXAMPLE_OWN_PROJECT, dict(EXAMPLE_VOICE_OF)
    cfg = json.loads(raw)  # malformed config raises: fail closed
    return cfg["own_project"], dict(cfg["voice_of"])


OWN_PROJECT, VOICE_OF = _load_ring()


# ------------------------------------------------------------------
# THE FACE — a minimal read-only HTTP surface (added 2026-12-30 on
# Joseph's word via Main: "wait until the center has a face").
#
# Two routes, GET only:
#   GET /       the center's own latest center_board event,
#               rendered as a plain HTML page a human can open.
#               The board is fetched fresh per request on a
#               short-lived store connection — the same read the
#               loop itself makes (latest_event under this node's
#               own identity). If no board exists yet, or the
#               store read fails, / still answers 200 with a plain
#               "board unavailable" page: the face being up is
#               not the board being fresh; /health carries the
#               liveness.
#   GET /health plain liveness: this process is up, the node id,
#               and the last completed compute round's time.
# Unknown paths answer 404; non-GET methods answer 405.
#
# The face WRITES NOTHING: no store writes, no file writes, no
# state of its own beyond the in-process LAST_ROUND_AT below. It
# runs in a daemon thread beside the loop; if it fails to start
# or later dies, the loop is unaffected — the loop never calls
# into it, and its start is wrapped so it cannot raise into
# main().
# ------------------------------------------------------------------

LAST_ROUND_AT: str | None = None  # set by main() after each
# completed round; read by the face's /health. In-process only.

FACE_TITLE = "HoloCI Center — board"


def _esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _render_value(v) -> str:
    """One payload value as safe HTML: scalars inline, nested
    structures as nested lists. No field names are invented —
    keys render exactly as the payload carries them."""
    if isinstance(v, dict):
        if not v:
            return "<em>—</em>"
        items = "".join(
            f"<dt>{_esc(k)}</dt><dd>{_render_value(val)}</dd>"
            for k, val in v.items())
        return f"<dl>{items}</dl>"
    if isinstance(v, list):
        if not v:
            return "<em>—</em>"
        items = "".join(f"<li>{_render_value(x)}</li>" for x in v)
        return f"<ul>{items}</ul>"
    return _esc(v)


def _render_board_page(ev: dict | None, note: str | None) -> str:
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        f"<title>{_esc(FACE_TITLE)}</title></head><body>",
        f"<h1>{_esc(FACE_TITLE)}</h1>",
        f"<p>Node: {_esc(NODE_ID)} · Own project: "
        f"{_esc(OWN_PROJECT)}</p>",
    ]
    if ev is None:
        parts.append(
            "<p><strong>Board unavailable.</strong> "
            + _esc(note or "No board is on record yet.")
            + "</p>")
        parts.append("</body></html>")
        return "".join(parts)
    at = ev.get("at")
    parts.append(
        "<p>Latest center_board event at: "
        f"{_esc(at.isoformat() if hasattr(at, 'isoformat') else at)}"
        "</p>")
    parts.append(_render_value(ev.get("payload") or {}))
    parts.append("</body></html>")
    return "".join(parts)


def _fetch_board() -> tuple[dict | None, str | None]:
    """(event, None) on success; (None, reason-class) otherwise.
    SELECT-only: store.connect + latest_event — the loop's own
    read. The reason class names the failure kind only; no
    connection internals ever reach the page."""
    try:
        conn = store.connect()
    except Exception:
        return None, "the store connection failed"
    try:
        ev = latest_event(conn, "center_board", NODE_ID)
    except Exception:
        return None, "the store read failed"
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if ev is None:
        return None, "no board is on record yet"
    return ev, None


class _FaceHandler(BaseHTTPRequestHandler):
    server_version = "holoci-center-face/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # the face stays quiet;
        pass                            # the loop's log is the record

    def _send(self, code: int, body: str,
              content_type: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 (handler API name)
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send(200, json.dumps({
                "status": "ok",
                "node": NODE_ID,
                "last_round_at": LAST_ROUND_AT,
            }), "application/json")
            return
        if path == "/":
            ev, note = _fetch_board()
            self._send(200, _render_board_page(ev, note),
                       "text/html; charset=utf-8")
            return
        self._send(404, "not found\n", "text/plain; charset=utf-8")

    def _reject(self) -> None:
        self._send(405, "method not allowed\n",
                   "text/plain; charset=utf-8")

    do_POST = _reject
    do_PUT = _reject
    do_DELETE = _reject
    do_PATCH = _reject
    do_HEAD = _reject
    do_OPTIONS = _reject


def _face_port() -> int:
    raw = os.environ.get("PORT")
    if raw:
        try:
            return int(raw)
        except ValueError:
            log(f"face: PORT={raw!r} is not a number; using 8080")
    return 8080


def _serve_face() -> None:
    port = _face_port()
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), _FaceHandler)
    except Exception as e:
        log(f"face: failed to start on port {port}: {e}; "
            "the center loop is unaffected")
        return
    log(f"face: serving the board on port {port} "
        "(GET / and GET /health; read-only)")
    try:
        server.serve_forever()
    except Exception as e:
        log(f"face: server stopped: {e}; "
            "the center loop is unaffected")


def start_face() -> None:
    """Start the face thread. Never raises: a face that cannot
    start must not take the center down with it."""
    try:
        threading.Thread(target=_serve_face, name="face",
                         daemon=True).start()
    except Exception as e:
        log(f"face: could not start thread: {e}; "
            "the center loop is unaffected")


def log(msg: str) -> None:
    print(f"[center {datetime.now(timezone.utc).isoformat()}] "
          f"{msg}", flush=True)


def store_clock(conn) -> datetime:
    with conn.cursor() as cur:
        cur.execute("SELECT now() AS t")
        return cur.fetchone()["t"]


def latest_event(conn, kind: str, node_id: str) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT at, payload FROM events WHERE kind=%s "
            "AND node_id=%s ORDER BY id DESC LIMIT 1",
            [kind, node_id])
        row = cur.fetchone()
    if row is None:
        return None
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return {"at": row["at"], "payload": payload}


def events_since(conn, kind: str, since_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, at, node_id, payload FROM events "
            "WHERE kind=%s AND id > %s ORDER BY id",
            [kind, since_id])
        rows = cur.fetchall()
    out = []
    for r in rows:
        p = r["payload"]
        if isinstance(p, str):
            p = json.loads(p)
        out.append({"id": r["id"], "at": r["at"],
                    "node_id": r["node_id"], "payload": p})
    return out


def last_board(conn) -> dict | None:
    ev = latest_event(conn, "center_board", NODE_ID)
    return ev["payload"] if ev else None


def age_s(now: datetime, then: datetime | None) -> float | None:
    if then is None:
        return None
    return round((now - then).total_seconds(), 1)


def check_pairs(payload: dict | None) -> list[dict]:
    if not payload:
        return []
    return [{"name": c.get("surface") or c.get("name"),
             "ok": bool(c.get("ok"))}
            for c in payload.get("checks", [])]


def compute_round(conn, prev_board: dict | None) -> dict:
    now = store_clock(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT node_id, status, last_seen, suite_profile "
            "FROM nodes WHERE suite_profile->>'kind' = 'baby' "
            "ORDER BY node_id")
        babies = cur.fetchall()

    by_project = {}
    for b in babies:
        prof = b["suite_profile"]
        if isinstance(prof, str):
            prof = json.loads(prof)
        by_project[prof.get("project")] = (b, prof)

    findings: list[dict] = []
    prev_rows = {}
    if prev_board:
        prev_rows = {r["node"]: r for r in prev_board["babies"]}
    baseline = prev_board is None

    rows = []
    for b in babies:
        prof = b["suite_profile"]
        if isinstance(prof, str):
            prof = json.loads(prof)
        project = prof.get("project")
        own = project == OWN_PROJECT
        hb_age = age_s(now, b["last_seen"])
        silent = hb_age is None or hb_age > SILENCE_BOUND_S
        report = latest_event(conn, "baby_report", b["node_id"])
        cross = latest_event(conn, "baby_crosscheck", b["node_id"])
        rep_age = age_s(now, report["at"]) if report else None
        row = {
            "node": b["node_id"],
            "project": project,
            "status": b["status"],
            "heartbeat_age_s": hb_age,
            "silence": "red" if silent else "green",
            "voice_settled": VOICE_OF.get(project),
            "target_settled": next(
                (p for p, v in VOICE_OF.items() if v == project),
                None),
            "ring_target_deployed": prof.get("ring_target"),
            "latest_report": None if not report else {
                "at": report["at"].isoformat(),
                "age_s": rep_age,
                "all_ok": report["payload"].get("all_ok"),
                "checks": check_pairs(report["payload"]),
                "deployment": (report["payload"].get("self")
                               or {}).get("RAILWAY_DEPLOYMENT_ID"),
            },
            "own_crosscheck": None if not cross else {
                "at": cross["at"].isoformat(),
                "age_s": age_s(now, cross["at"]),
                "target_project":
                    cross["payload"].get("target_project"),
                "all_ok": cross["payload"].get("all_ok"),
            },
        }
        if own:
            # The exclusion, mechanized: evidence only.
            row["evidence"] = "self-computed"
            row["verdict"] = None
            row["silence_read"] = None
            row["agreement"] = None
        else:
            # --- silence disambiguation ----------------------
            if silent:
                voice_project = VOICE_OF.get(project)
                read = "silence_undisambiguated"
                voice_ev = None
                vb = by_project.get(voice_project)
                if vb is not None:
                    vc = latest_event(conn, "baby_crosscheck",
                                      vb[0]["node_id"])
                    if (vc is not None
                            and vc["payload"].get("target_project")
                            == project
                            and (age_s(now, vc["at"]) or 1e9)
                            <= VOICE_WINDOW_S):
                        voice_ev = {
                            "by": vb[0]["node_id"],
                            "at": vc["at"].isoformat(),
                            "all_ok": vc["payload"].get("all_ok"),
                        }
                        read = ("baby_down"
                                if vc["payload"].get("all_ok")
                                else "project_down_evidence")
                row["silence_read"] = {
                    "class": read, "store_read": "live",
                    "voice": voice_ev}
            else:
                row["silence_read"] = {"class": "speaking"}
            # --- cross-check agreement -----------------------
            voice_project = VOICE_OF.get(project)
            vb = by_project.get(voice_project)
            agreement = {"state": "no_pair",
                         "voice_project": voice_project}
            if vb is None:
                agreement["reason"] = "voice baby not enrolled"
            elif report is None:
                agreement["reason"] = "no report on record"
            else:
                vc = latest_event(conn, "baby_crosscheck",
                                  vb[0]["node_id"])
                if (vc is None
                        or vc["payload"].get("target_project")
                        != project):
                    agreement["reason"] = ("voice has not "
                                           "cross-checked this "
                                           "project")
                elif (rep_age or 1e9) > VOICE_WINDOW_S or \
                        (age_s(now, vc["at"]) or 1e9) > VOICE_WINDOW_S:
                    agreement["reason"] = "pair outside window"
                else:
                    r_ok = bool(report["payload"].get("all_ok"))
                    v_ok = bool(vc["payload"].get("all_ok"))
                    agreement = {
                        "state": ("agree" if r_ok == v_ok
                                  else "disagreement"),
                        "flavor": ("both_ok" if r_ok and v_ok
                                   else "agree_on_unwell"
                                   if not r_ok and not v_ok
                                   else "mixed"),
                        "voice_project": voice_project,
                        "voice_node": vb[0]["node_id"],
                        "report_all_ok": r_ok,
                        "voice_all_ok": v_ok,
                    }
            row["agreement"] = agreement
            # --- findings on transitions (never on baseline) --
            if not baseline:
                prev = prev_rows.get(b["node_id"])
                if prev is not None:
                    if prev["silence"] == "green" and silent:
                        findings.append({
                            "class": "silence_red",
                            "subject_node": b["node_id"],
                            "subject_project": project,
                            "read": row["silence_read"]})
                    if prev["silence"] == "red" and not silent:
                        findings.append({
                            "class": "silence_cleared",
                            "subject_node": b["node_id"],
                            "subject_project": project})
                    pa = (prev.get("agreement") or {}).get("state")
                    na = agreement.get("state")
                    if na == "disagreement" and pa != "disagreement":
                        findings.append({
                            "class": "crosscheck_disagreement",
                            "subject_node": b["node_id"],
                            "subject_project": project,
                            "agreement": agreement})
                    pd = (prev.get("latest_report") or {}).get(
                        "deployment")
                    nd = row["latest_report"]["deployment"] \
                        if row["latest_report"] else None
                    if pd and nd and pd != nd:
                        findings.append({
                            "class": "movement",
                            "subject_node": b["node_id"],
                            "subject_project": project,
                            "surface": "<self deployment>",
                            "before": pd, "after": nd})
                    pc = {c["name"]: c["ok"] for c in
                          (prev.get("latest_report") or {}).get(
                              "checks", [])}
                    nc = {c["name"]: c["ok"] for c in
                          row["latest_report"]["checks"]} \
                        if row["latest_report"] else {}
                    for name, ok in nc.items():
                        if name in pc and pc[name] != ok:
                            findings.append({
                                "class": "movement",
                                "subject_node": b["node_id"],
                                "subject_project": project,
                                "surface": name,
                                "before": pc[name], "after": ok})
        rows.append(row)

    # --- baby-filed movement observed in the window ----------
    since_id = (prev_board or {}).get("movement_cursor", 0)
    movements = events_since(conn, "baby_movement", since_id)
    observed = []
    cursor = since_id
    for m in movements:
        cursor = max(cursor, m["id"])
        subj_node = m["node_id"]
        subj_project = None
        for b in babies:
            if b["node_id"] == subj_node:
                p = b["suite_profile"]
                if isinstance(p, str):
                    p = json.loads(p)
                subj_project = p.get("project")
        observed.append({"event_id": m["id"], "node": subj_node,
                         "project": subj_project,
                         "surface": m["payload"].get("surface"),
                         "before": m["payload"].get("before"),
                         "after": m["payload"].get("after")})
        if not baseline and subj_project != OWN_PROJECT:
            findings.append({
                "class": "movement",
                "subject_node": subj_node,
                "subject_project": subj_project,
                "surface": m["payload"].get("surface"),
                "before": m["payload"].get("before"),
                "after": m["payload"].get("after"),
                "filed_by": "baby (observed by center)"})

    # --- accuracy tallies (evidence, carried in the board) ---
    tallies = {}
    for r in rows:
        agr = r.get("agreement") or {}
        tallies[r["node"]] = {
            "last_pair": agr.get("state"),
            "note": "cumulative accuracy rides the agreement "
                    "record; per-round states are the evidence",
        }

    board = {
        "center": NODE_ID,
        "computed_at": now.isoformat(),
        "store_read": "live (this round is a store read)",
        "baseline": baseline,
        "silence_bound_s": SILENCE_BOUND_S,
        "voice_window_s": VOICE_WINDOW_S,
        "ring_settled": {p: VOICE_OF[p] for p in VOICE_OF},
        "ring_note": "convention: A -> B means A's baby "
                     "cross-checks B; ring_settled below is "
                     "the configured inverse map, voice(P) = "
                     "the project whose baby cross-checks P",
        "babies": rows,
        "movement_observed": observed,
        "movement_cursor": cursor,
        "accuracy": tallies,
        "self_exclusion": f"rows for {OWN_PROJECT} carry "
                          "evidence only, verdict null; no "
                          "verdict-class finding is filed on "
                          "the center's own project or nodes",
    }
    return board, findings


def run_round() -> None:
    conn = store.connect()
    try:
        store.touch_node(conn, NODE_ID)
        prev = last_board(conn)
        board, findings = compute_round(conn, prev)
        store.record_event(conn, "center_board", board, NODE_ID)
        for f in findings:
            store.record_event(conn, "center_finding", f, NODE_ID)
        log(f"round filed: board + {len(findings)} findings; "
            f"babies="
            f"{[(r['node'], r['silence']) for r in board['babies']]}")
    finally:
        conn.close()


def main() -> None:
    global LAST_ROUND_AT
    log(f"starting; node={NODE_ID} compute={COMPUTE_S}s "
        f"touch={TOUCH_S}s silence_bound={SILENCE_BOUND_S}s")
    start_face()  # never raises; a dead face leaves the loop whole
    next_compute, next_touch = 0.0, 0.0
    while True:
        now = time.monotonic()
        if now >= next_touch:
            try:
                conn = store.connect()
                try:
                    store.touch_node(conn, NODE_ID)
                finally:
                    conn.close()
            except Exception as e:  # store dark: the designed
                log(f"touch failed: {e}")  # global read, not a
            next_touch = now + TOUCH_S  # verdict on the center
        if now >= next_compute:
            try:
                run_round()
                LAST_ROUND_AT = datetime.now(
                    timezone.utc).isoformat()
            except Exception as e:
                log(f"round failed (nothing filed): {e}")
            next_compute = now + COMPUTE_S
        time.sleep(5)


if __name__ == "__main__":
    main()
