#!/usr/bin/env python3
"""Per-installation ledger view (service-shape M2, 2026-12-28).

Read-side only: parses the broker's call ledger with the broker's
own strict parser (a malformed ledger fails closed here too) and
reports, per installation, the trailing-hour and all-time call
counts, the per-installation budget verdict at the report's
moment (the broker's own ``installation_budgets``), and the
callers seen under each installation.

Rows without an ``installation`` field — the whole pre-M2 ledger
and every unattributed call since — aggregate under
``house-pat``, the house pseudo-installation: named as such on
the face of the report, never silently dropped, never spread
across other installations by guesswork.

Zero GitHub calls; the only I/O is the ledger read. Usage:
    python3 installation_view.py [--json] [--at EPOCH]
— Systems Ops desk · Harbor (Muse)
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_broker as gb  # noqa: E402

LEDGER = Path(__file__).resolve().parent / "call-ledger.jsonl"


def build_view(records, now):
    budgets = gb.installation_budgets(records, now)
    view = {}
    for name, b in budgets.items():
        rows = [r for r in records
                if r.get("kind") == "call"
                and gb.installation_of(r) == name]
        view[name] = {
            "hourly_budget": b["hourly_budget"],
            "trailing_60": b["trailing_60"],
            "trailing_10": b["trailing_10"],
            "projected_hour": b["projected_hour"],
            "headroom": b["headroom"],
            "tripwire_fire": b["tripwire"]["fire"],
            "approach": b["approach"]["approach"],
            "all_time_calls": len(rows),
            "attributed_rows": sum(1 for r in rows
                                   if "installation" in r),
            "unattributed_rows": sum(1 for r in rows
                                     if "installation" not in r),
            "callers": sorted({r["caller"] for r in rows
                               if r.get("caller")}),
            "tenants": sorted({r["tenant"] for r in rows
                               if r.get("tenant")}),
        }
    total = sum(1 for r in records if r.get("kind") == "call")
    return {"kind": "installation-view", "at": now,
            "total_call_rows": total,
            "installations": view}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--at", type=float, default=None)
    ap.add_argument("--ledger", default=str(LEDGER))
    args = ap.parse_args()
    now = time.time() if args.at is None else args.at
    records = gb.parse_ledger(Path(args.ledger).read_text())
    view = build_view(records, now)
    if args.json:
        print(json.dumps(view, indent=1, sort_keys=True))
        return 0
    print(f"per-installation ledger view at {now:.0f} "
          f"({view['total_call_rows']} call rows total)")
    for name in sorted(view["installations"]):
        v = view["installations"][name]
        print(f"  {name}: budget {v['hourly_budget']}/hr, "
              f"trailing_60 {v['trailing_60']}, "
              f"headroom {v['headroom']}, "
              f"all-time {v['all_time_calls']} "
              f"({v['attributed_rows']} attributed, "
              f"{v['unattributed_rows']} unattributed)")
        if v["callers"]:
            print(f"    callers: {', '.join(v['callers'])}")
        if v["tenants"]:
            print(f"    tenants: {', '.join(v['tenants'])}")
        if v["tripwire_fire"]:
            print("    TRIPWIRE FIRE for this installation")
        if v["approach"]:
            print("    approach standing for this installation")
    return 0


if __name__ == "__main__":
    sys.exit(main())
