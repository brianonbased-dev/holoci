#!/usr/bin/env python3
"""HoloCI phone watcher: a mesh node for a device that moves, sleeps
and can be lost.

It reuses the baby node's check code (baby/baby.py) and its event
shapes, so the center reads it unchanged. It says "I'm alive", files a
small report on itself, and cross-checks one project from outside. It
claims no work, runs no suites, holds no GitHub credential, signs
nothing and posts nothing.

Three rules a server-side baby doesn't need:

  1. Own-network doubt. The center reads a failed cross-check as
     evidence against the project. So a failure is filed only if a
     control address answers both before and after a second try.
     Otherwise nothing is filed.
  2. Sleep guard. The store stamps an event when it arrives, so a
     result held through a sleep would look new. Each round starts
     with the STORE's clock and the store refuses a round that took
     too long. The phone also drops such a round itself.
  3. Nothing is queued. A round that can't be filed is dropped.

Its login can call two functions and nothing else (phone_role.sql).
Payloads are built from a short list of fields. No address, network
name or location is among them, and errors are filed by type only.

Config is environment only:
  HOLOCI_MESH_DSN      this node's own login
  PHONE_RING_TARGET    {"project": "...", "checks": [...]}
  PHONE_SELF_CHECKS    [...] what this node reports about itself
  PHONE_CONTROL_URLS   [...] https addresses on other hosting than the
                       target; any one answering counts as online
Check kinds: http and tcp, in the baby's own shape.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "baby"))
import baby  # noqa: E402
import store  # noqa: E402

HEARTBEAT_S = 120
REPORT_S = 300
CROSS_OFFSET_S = 150
RETRY_PAUSE_S = 5
MAX_ROUND_S = 120  # phone_role.sql holds the same bound
KINDS = ("http", "tcp")
FIELDS = ("surface", "kind", "reach", "ok", "status", "ms")


def log(msg: str) -> None:
    print(f"[phone-watcher] {msg}", flush=True)


def awake_clock() -> float:
    """Seconds since boot, counting time asleep. Linux and Android's
    ordinary monotonic clock stops while the device sleeps."""
    boot = getattr(time, "CLOCK_BOOTTIME", None)
    return time.clock_gettime(boot) if boot is not None else time.monotonic()


def public_facts(result: dict) -> dict:
    out = {k: result[k] for k in FIELDS if k in result}
    if result.get("error"):
        out["error"] = str(result["error"]).split(":", 1)[0][:60]
    return out


class Watcher:
    def __init__(self, target, self_checks, controls,
                 clock=awake_clock, sleep=time.sleep, check=baby.run_check):
        for chk in [*target["checks"], *self_checks]:
            if chk["kind"] not in KINDS:
                raise ValueError(f"check kind not allowed: {chk['kind']}")
        if not target["checks"] or not self_checks or not controls:
            raise ValueError("target checks, self checks and a control "
                             "address are all required")
        self.target, self.self_checks = target, self_checks
        self.controls = controls
        self.clock, self.sleep, self.check = clock, sleep, check

    # ---- the only two things it can say to the store

    def _call(self, sql, args=()):
        """One store act. None means it did not land; it is never retried."""
        try:
            conn = store.connect()
            try:
                return next(iter(conn.execute(sql, args).fetchone().values()))
            finally:
                conn.close()
        except Exception as e:  # type only: messages can name hosts
            log(f"store act did not land: {type(e).__name__}")
            return None

    def heartbeat(self):
        """Returns the store's own clock, or None."""
        return self._call("SELECT public.phone_heartbeat()")

    def _file(self, kind, started, payload):
        return self._call(
            "SELECT public.phone_file_report(%s, %s, %s::jsonb)",
            [kind, started, json.dumps(payload)])

    # ---- one round

    def online(self) -> bool:
        return any(self.check({"kind": "http", "name": "control",
                               "url": u})["ok"] for u in self.controls)

    def look(self, checks):
        """Results, or None when this phone can't judge."""
        results = [self.check(c) for c in checks]
        if all(r["ok"] for r in results):
            return results
        self.sleep(RETRY_PAUSE_S)
        if not self.online():
            return None
        results = [r if r["ok"] else self.check(c)
                   for c, r in zip(checks, results)]
        if all(r["ok"] for r in results) or self.online():
            return results
        return None

    def round(self, kind, checks, project=None) -> str:
        began = self.clock()
        started = self.heartbeat()
        if started is None:
            return self._done(kind, "no store")
        results = self.look(checks)
        if results is None:
            return self._done(kind, "own network in doubt")
        if self.clock() - began > MAX_ROUND_S:
            return self._done(kind, "round too old")
        payload = {"checks": [public_facts(r) for r in results],
                   "all_ok": all(r["ok"] for r in results)}
        if project:
            payload["target_project"] = project
        if self._file(kind, started, payload) is None:
            return self._done(kind, "not filed")
        return self._done(kind, f"filed all_ok={payload['all_ok']}")

    @staticmethod
    def _done(kind, outcome):
        log(f"{kind}: {outcome}")
        return outcome

    def report(self):
        return self.round("baby_report", self.self_checks)

    def crosscheck(self):
        return self.round("baby_crosscheck", self.target["checks"],
                          self.target["project"])

    def run(self, ticks=None):
        t0 = self.clock()
        due = [[t0, HEARTBEAT_S, self.heartbeat],
               [t0, REPORT_S, self.report],
               [t0 + CROSS_OFFSET_S, REPORT_S, self.crosscheck]]
        while ticks is None or ticks > 0:
            for job in due:
                if self.clock() >= job[0]:
                    job[0] = self.clock() + job[1]
                    try:
                        job[2]()
                    except Exception as e:  # stay alive, say what broke
                        log(f"round broke: {type(e).__name__}")
            self.sleep(5)
            if ticks is not None:
                ticks -= 1


def main() -> None:
    w = Watcher(json.loads(os.environ["PHONE_RING_TARGET"]),
                json.loads(os.environ["PHONE_SELF_CHECKS"]),
                json.loads(os.environ["PHONE_CONTROL_URLS"]))
    os.environ["HOLOCI_MESH_DSN"]  # fail at the start, not every round
    log("starting")
    w.run()


if __name__ == "__main__":
    main()
