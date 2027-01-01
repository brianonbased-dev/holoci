"""The test-count floor: a repo's own recorded running count.

Each suite's floor is the most tests that suite has run on the repo's
main branch. A head that runs fewer is not green. The floor rises by
itself and comes down only by a recorded act (holoci.py --lower-floor).
Shared by the daemon and the mesh node so the two cannot drift apart.
"""
import json
import os
from pathlib import Path


def ran(suites) -> dict:
    """{suite: tests that ran} for the suites that finished."""
    return {s["name"]: s["counts"].get("ran", 0) for s in suites
            if s["status"] != "ERROR"}


def shortfalls(suites, floor: dict, is_main: bool) -> list:
    """Why this run does not reach the floor; empty when it does."""
    counts = ran(suites)
    names = {s["name"] for s in suites}
    out = []
    for name in sorted(names | set(floor)):
        if name in floor:
            if name not in names:
                out.append(f"{name}: not run, its floor is {floor[name]} "
                           "tests")
            elif name in counts and counts[name] < floor[name]:
                out.append(f"{name}: {counts[name]} tests ran, its floor "
                           f"is {floor[name]}")
        elif not is_main:
            out.append(f"{name}: no floor recorded yet, main must be "
                       "graded first")
    if not names and not floor and not is_main:
        out.append("no suite is configured and no floor is recorded")
    return out


# ------------------------------------------- the daemon's copy (state.json)

def of(rs) -> dict:
    return {k: v["count"] for k, v in rs.get("floor", {}).items()}


def learn(rs, sha, suites, at) -> None:
    """Main ran: raise the floor to what it ran, never lower it. A
    failing test still ran, so a RED main counts too."""
    counts = ran(suites)
    rs["main_ran"] = {"sha": sha, "counts": counts, "at": at}
    floor = rs.setdefault("floor", {})
    for name, n in counts.items():
        if name not in floor:
            rs["floor_rev"] = rs.get("floor_rev", 0) + 1
        if n > floor.get(name, {}).get("count", 0):
            floor[name] = {"count": n, "sha": sha, "at": at}


def missing(rs, suite_names) -> bool:
    return bool(set(suite_names) - set(rs.get("floor", {})))


def request_path(state_path, name) -> Path:
    return Path(state_path).parent / f"lower-floor-{name}.json"


def request_lowering(state_path, name, reason) -> dict:
    """Ask the running daemon to set the floor to what main last ran.
    The daemon holds its state in memory, so this leaves it a note."""
    data = json.loads(Path(state_path).read_text())
    rs = data.get("repos", {}).get(name) or {}
    if not reason.strip():
        raise ValueError("a reason is required")
    if not (rs.get("main_ran") or {}).get("counts"):
        raise ValueError(f"{name}: no finished run of main is recorded")
    note = {"reason": reason.strip(), "sha": rs["main_ran"]["sha"],
            "from": of(rs), "to": rs["main_ran"]["counts"]}
    path = request_path(state_path, name)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(note))
    os.replace(tmp, path)
    return note


def apply_request(state_path, name, rs, at) -> None:
    """Carry out a standing note, once, if main has not run again
    since it was written. Either way it is recorded."""
    path = request_path(state_path, name)
    if not path.exists():
        return
    try:
        note = json.loads(path.read_text())
        ok = bool(note["reason"]) and note["sha"] == rs["main_ran"]["sha"] \
            and note["to"] == rs["main_ran"]["counts"]
    except (ValueError, KeyError, TypeError) as e:
        note, ok = {"unreadable": type(e).__name__}, False
    event = {"type": "floor-lowered" if ok else "floor-lowering-refused",
             "at": at, **note}
    if ok:
        rs["floor"] = {k: {"count": n, "sha": note["sha"], "at": at}
                       for k, n in note["to"].items()}
        rs["floor_rev"] = rs.get("floor_rev", 0) + 1
    rs.setdefault("events", []).append(event)
    path.unlink()
