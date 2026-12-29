#!/usr/bin/env python3
"""Decision gate for the HoloCI watch.

The durable pause marker is checked before service state. While it
stands in ANY form -- valid, malformed, non-object JSON, unreadable,
broken symlink -- this script makes no systemctl or network calls
and returns NO_START, without crashing. Only a genuinely absent
marker clears: then an inactive/missing service returns WOULD_START
and the watch itself performs the repair. This script never starts
anything.

Parity (2026-12-13 cure): the marker reading is
``github_pause_gate.pause_state`` itself, not a second copy of the
logic -- the pre-cure copy used ``Path.exists()`` (a broken symlink
read as absent, so WOULD_START) and called ``.get`` on whatever JSON
parsed (a non-object marker crashed). One gate, one reading.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from github_pause_gate import DEFAULT_MARKER, pause_state  # noqa: E402
# The marker default is github_pause_gate's own (P18): one
# derivation, shared — never a second copy of the path.


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--marker", type=Path, default=DEFAULT_MARKER)
    parser.add_argument(
        "--service-state",
        help="Isolated dry-run override; omitted means read systemctl",
    )
    args = parser.parse_args()

    state = pause_state(args.marker)
    if state["paused"]:
        print(json.dumps({
            "decision": "NO_START",
            "deliberate_pause": True,
            "marker": str(args.marker),
            "reason": state.get("reason"),
            "release": state.get("release"),
            "marker_detail": state.get("marker_detail"),
        }, indent=2))
        return 0

    service_state = args.service_state
    if service_state is None:
        result = subprocess.run(
            ["systemctl", "is-active", "holoci.service"],
            text=True,
            capture_output=True,
            check=False,
        )
        service_state = (result.stdout or result.stderr).strip() or "unknown"

    decision = "CONTINUE" if service_state == "active" else "WOULD_START"
    print(json.dumps({
        "decision": decision,
        "deliberate_pause": False,
        "marker": str(args.marker),
        "service_state": service_state,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
