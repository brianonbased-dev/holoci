#!/usr/bin/env python3
"""HoloCI stall tripwire (Systems Ops, 2026-12-21).

Fires on the exact failure shape that bit twice on 2026-12-21:
the runner's heartbeat (state.json last_poll) is stale beyond
BOUND_S *while* an open PR head sits at zero combined statuses --
a landing blocked on a CI run nobody dispatched and no daemon
picked up. A stale heartbeat alone is the holoci-watch's own leg
(it self-repairs via install.sh); a waiting head alone, with a
fresh heartbeat, is a live daemon working its queue. The
conjunction is the landing-blocking stall.

Alert artifact: stall-alert.json beside this file (written on
fire, removed when the condition clears), mirroring the broker's
tripwire-alert.json pattern. The holoci-watch runs this checker
each cycle (`--live`) and reports a fresh alert as change for
the worse.

Modes:
  --live            read state.json; fetch open PRs + combined
                    statuses through the broker door (github_guard);
                    evaluate; write/clear the alert; print verdict.
  --state F --heads F
                    offline: evaluate fixture files (proof mode).
                    State JSON: {"last_poll": iso, "seen": {...}}.
                    Heads JSON: [{"number": n, "head": sha,
                    "status_total": int}].
Exit: 0 quiet, 1 FIRED, 2 usage/input error (fail closed: an
unreadable state is reported, never read as healthy).
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
STATE = HERE / "state.json"
ALERT = HERE / "stall-alert.json"
# The gated repo is read from the daemon config at --live time
# (the operator's first configured repo), never compiled in.
BOUND_S = 1200  # 20 min = 4 missed 300s polls (the watch's bound)


def _ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def evaluate(state, heads, now):
    """Return a list of stall reasons (empty = quiet)."""
    reasons = []
    last_poll = state.get("last_poll")
    if not last_poll:
        return ["state carries no last_poll — heartbeat unproven"]
    age = (now - _ts(last_poll)).total_seconds()
    seen = state.get("seen") or {}
    waiting = [h for h in heads
               if h.get("status_total", 0) == 0
               and h.get("head") not in seen]
    if age > BOUND_S and waiting:
        for h in waiting:
            reasons.append(
                f"PR #{h.get('number')} head {str(h.get('head'))[:10]} "
                f"at zero statuses while last_poll is {int(age)}s old "
                f"(bound {BOUND_S}s) — landing blocked on a CI run "
                f"nobody dispatched")
    return reasons


def settle(reasons, now, alert_path=ALERT):
    if reasons:
        alert_path.write_text(json.dumps(
            {"at": now.isoformat().replace("+00:00", "Z"),
             "kind": "holoci-stall", "reasons": reasons}, indent=1))
        return 1
    if alert_path.exists():
        alert_path.unlink()
    return 0


def main(argv):
    now = datetime.now(timezone.utc)
    if "--live" in argv:
        sys.path.insert(0, str(HERE))
        from github_guard import broker_call
        repo_cfg = json.loads(
            (HERE / "config.json").read_text())["repos"][0]
        REPO, SLUG = repo_cfg["name"], repo_cfg["slug"]
        state = json.loads(STATE.read_text())["repos"][REPO]
        prs = broker_call("GET", f"/repos/{SLUG}/pulls?state=open"
                          "&per_page=100", caller="holoci-stall-tripwire")
        heads = []
        for pr in prs:
            st = broker_call(
                "GET", f"/repos/{SLUG}/commits/{pr['head']['sha']}/status",
                caller="holoci-stall-tripwire")
            heads.append({"number": pr["number"], "head": pr["head"]["sha"],
                          "status_total": st.get("total_count", 0)})
    elif "--state" in argv and "--heads" in argv:
        try:
            state = json.loads(Path(
                argv[argv.index("--state") + 1]).read_text())
            heads = json.loads(Path(
                argv[argv.index("--heads") + 1]).read_text())
        except Exception as e:
            print(f"stall-tripwire: unreadable fixture: {e}",
                  file=sys.stderr)
            return 2
    else:
        print(__doc__, file=sys.stderr)
        return 2
    reasons = evaluate(state, heads, now)
    alert_path = ALERT
    if "--alert" in argv:
        alert_path = Path(argv[argv.index("--alert") + 1])
    rc = settle(reasons, now, alert_path)
    if reasons:
        print("STALL: " + " | ".join(reasons))
    else:
        print("quiet: heartbeat fresh or no head waiting at zero statuses")
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
