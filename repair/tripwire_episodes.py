#!/usr/bin/env python3
"""Tripwire episode scanner for the repair-queue sweep.

Gen-2 peel (the operator's record, open question 2):
the sweep keyed registry failures on tripwire-alert.json alone —
the file holds only the latest state, so two tripwire EPISODES
inside one sweep interval collapsed into one recorded failure.
This scanner counts NEW `kind: "tripwire"` records in the broker
ledger instead and segments them into episodes.

An episode is a maximal run of tripwire records whose consecutive
gaps are <= GAP_SECONDS. GAP = 600s was calibrated against the
operator's call ledger: measured intra-episode gaps (bounded by
the broker's alert dedupe cadence) sit far below it, and the
smallest measured inter-episode gap sits far above it, so the
constant separates the two with margin on both sides.

State (tripwire-state.json, owned by the sweep):
  last_alert_at          legacy field, preserved as-is.
  last_record_at         newest tripwire record accounted for.
  open_episode_last_at   last record of the most recent episode;
                         a new record within GAP of it CONTINUES
                         that episode (already reported) instead
                         of opening a new one.
A legacy state carrying only last_alert_at seeds both cursors
from it: on the real record that value is the final record of the
last reported episode, so the seed is exact, not approximate.

Read-only: this script never writes state and never records
failures. The sweep messages + records per episode, then writes
each episode's `state_after` (or the final `new_state` when only
continuations were seen). Registry recording dedupes by event_id
(repeat_failure.record), so a re-offered episode cannot
double-count.

CLI: tripwire_episodes.py [--ledger PATH] [--state PATH]
     tripwire_episodes.py --selftest
"""
import json
import sys
from pathlib import Path

GAP_SECONDS = 600.0
DEFAULT_LEDGER = Path(__file__).parent.parent / "broker" / "call-ledger.jsonl"
DEFAULT_STATE = Path(__file__).parent / "tripwire-state.json"


def seed_state(state):
    """Fill the cursor fields from a (possibly legacy) state dict."""
    s = dict(state or {})
    legacy = s.get("last_alert_at")
    if s.get("last_record_at") is None and legacy is not None:
        s["last_record_at"] = legacy
    if s.get("open_episode_last_at") is None and legacy is not None:
        s["open_episode_last_at"] = legacy
    s.setdefault("last_record_at", 0.0)
    s.setdefault("open_episode_last_at", None)
    return s


def scan(records, state):
    """records: iterable of ledger rows (any kind). Returns
    (episodes, new_state). Each episode carries `state_after` —
    the state the sweep persists once that episode is handled."""
    s = seed_state(state)
    cursor = float(s["last_record_at"])
    open_last = s["open_episode_last_at"]
    open_last = None if open_last is None else float(open_last)
    fresh = sorted(
        (r for r in records
         if r.get("kind") == "tripwire" and float(r["at"]) > cursor),
        key=lambda r: float(r["at"]))
    episodes = []
    current = None  # episode being accumulated (list of records)

    def close_current():
        nonlocal current, open_last
        if current:
            last = current[-1]
            open_last = float(last["at"])
            ep = {
                "first_at": float(current[0]["at"]),
                "last_at": float(last["at"]),
                "records": len(current),
                "reasons": last.get("reasons", []),
                "last_hour": last.get("last_hour"),
                "projected_hour": last.get("projected_hour"),
                "last_minute": last.get("last_minute"),
            }
            ep["state_after"] = {
                "last_alert_at": s.get("last_alert_at"),
                "last_record_at": float(last["at"]),
                "open_episode_last_at": float(last["at"]),
            }
            episodes.append(ep)
            current = None

    for r in fresh:
        at = float(r["at"])
        if current is not None:
            if at - float(current[-1]["at"]) <= GAP_SECONDS:
                current.append(r)
                continue
            close_current()
        # No open accumulation: continuation or a new episode.
        if open_last is not None and at - open_last <= GAP_SECONDS:
            open_last = at  # continues the already-reported episode
            continue
        current = [r]
    close_current()
    new_state = {
        "last_alert_at": s.get("last_alert_at"),
        "last_record_at": max([cursor] + [float(r["at"]) for r in fresh]),
        "open_episode_last_at": open_last,
    }
    return episodes, new_state


def main(argv):
    if "--selftest" in argv:
        return selftest()
    ledger = DEFAULT_LEDGER
    state_path = DEFAULT_STATE
    if "--ledger" in argv:
        ledger = Path(argv[argv.index("--ledger") + 1])
    if "--state" in argv:
        state_path = Path(argv[argv.index("--state") + 1])
    state = (json.loads(state_path.read_text())
             if state_path.exists() else {})
    records = []
    with open(ledger) as f:
        for ln in f:
            ln = ln.strip()
            if ln:
                records.append(json.loads(ln))
    episodes, new_state = scan(records, state)
    print(json.dumps({"episodes": episodes, "new_state": new_state}))
    return 0


def _rec(at, reasons=None):
    return {"kind": "tripwire", "at": float(at), "fire": True,
            "last_minute": 10, "projected_hour": 2000,
            "reasons": reasons or ["planted"]}


def selftest():
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name)
        ok = ok and cond

    t = 1_800_000_000.0
    # 1. Two planted episodes inside one interval -> two episodes.
    rows = [_rec(t), _rec(t + 90), _rec(t + 210),
            _rec(t + 2010), _rec(t + 2130)]
    eps, ns = scan(rows, {})
    check("two episodes in one interval -> 2", len(eps) == 2)
    check("episode spans right",
          eps[0]["records"] == 3 and eps[0]["last_at"] == t + 210
          and eps[1]["records"] == 2 and eps[1]["first_at"] == t + 2010)
    check("cursor advances past both", ns["last_record_at"] == t + 2130)
    # 2. One dense episode -> one.
    rows = [_rec(t + 61 * i) for i in range(5)]
    eps, _ = scan(rows, {})
    check("one dense episode -> 1", len(eps) == 1 and eps[0]["records"] == 5)
    # 3. No new records -> none, state stable.
    eps, ns = scan(rows, {"last_record_at": t + 244,
                          "open_episode_last_at": t + 244})
    check("no new records -> 0", eps == [] and ns["last_record_at"] == t + 244)
    # 4. Continuation of an already-reported episode -> no new episode.
    eps, ns = scan([_rec(t + 330), _rec(t + 450)],
                   {"last_record_at": t + 210,
                    "open_episode_last_at": t + 210})
    check("continuation -> 0 new, cursor advances",
          eps == [] and ns["last_record_at"] == t + 450
          and ns["open_episode_last_at"] == t + 450)
    # 5/6. Legacy seeding, on a synthetic two-episode ledger
    # (public adaptation A2: the original checks read the
    # operator's live ledger and asserted its measured episode
    # stamps; the same seeding behavior is proven here on
    # in-file fixtures, so the selftest runs on any box).
    t1 = t + 10_000
    two = ([_rec(t + 60 * i) for i in range(3)]
           + [_rec(t1 + 60 * i) for i in range(4)])
    # 5. Legacy state at episode 2's end -> 0 new episodes.
    eps, _ = scan(two, {"last_alert_at": t1 + 180})
    check("legacy seed at ep-2 end -> 0 new episodes", eps == [])
    # 6. Legacy state at episode 1's end -> exactly episode 2.
    eps, _ = scan(two, {"last_alert_at": t + 120})
    check("legacy seed at ep-1 end -> exactly 1 episode (4 records)",
          len(eps) == 1 and eps[0]["records"] == 4
          and eps[0]["last_at"] == t1 + 180)
    print("ALL PROVEN" if ok else "SELFTEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
