#!/usr/bin/env python3
"""Death-recording seam for the holoci-death repeat-failure class.

Gen-2 repair (2026-12-22; evidence in the operator's record).
Root cause of the deaths is unchanged from gen 1: VM replacement
deletes the systemd unit from the ephemeral rootfs, and the gen-1
repair (resurrect.sh on a 10-minute cron) cures each death within
minutes. Gen 1's wiring recorded EVERY death in the repeat-failure
registry, so handled deaths re-armed the repair task forever — two
environmental events per ~4h at the observed replacement cadence,
each demanding a full desk peel. That is alarm fatigue on a safety
mechanism, and it is the gen-2 defect.

This helper is the recording seam. Semantics:

- A death the standing repair cures WITHIN the stall bound (1200s,
  the same bound the stall tripwire uses) is written to the
  cured-deaths ledger (cured-deaths.jsonl) and held as a pending
  note (pending-death.json). It enters the registry ONLY if the
  cure is not confirmed — the daemon polling again — within one
  bound after the cure, or the daemon dies again first.
- A death NOT cured within the bound, or whose reinstall FAILED,
  is recorded in the registry immediately, with the same detail
  and event_id form the gen-1 wiring used (holoci-death:<last_poll>),
  so the watch's record of the same death dedupes against it.
  A genuinely uncured death counts exactly as it did before.
- A deliberate pause (HELD) never reaches this helper and records
  nothing, as before.

CLI (one verdict line on stdout):
  cured   --last-poll <iso|unreadable> --now <epoch>
  failed  --last-poll <iso|unreadable> --now <epoch>
  down    --now <epoch>          (a new death was just found)
  tick-ok --now <epoch>          (service active at a resurrect tick)

--root/--note/--state/--ledger/--bound exist for fault-first tests
against a throwaway registry; production calls use the defaults.

— Systems Ops desk · Harbor (Muse)
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
REPAIR_DIR = str(_HERE / "repair")
sys.path.insert(0, REPAIR_DIR)
from repeat_failure import RepeatFailure  # noqa: E402

FAILURE_CLASS = "holoci-death"
DEFAULT_ROOT = REPAIR_DIR
DEFAULT_NOTE = str(_HERE / "pending-death.json")
DEFAULT_STATE = str(_HERE / "state.json")
DEFAULT_LEDGER = str(_HERE / "cured-deaths.jsonl")
DEFAULT_BOUND = 1200  # seconds; the stall tripwire's bound


def parse_iso(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def record(root, last_poll):
    """Record one death in the registry (deduped by event_id).
    Returns 'RECORDED' or 'ALREADY-RECORDED'."""
    event_id = f"{FAILURE_CLASS}:{last_poll}"
    reg_path = Path(root) / "failure-registry.json"
    if reg_path.exists():
        reg = json.loads(reg_path.read_text())
        if any(f.get("event_id") == event_id
               for f in reg.get(FAILURE_CLASS, {}).get("failures", [])):
            return "ALREADY-RECORDED"
    RepeatFailure(root).record(
        FAILURE_CLASS, f"unit missing/inactive, last_poll {last_poll}",
        event_id=event_id)
    return "RECORDED"


def read_note(note_path):
    p = Path(note_path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except Exception:
        return {"last_poll": "unreadable-note", "cured_at": 0}


def write_note(note_path, note):
    p = Path(note_path)
    tmp = p.with_suffix(f".tmp.{__import__('os').getpid()}")
    tmp.write_text(json.dumps(note))
    tmp.replace(p)


def clear_note(note_path):
    Path(note_path).unlink(missing_ok=True)


def append_ledger(ledger_path, entry):
    with open(ledger_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def flush_note(args, reason):
    """Record a standing pending note (its cure never confirmed).
    Returns the verdict string or None when no note stands."""
    note = read_note(args.note)
    if not note:
        return None
    verdict = record(args.root, note["last_poll"])
    append_ledger(args.ledger, {
        "last_poll": note["last_poll"], "cured_at": note.get("cured_at"),
        "outcome": f"recorded-{reason}", "at": args.now})
    clear_note(args.note)
    return f"{verdict} standing-note last_poll={note['last_poll']} ({reason})"


def cmd_cured(args):
    out = []
    if args.last_poll != "unreadable":
        lp = parse_iso(args.last_poll)
        if lp is not None and args.now - lp > args.bound:
            # Not cured within the bound: counts exactly as before.
            flushed = flush_note(args, "superseded")
            if flushed:
                out.append(flushed)
            out.append(f"{record(args.root, args.last_poll)} "
                       f"last_poll={args.last_poll} (over-bound exposure)")
            print("; ".join(out))
            return
    # Cured within the bound (or last_poll unreadable, unprovable):
    # if a previous note still stands, its cure was never confirmed
    # before this new death — record it first.
    note = read_note(args.note)
    if note and note["last_poll"] != args.last_poll:
        flushed = flush_note(args, "died-again-before-confirmation")
        if flushed:
            out.append(flushed)
    lp = parse_iso(args.last_poll)
    write_note(args.note, {
        "last_poll": args.last_poll, "cured_at": args.now,
        "exposure_s": (args.now - lp) if lp is not None else None})
    out.append(f"NOTED last_poll={args.last_poll} (cured within bound; "
               f"registry record deferred to cure confirmation)")
    print("; ".join(out))


def cmd_failed(args):
    out = []
    note = read_note(args.note)
    if note and note["last_poll"] != args.last_poll:
        flushed = flush_note(args, "superseded")
        if flushed:
            out.append(flushed)
    out.append(f"{record(args.root, args.last_poll)} "
               f"last_poll={args.last_poll} (reinstall failed — uncured)")
    print("; ".join(out))


def cmd_down(args):
    flushed = flush_note(args, "died-again-before-confirmation")
    print(flushed if flushed else "NOTHING")


def cmd_tick_ok(args):
    note = read_note(args.note)
    if not note:
        print("NOTHING")
        return
    last_poll = None
    try:
        state = json.loads(Path(args.state).read_text())
        # One entry per gated repo; the cure confirmation reads
        # the (sole) repo's last_poll.
        last_poll = next(iter(state["repos"].values()))["last_poll"]
    except Exception:
        last_poll = None
    lp = parse_iso(last_poll) if last_poll else None
    if lp is not None and lp > note.get("cured_at", 0):
        append_ledger(args.ledger, {
            "last_poll": note["last_poll"], "cured_at": note.get("cured_at"),
            "confirmed_at": args.now, "exposure_s": note.get("exposure_s"),
            "outcome": "cured-within-bound"})
        clear_note(args.note)
        print(f"CONFIRMED-CLEARED last_poll={note['last_poll']} "
              f"(daemon polling again; handled death, ledger only)")
        return
    if args.now - note.get("cured_at", 0) > args.bound:
        verdict = record(args.root, note["last_poll"])
        append_ledger(args.ledger, {
            "last_poll": note["last_poll"], "cured_at": note.get("cured_at"),
            "outcome": "recorded-unconfirmed", "at": args.now})
        clear_note(args.note)
        print(f"{verdict} last_poll={note['last_poll']} "
              f"(cure never confirmed by a fresh poll within bound)")
        return
    print(f"PENDING last_poll={note['last_poll']} (awaiting confirmation)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["cured", "failed", "down", "tick-ok"])
    ap.add_argument("--last-poll", default="unreadable")
    ap.add_argument("--now", type=float, required=True)
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--note", default=DEFAULT_NOTE)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--ledger", default=DEFAULT_LEDGER)
    ap.add_argument("--bound", type=float, default=DEFAULT_BOUND)
    args = ap.parse_args()
    {"cured": cmd_cured, "failed": cmd_failed,
     "down": cmd_down, "tick-ok": cmd_tick_ok}[args.cmd](args)


if __name__ == "__main__":
    main()
