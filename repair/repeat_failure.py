#!/usr/bin/env python3
"""Repeat-failure mechanism (the operator's ruling, 2026-12-13).

The second same-class failure of house machinery automatically opens
a root-cause peel + reversible repair task. Pausing, restarting,
waiting for reset, or recording the symptom again NEVER closes it:
closure requires checkable evidence (existing files, hash-verified)
for repair + ledger + tripwire + fault-first proof.

Registry is interprocess-safe (review amendment): flock across
reload-modify-atomic-save, event dedupe by event_id (or exact
at+detail fingerprint), closed tasks archived out of the queue.
Every opened task carries a fixed identity (review cure re-check):
generation (closed count + 1) plus a hash of class, generation,
and the event_ids that opened it. The queue path is reused across
generations, so the path alone is never an identity — sweep acks
key on task_id, or a re-armed repair would never be re-offered.

What this code can do in this runtime: count failures by class,
write the repair task exactly once, fire pre-limit tripwires (wired
into gh_broker's call path), and refuse false closure. What it
cannot do alone: spawn an agent. A cron/hook that sweeps the queue
and hands tasks to an operator is the scheduler wiring still owed —
named honestly in REPORT.md, not pretended here.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
# Canonical layout: gh_broker lives in ../broker (staged: same dir).
sys.path.insert(0, str(Path(__file__).parent.parent / "broker"))
from gh_broker import IntegrityError, evaluate_tripwire, parse_ledger

CLOSURE_REQUIRES = ("root_cause", "repair", "ledger",
                    "tripwire", "fault_first_proof")
NON_CLOSURES = ("paused", "restarted", "reset", "recorded", "lifted")


def checkable_evidence(name, ref):
    """Evidence is a file that exists and hashes to the claimed
    sha256 — never a truthy string. ``ref`` = {"path", "sha256"}."""
    if not isinstance(ref, dict) or set(ref) < {"path", "sha256"}:
        raise ValueError(f"evidence {name} must be {{path, sha256}}, "
                         f"got {type(ref).__name__}")
    p = Path(ref["path"]).expanduser()
    if not p.is_file():
        raise ValueError(f"evidence {name} file missing: {p}")
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    if digest != ref["sha256"]:
        raise ValueError(f"evidence {name} hash mismatch for {p}")
    return {"path": str(p), "sha256": digest}


class RepeatFailure:
    def __init__(self, root, clock=time.time):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        self.queue = self.root / "repair-queue"; self.queue.mkdir(exist_ok=True)
        self.closed_dir = self.root / "closed-repairs"
        self.closed_dir.mkdir(exist_ok=True)
        self.registry_path = self.root / "failure-registry.json"
        self.lock_path = self.root / "failure-registry.lock"
        self.clock = clock
        self.reg = {}

    @contextlib.contextmanager
    def _locked(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            # Reload under the lock: another process may have written.
            self.reg = (json.loads(self.registry_path.read_text())
                        if self.registry_path.exists() else {})
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _save(self):
        tmp = self.root / f".registry.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(self.reg, indent=1, sort_keys=True))
        with tmp.open("r+") as f:
            os.fsync(f.fileno())
        tmp.replace(self.registry_path)   # atomic

    def record(self, failure_class, detail, at=None, event_id=None):
        """Returns task path when this is the 2nd+ same-class failure
        and no open repair exists; else None. The same event recorded
        twice (same event_id, or same at+detail) counts once."""
        at = self.clock() if at is None else at
        event_id = event_id or hashlib.sha256(
            f"{failure_class}\0{at}\0{detail}".encode()).hexdigest()
        with self._locked():
            e = self.reg.setdefault(failure_class,
                                    {"failures": [], "open_task": None,
                                     "open_task_id": None,
                                     "open_generation": None,
                                     "closed": []})
            e.setdefault("open_task_id", None)      # legacy entries
            e.setdefault("open_generation", None)
            if any(f.get("event_id") == event_id for f in e["failures"]):
                return None                      # duplicate event
            e["failures"].append({"at": at, "detail": detail,
                                  "event_id": event_id})
            task = None
            if len(e["failures"]) >= 2 and not e["open_task"]:
                p = self.queue / f"repair-{failure_class}.md"
                # Identity is fixed HERE, at opening: later failures in
                # the same generation must not change it, and the next
                # generation at this same path must never reuse it.
                generation = len(e["closed"]) + 1
                digest = hashlib.sha256(json.dumps(
                    [failure_class, generation,
                     [f.get("event_id") for f in e["failures"]]],
                    separators=(",", ":")).encode()).hexdigest()
                task_id = f"g{generation}-{digest}"
                p.write_text(
                    f"# Root-cause repair: {failure_class}\n\n"
                    f"Task identity: {task_id} (generation {generation})\n\n"
                    f"Opened automatically at failure #{len(e['failures'])} "
                    f"(the repeat-failure rule: a second failure of the "
                    f"same class opens a root-cause repair).\n\n"
                    + "\n".join(f"- {f['at']}: {f['detail']}"
                                for f in e["failures"])
                    + "\n\nOwed: onion peel, reversible in-scope repair, "
                      "call/cost ledger, pre-limit tripwire, fault-first "
                      "proof. Pause/restart/reset does not close this.\n"
                      "— Systems Ops desk · Harbor (Muse)\n")
                e["open_task"] = str(p)
                e["open_task_id"] = task_id
                e["open_generation"] = generation
                task = p
            self._save()
            return task

    def close(self, failure_class, evidence: dict):
        with self._locked():
            e = self.reg[failure_class]
            missing = [k for k in CLOSURE_REQUIRES if k not in evidence]
            if missing:
                raise ValueError(
                    "pause/restart/reset/recorded is not closure; "
                    f"missing {missing}")
            verified = {k: checkable_evidence(k, evidence[k])
                        for k in CLOSURE_REQUIRES}
            archived = None
            if e["open_task"] and Path(e["open_task"]).exists():
                archived = self.closed_dir / (
                    f"{Path(e['open_task']).stem}-"
                    f"{int(self.clock())}-{uuid.uuid4().hex[:8]}.md")
                Path(e["open_task"]).replace(archived)  # out of queue
            e["closed"].append({"at": self.clock(), "evidence": verified,
                                "task_id": e.get("open_task_id"),
                                "generation": e.get("open_generation"),
                                "archived_task": str(archived)
                                if archived else None})
            e["failures"], e["open_task"] = [], None
            e["open_task_id"] = e["open_generation"] = None
            self._save()


def tripwire(ledger_path, now, hourly_budget=3000,
             burst_per_minute=120, warn_fraction=0.6):
    """Same evaluation the broker runs on every call; malformed
    ledger lines fail closed (IntegrityError), never skipped."""
    p = Path(ledger_path)
    if not p.exists():
        return None
    return evaluate_tripwire(parse_ledger(p.read_text()), now,
                             hourly_budget, burst_per_minute, warn_fraction)
