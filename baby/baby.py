#!/usr/bin/env python3
"""HoloCI baby node — a project's own senses (BABY-NODES-DESIGN.md).

One small process, co-located in a Railway project as an additive
service. It heartbeats its life into the mesh store
(store.touch_node, every HEARTBEAT_S), checks what its own project
actually serves (every REPORT_S) and files the round as a
`baby_report` event — a FIRSTHAND REPORT (§2 i): evidence, never
agreement, never a gate input — and cross-checks the next project
in the ring from outside (every REPORT_S, offset), filed as
`baby_crosscheck`. It claims no work, runs no suites, holds no
GitHub credential of any scope, and posts nothing anywhere.

Config is environment only: HOLOCI_MESH_DSN (its own role's
credential, from its service's sealed variables), BABY_NODE_ID,
BABY_CHECKS (JSON: this baby's check list), BABY_RING_TARGET
(JSON: the next project's checks). Check kinds:

  http        GET a URL; ok = HTTP 200 (and JSON keys if asked)
  reader_ages a reader service's /health shape: per-asset age_s
              against a freshness bound
  dns         resolve a private-network name from inside
              (reachability fact; no port is guessed)
  tcp         open a TCP connection to host:port (a public face
              that is not HTTP — e.g. the store's proxy)

A check may carry "watch": true — the tripwire leg (the airdrop
baby, BABY-NODES-DESIGN.md §10). Each round's watched state is
carried verbatim in the report as `watch_states`; a watched
surface whose state string changes between rounds (or the
baby's own deployment id changing) files a separate
`baby_movement` event the round it is seen. The first round
establishes the baseline and files no movement.

Every store act is the protocol's own (store.connect /
touch_node / record_event), over the baby's OWN connection.
Failures are logged to stdout and retried next cycle; the loop
never exits on a store or surface error — a dead baby is a
silence finding (§2 iii), and this process does not choose it.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402

HEARTBEAT_S = 120
REPORT_S = 300
CROSS_OFFSET_S = 150

NODE_ID = os.environ.get("BABY_NODE_ID", "baby-1")
CHECKS = json.loads(os.environ.get("BABY_CHECKS", "[]"))
RING = json.loads(os.environ.get("BABY_RING_TARGET", "null"))


def log(msg: str) -> None:
    print(f"[baby {NODE_ID}] {msg}", flush=True)


def http_get(url: str, timeout: float = 12.0):
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "holoci-baby/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(65536)
            return {"ok": resp.status == 200, "status": resp.status,
                    "ms": round((time.monotonic() - t0) * 1000),
                    "body": body}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code,
                "ms": round((time.monotonic() - t0) * 1000), "body": b""}
    except Exception as e:  # DNS, timeout, reset — the fact is the finding
        return {"ok": False, "status": None,
                "ms": round((time.monotonic() - t0) * 1000),
                "error": f"{type(e).__name__}: {e}"[:200], "body": b""}


def run_check(chk: dict) -> dict:
    kind = chk["kind"]
    out = {"surface": chk["name"], "kind": kind, "reach": chk.get("reach", "?")}
    if kind == "tcp":
        t0 = time.monotonic()
        try:
            with socket.create_connection(
                    (chk["host"], int(chk["port"])), timeout=10):
                out.update(ok=True,
                           ms=round((time.monotonic() - t0) * 1000))
        except Exception as e:
            out.update(ok=False,
                       ms=round((time.monotonic() - t0) * 1000),
                       error=f"{type(e).__name__}: {e}"[:200])
        return out
    if kind == "dns":
        try:
            infos = socket.getaddrinfo(chk["host"], None)
            out.update(ok=True, resolved=sorted({i[4][0] for i in infos}))
        except Exception as e:
            out.update(ok=False, error=f"{type(e).__name__}: {e}"[:200])
        return out
    r = http_get(chk["url"])
    out.update(ok=r["ok"], status=r["status"], ms=r["ms"])
    if "error" in r:
        out["error"] = r["error"]
    if r["body"]:
        try:
            doc = json.loads(r["body"])
        except Exception:
            doc = None
        if isinstance(doc, dict):
            detail = {}
            for key in chk.get("pick", []):
                if key in doc:
                    detail[key] = doc[key]
            if detail:
                out["detail"] = detail
            if kind == "reader_ages":
                bound = float(chk.get("fresh_bound_s", 120))
                ages = {}
                stale = []
                for asset, facts in (doc.get("assets") or {}).items():
                    age = facts.get("age_s")
                    ages[asset] = age
                    if age is None or age > bound:
                        stale.append(asset)
                out["ages_s"] = ages
                out["fresh_bound_s"] = bound
                if stale:
                    out["ok"] = False
                    out["stale_assets"] = stale
    return out


def self_facts() -> dict:
    keys = ("RAILWAY_DEPLOYMENT_ID", "RAILWAY_SERVICE_NAME",
            "RAILWAY_PROJECT_NAME", "RAILWAY_ENVIRONMENT_NAME",
            "RAILWAY_GIT_COMMIT_SHA", "RAILWAY_GIT_BRANCH")
    return {k: os.environ[k] for k in keys if os.environ.get(k)}


def store_act(fn) -> bool:
    try:
        conn = store.connect()
        try:
            fn(conn)
        finally:
            conn.close()
        return True
    except Exception as e:
        log(f"store act failed: {type(e).__name__}: {e}"[:240])
        return False


def heartbeat() -> None:
    if store_act(lambda c: store.touch_node(c, NODE_ID)):
        log("heartbeat landed")


_watch_prev: dict = {}
_round = 0


def _state_of(chk: dict, res: dict) -> str:
    if chk["kind"] == "dns":
        if res.get("ok"):
            return "resolves:" + ",".join(res.get("resolved", []))
        return "unresolved"
    if chk["kind"] == "tcp":
        return "tcp-open" if res.get("ok") else "tcp-closed"
    return f"status={res.get('status')},ok={res.get('ok')}"


def report(kind: str, checks: list, target_project: str | None) -> None:
    global _round
    results = [run_check(c) for c in checks]
    payload = {"node": NODE_ID, "self": self_facts(), "checks": results,
               "all_ok": all(r["ok"] for r in results)}
    if target_project:
        payload["target_project"] = target_project
    if kind == "baby_report":
        _round += 1
        payload["round"] = _round
        watched = {c["name"]: _state_of(c, r)
                   for c, r in zip(checks, results) if c.get("watch")}
        own_dep = payload["self"].get("RAILWAY_DEPLOYMENT_ID")
        if own_dep:
            watched["<self deployment>"] = own_dep
        if watched:
            payload["watch_states"] = watched
            payload["watch_baseline"] = _round == 1
            for surface, state in watched.items():
                before = _watch_prev.get(surface)
                if before is not None and before != state:
                    mv = {"node": NODE_ID, "surface": surface,
                          "before": before, "after": state,
                          "self": payload["self"]}
                    if store_act(lambda c: store.record_event(
                            c, "baby_movement", mv, NODE_ID)):
                        log(f"baby_movement filed: {surface}: "
                            f"{before} -> {state}")
            _watch_prev.update(watched)
    if store_act(lambda c: store.record_event(c, kind, payload, NODE_ID)):
        log(f"{kind} filed: all_ok={payload['all_ok']} "
            f"({sum(r['ok'] for r in results)}/{len(results)} surfaces ok)")


def main() -> None:
    log(f"starting; checks={len(CHECKS)} ring={'yes' if RING else 'no'}")
    next_hb, next_rep, next_cross = 0.0, 0.0, CROSS_OFFSET_S
    while True:
        now = time.monotonic()
        if now >= next_hb:
            heartbeat()
            next_hb = now + HEARTBEAT_S
        if now >= next_rep:
            report("baby_report", CHECKS, None)
            next_rep = now + REPORT_S
        if RING and now >= next_cross:
            report("baby_crosscheck", RING["checks"], RING["project"])
            next_cross = now + REPORT_S
        time.sleep(5)


if __name__ == "__main__":
    main()
