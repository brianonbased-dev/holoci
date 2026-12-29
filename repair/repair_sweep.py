#!/usr/bin/env python3
"""Repair-queue sweep logic (staged; cron agent does the sending).

Reads repeat_failure registry + queue, emits routing actions for
open, unacknowledged tasks. Empty = no actions (silent). Corrupt
registry/ack state fails closed (raises, never guesses empty).
Ack is written by the cron agent only AFTER a successful send, so
a failed send re-offers the task next sweep; an acked task is never
re-sent. Closure lives in repeat_failure.close() — sweep never closes.

Ack identity (review cure re-check): the queue path is reused when a
closed repair re-arms, so an ack keys on the task's fixed
``task_id`` (generation + hash of the opening event_ids, written by
repeat_failure at opening), never on class-to-path alone. Actions
carry ``task_id``/``generation`` and the cron acks with that exact
task_id; a stale task_id is refused, so an ack for a closed
generation can never swallow its successor.

Legacy disposition, stated plainly:
- A legacy ack value (bare path string) has no identity, so it is
  NOT honored as a suppression: the open task is offered once more
  (at worst one duplicate send, never a lost repair), and acking it
  rewrites that class in the new {task, task_id, generation} form.
- A legacy registry entry (open task, no task_id) derives a stable
  identity from class + generation (closed count + 1) + the task
  file's content hash; the file is written once at opening, so the
  identity holds for that generation and differs for the next.
- Anything else malformed (unparseable JSON, non-dict state, ack
  values without a task_id) raises: fail closed, never guessed.
"""
import hashlib
import json
import os
import uuid
from pathlib import Path

# Routing is deployment data, not code (P19): which named
# destination owns a failure class, and the chat id its tasks are
# sent to, are the operator's own — they never ship in the tree.
# The table loads from the JSON file named by HOLOCI_REPAIR_ROUTING
# (shape: {"desks": {name: chat_id, ...},
# "routing": [[prefix, name], ...], "default": name}). With no
# file configured, the example table below applies — generic
# destinations, placeholder ids that reach nobody.
_EXAMPLE_DESKS = {
    "ops": "00000000-0000-0000-0000-000000000000",
    "review": "00000000-0000-0000-0000-000000000001",
}
_EXAMPLE_ROUTING = (
    ("github-", "ops"), ("gate-", "ops"), ("review-", "review"),
)
_EXAMPLE_DEFAULT = "ops"


def _load_routing():
    path = os.environ.get("HOLOCI_REPAIR_ROUTING")
    if not path:
        return _EXAMPLE_DESKS, _EXAMPLE_ROUTING, _EXAMPLE_DEFAULT
    with open(path) as f:
        cfg = json.load(f)  # corrupt -> raises: fail closed
    desks = {str(k): str(v) for k, v in cfg["desks"].items()}
    routing = tuple((str(p), str(d)) for p, d in cfg["routing"])
    default = str(cfg.get("default") or next(iter(desks)))
    return desks, routing, default


DESKS, ROUTING, DEFAULT_DESK = _load_routing()


def route(failure_class):
    # first matching prefix wins; else the configured default
    for prefix, desk in ROUTING:
        if failure_class.startswith(prefix):
            return desk
    return DEFAULT_DESK


def task_identity(failure_class, entry, task):
    """(task_id, generation) for an open task; see module docstring
    for the legacy-registry derivation. The task file must exist."""
    task_id = entry.get("open_task_id")
    generation = entry.get("open_generation")
    if task_id is not None:
        if not isinstance(task_id, str) or not task_id:
            raise ValueError(
                f"corrupt open_task_id for {failure_class}: {task_id!r}")
        return task_id, generation
    generation = len(entry.get("closed", [])) + 1
    digest = hashlib.sha256(json.dumps(
        [failure_class, generation,
         hashlib.sha256(Path(task).read_bytes()).hexdigest()],
        separators=(",", ":")).encode()).hexdigest()
    return f"legacy-g{generation}-{digest}", generation


class Sweep:
    def __init__(self, root):
        self.root = Path(root)
        self.registry = self.root / "failure-registry.json"
        self.ack_path = self.root / "sweep-ack.json"

    def _load(self, p, default):
        if not p.exists():
            return default
        return json.loads(p.read_text())  # corrupt -> raises: fail closed

    def _load_registry(self):
        reg = self._load(self.registry, {})
        if not isinstance(reg, dict):
            raise ValueError("corrupt failure registry: not a dict")
        return reg

    def _load_ack(self):
        ack = self._load(self.ack_path, {})
        if not isinstance(ack, dict):
            raise ValueError("corrupt sweep ack: not a dict")
        for cls, value in ack.items():
            if isinstance(value, str):
                continue            # legacy: re-offered, see docstring
            if (not isinstance(value, dict)
                    or not isinstance(value.get("task_id"), str)
                    or not value["task_id"]
                    or not isinstance(value.get("task"), str)):
                raise ValueError(f"corrupt sweep ack for {cls}: {value!r}")
        return ack

    def actions(self):
        reg = self._load_registry()
        ack = self._load_ack()
        out = []
        for cls, e in sorted(reg.items()):
            if not isinstance(e, dict):
                raise ValueError(f"corrupt registry entry for {cls}")
            task = e.get("open_task")
            if not task:
                continue
            if not Path(task).exists():
                raise FileNotFoundError(f"open task missing: {cls} {task}")
            task_id, generation = task_identity(cls, e, task)
            acked = ack.get(cls)
            if isinstance(acked, dict) and acked["task_id"] == task_id:
                continue            # this generation already sent
            desk = route(cls)
            out.append({"failure_class": cls, "task": task,
                        "task_id": task_id, "generation": generation,
                        "desk": desk, "chat_id": DESKS[desk],
                        "failures": len(e.get("failures", []))})
        return out

    def ack(self, failure_class, task, task_id=None):
        """Ack the CURRENT open generation, after a successful send.

        The cron passes the action's exact ``task_id``; a mismatch is
        a stale ack (the generation closed and re-armed under it) and
        is refused rather than swallowing the successor. Without a
        task_id the current registry identity is used (older callers),
        but the path must still be the open task."""
        task = str(task)
        entry = self._load_registry().get(failure_class)
        if not isinstance(entry, dict) or entry.get("open_task") != task:
            raise ValueError(
                f"ack refused: {task} is not the open task for "
                f"{failure_class}")
        if not Path(task).exists():
            raise FileNotFoundError(f"open task missing: {failure_class} "
                                    f"{task}")
        current_id, generation = task_identity(failure_class, entry, task)
        if task_id is not None and task_id != current_id:
            raise ValueError(
                f"stale ack refused for {failure_class}: acked "
                f"{task_id}, open generation is {current_id}")
        ack = self._load_ack()
        ack[failure_class] = {"task": task, "task_id": current_id,
                              "generation": generation}
        tmp = self.ack_path.with_name(
            f".sweep-ack.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(ack, indent=1, sort_keys=True))
        tmp.replace(self.ack_path)
        return ack[failure_class]


if __name__ == "__main__":
    import sys
    # P18: the default sweep root is this module's own directory
    # (the repair directory), never a home-directory layout.
    s = Sweep(sys.argv[1] if len(sys.argv) > 1
              else Path(__file__).resolve().parent)
    print(json.dumps(s.actions(), indent=1))
