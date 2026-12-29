#!/usr/bin/env python3
"""Approach-tier consumer for the repair-queue sweep.

Gen 2 built the approach leg (gh_broker.evaluate_approach): a
pre-limit warning that fires ~10 minutes before the tripwire,
writes tripwire-approach.json, and ledgers a kind "approach"
record. Gen 3's peel found its first firing (2026-12-28, a
10m22s lead over the fire) was read by NO standing job — the
warning existed, addressed to nobody. This module is the
consumer the gen-2 design named ("the same sweep/registry path
as the fire alert") and the gen-3 repair builds: the
repair-queue sweep runs it beside tripwire_episodes.py, and
for each warning it emits, messages the operator.

Warning-tier BY CONSTRUCTION: an approach is not a
repeat-failure failure (gen-2 design SS3), and this module has
no path to the registry — it imports no registry code, opens
no registry file, and its output type is a message line, never
a task. It reads only local files: the broker ledger (for
approach episodes and the hour's shape), and budget-state.json
through the broker's own read_budget_state (absent, unparseable,
or stale state is UNKNOWN, and unknown warns nothing — the
fail-closed reading gen 2 established). Zero GitHub calls.

Episode accounting mirrors tripwire_episodes.py: approach
records segment at a 600s gap; the sweep-owned state
(approach-watch-state.json) carries warned_episode_last_at,
the last record of the most recent warned episode. A record
inside the warned episode is a continuation (silent, the
cursor advances); a later episode warns again. The sweep
persists a warning's state_after only AFTER its message
succeeds, so a failed send re-offers the warning next sweep.

Shape accounting (peel option F, folded into the warning, gen-3
design SS2): the hour the approach evaluated is classified
from its call rows — one pid (or one NAMED caller; the
aggregate "unattributed" is not a source) at >= 60% is a
single-source pacing event, and the line says one job pacing
itself is the fix; anything else is a stacked window and keeps
the heavier wording. The label changes no path — the fire leg,
the episode scanner, and the registry are untouched — and the
warning carries the budget state's headroom figures so the
hour's true size rides beside the label.

CLI: approach_watch.py [--ledger PATH] [--state PATH]
     [--broker-root PATH] [--now EPOCH]
Prints {"warnings": [...], "new_state": {...}}. Read-only: it
never writes state; the sweep writes what it returns.
"""
import json
import sys
import time
from pathlib import Path

GAP_SECONDS = 600.0
DOMINANCE = 0.6               # one source >= 60% of the hour
DEFAULT_LEDGER = Path(__file__).parent.parent / "broker" / "call-ledger.jsonl"
DEFAULT_STATE = Path(__file__).parent / "approach-watch-state.json"
DEFAULT_BROKER_ROOT = Path(__file__).parent.parent / "broker"


def _broker(broker_root):
    if str(broker_root) not in sys.path:
        sys.path.insert(0, str(broker_root))
    import gh_broker
    return gh_broker


def seed_state(state):
    """Fill the cursor from a (possibly legacy/empty) state dict."""
    s = dict(state or {})
    cur = s.get("warned_episode_last_at")
    if cur is None:
        cur = s.get("last_warned_approach_at")
    s["warned_episode_last_at"] = (
        None if cur is None else float(cur))
    return s


def _segment(records, gap=GAP_SECONDS):
    """Maximal runs of records whose consecutive gaps are <= gap."""
    eps, cur = [], []
    for r in records:
        if cur and float(r["at"]) - float(cur[-1]["at"]) > gap:
            eps.append(cur)
            cur = []
        cur.append(r)
    if cur:
        eps.append(cur)
    return eps


def hour_shape(records, end):
    """Composition of the trailing hour ending at ``end``: total
    calls, the top pid's share, the top NAMED caller's share
    (caller-less rows aggregate as "unattributed", which is not
    a source and never counts toward dominance)."""
    calls = [r for r in records if r.get("kind") == "call"
             and end - 3600 < float(r["at"]) <= end]
    total = len(calls)
    by_pid, by_caller = {}, {}
    for r in calls:
        by_pid[r.get("pid")] = by_pid.get(r.get("pid"), 0) + 1
        c = r.get("caller") or "unattributed"
        by_caller[c] = by_caller.get(c, 0) + 1
    top_pid, top_pid_n = (None, 0)
    if by_pid:
        top_pid, top_pid_n = max(by_pid.items(),
                                 key=lambda kv: (kv[1], str(kv[0])))
    named = {c: n for c, n in by_caller.items()
             if c != "unattributed"}
    top_caller, top_caller_n = (None, 0)
    if named:
        top_caller, top_caller_n = max(
            named.items(), key=lambda kv: (kv[1], kv[0]))
    share = (lambda n: (n / total) if total else 0.0)
    single = bool(total) and (
        share(top_pid_n) >= DOMINANCE
        or share(top_caller_n) >= DOMINANCE)
    return {"hour_calls": total, "top_pid": top_pid,
            "top_pid_calls": top_pid_n,
            "top_pid_share": share(top_pid_n),
            "top_caller": top_caller,
            "top_caller_calls": top_caller_n,
            "top_caller_share": share(top_caller_n),
            "shape": "single-source" if single else "stacked"}


def _fmt_time(epoch):
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(
            epoch, ZoneInfo("America/Phoenix")).strftime("%H:%M MST")
    except Exception:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(
            epoch, timezone.utc).strftime("%H:%MZ")


def _line(w):
    reasons = "; ".join(w["reasons"])
    callers = ", ".join(f"{c['caller']} {c['calls']}"
                        for c in w["top_callers"]) or "none recorded"
    head = (f"GitHub budget approach — the hour is filling before "
            f"any fire: {reasons}. Trailing hour "
            f"{w['trailing_60']} calls, projected "
            f"{w['projected_hour']}/hr of the 3,000 house budget; "
            f"headroom ci {w['headroom'].get('ci')} / merge "
            f"{w['headroom'].get('merge')} / watcher "
            f"{w['headroom'].get('watcher')}.")
    if w["shape"] == "single-source":
        d = w["shape_detail"]
        src = (f"pid {d['top_pid']}" if d["top_pid"] is not None
               else f"caller {d['top_caller']}")
        pct = max(d["top_pid_share"], d["top_caller_share"])
        shape = (f" Shape: single-source pacing event — {src} "
                 f"made {pct:.0%} of the hour's "
                 f"{d['hour_calls']} calls; one job pacing "
                 f"itself is the fix, not a repair.")
    else:
        d = w["shape_detail"]
        shape = (f" Shape: stacked window — no single source "
                 f"over {DOMINANCE:.0%} (top pid {d['top_pid']} "
                 f"at {d['top_pid_share']:.0%} of "
                 f"{d['hour_calls']} calls); independent jobs "
                 f"are summing — the next bulk job to start "
                 f"should pace.")
    tail = (f" Top callers: {callers}. First approach "
            f"{_fmt_time(w['episode']['first_at'])}, "
            f"{w['episode']['records']} approach records this "
            f"episode.")
    return head + shape + tail


def scan(records, state, budget_view, now):
    """records: iterable of ledger rows (any kind). budget_view:
    gh_broker.read_budget_state's return. Returns (warnings,
    new_state). Warns only while an approach episode is live:
    the budget state known AND its approach verdict true AND
    the newest approach episode's last record within GAP of
    now. Absent/stale/unknown state warns nothing."""
    s = seed_state(state)
    warned_last = s["warned_episode_last_at"]
    new_state = {"warned_episode_last_at": warned_last}
    if not budget_view.get("known"):
        return [], new_state
    bstate = budget_view.get("state") or {}
    if not (bstate.get("approach") or {}).get("approach"):
        return [], new_state
    appr = sorted((r for r in records if r.get("kind") == "approach"),
                  key=lambda r: float(r["at"]))
    if not appr:
        return [], new_state
    episodes = _segment(appr)
    warnings = []
    for ep in episodes:
        first, last = float(ep[0]["at"]), float(ep[-1]["at"])
        if warned_last is not None and first <= warned_last <= last:
            # The already-warned episode (possibly still growing):
            # silent; the cursor advances over its growth.
            new_state["warned_episode_last_at"] = max(
                last, new_state["warned_episode_last_at"] or last)
            continue
        if last < now - GAP_SECONDS:
            continue  # a closed, unwarned episode: not live news;
            # its fire, if any, travels the episode path.
        newest = ep[-1]
        detail = hour_shape(records, last)
        w = {"kind": "approach-warning", "tier": "warning",
             "at": now,
             "episode": {"first_at": first, "last_at": last,
                         "records": len(ep)},
             "reasons": newest.get("reasons", []),
             "trailing_60": newest.get("last_hour"),
             "projected_hour": newest.get("projected_hour"),
             "top_callers": newest.get("top_callers", []),
             "top_paths": newest.get("top_paths", []),
             "headroom": bstate.get("headroom", {}),
             "shape": detail["shape"], "shape_detail": detail}
        w["state_after"] = {"warned_episode_last_at": last}
        w["line"] = _line(w)
        warnings.append(w)
        new_state["warned_episode_last_at"] = last
    return warnings, new_state


def main(argv):
    ledger, state_path = DEFAULT_LEDGER, DEFAULT_STATE
    broker_root, now = DEFAULT_BROKER_ROOT, None
    if "--ledger" in argv:
        ledger = Path(argv[argv.index("--ledger") + 1])
    if "--state" in argv:
        state_path = Path(argv[argv.index("--state") + 1])
    if "--broker-root" in argv:
        broker_root = Path(argv[argv.index("--broker-root") + 1])
    if "--now" in argv:
        now = float(argv[argv.index("--now") + 1])
    if now is None:
        now = time.time()
    state = (json.loads(state_path.read_text())
             if state_path.exists() else {})
    records = []
    with open(ledger) as f:
        for ln in f:
            ln = ln.strip()
            if ln:
                records.append(json.loads(ln))
    view = _broker(broker_root).read_budget_state(broker_root,
                                                  now=now)
    warnings, new_state = scan(records, state, view, now)
    print(json.dumps({"warnings": warnings,
                      "new_state": new_state}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
