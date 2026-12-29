#!/usr/bin/env python3
"""Step-0 GitHub pause gate for scheduled/agent callers.

Incident 2026-12-13: scheduled callers (a pickup sweep, a watch,
a liveness check) called GitHub while the PAUSED.json marker
stood, because no layer looked. This gate is checked BEFORE any
GitHub import, call, or merge.

Marker present in any form -- valid, malformed, unreadable, broken
symlink -- means PAUSED (exit 3). Only a genuinely absent marker is
CLEAR (exit 0). This script makes no network calls and imports no
GitHub route. A scoped lift that leaves the marker standing does NOT
clear this gate; only lifting the marker does.
"""
import argparse, json, os, sys
from datetime import datetime, timezone
from pathlib import Path

# P18: the marker default is the installation root — this file's
# own directory — never a home-directory layout. There is NO
# environment override, by design (see holoci.py and install.sh):
# an override that could redirect the canonical marker could
# also dodge a standing one.
DEFAULT_MARKER = Path(__file__).resolve().parent / "PAUSED.json"

def pause_state(marker=DEFAULT_MARKER):
    marker = Path(marker)
    if not os.path.lexists(marker):
        return {"decision": "CLEAR", "paused": False, "marker": str(marker)}
    detail = None
    try:
        detail = json.loads(marker.read_text())
        if not isinstance(detail, dict):
            detail = {"malformed_marker": "not a JSON object"}
    except Exception as exc:  # malformed/unreadable still pauses
        detail = {"unreadable_or_malformed_marker": f"{type(exc).__name__}: {exc}"}
    return {"decision": "PAUSED", "paused": True, "marker": str(marker),
            "reason": detail.get("reason"), "release": detail.get("release"),
            "marker_detail": detail}

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--marker", type=Path, default=DEFAULT_MARKER)
    p.add_argument("--caller", default="unknown")
    p.add_argument("--record", type=Path, help="append local paused record (JSONL) when PAUSED")
    a = p.parse_args()
    st = pause_state(a.marker)
    st["caller"] = a.caller
    st["checked_at"] = datetime.now(timezone.utc).isoformat()
    if st["paused"] and a.record:
        a.record.parent.mkdir(parents=True, exist_ok=True)
        with a.record.open("a") as f:
            f.write(json.dumps(st) + "\n")
    print(json.dumps(st, indent=2))
    return 3 if st["paused"] else 0

if __name__ == "__main__":
    raise SystemExit(main())
