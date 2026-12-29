#!/usr/bin/env python3
"""HoloCI TMPDIR preflight — the Dec-14 spec, built 2026-12-17 (A5).

Why this exists: on 2026-12-14 a full /tmp (a 512M tmpfs) made
HoloCI runs fail for space reasons that had nothing to do with the
tree under grade — a false RED — and the one-off cure (an isolated
workspace TMPDIR plus a headroom precheck, used for a one-off
rerun) was never made the standing mechanism. The Dec-15 /tmp-full
stall and the Dec-16 restoration-cure /tmp fill landed after that.
A5 §4.1 named the gap: no preflight existed to plant against. This
module is that mechanism, wired into every HoloCI entry path
(holoci.py main(): --run-sha, --once, --daemon — the daemon loop
and manual runs share the one main()).

The preflight, run BEFORE any checkout, suite, or GitHub call:

1. Scratch root: a workspace-local directory (default
   ``<holoci>/scratch``, override ``HOLOCI_SCRATCH_ROOT`` env or the
   config's ``tmpdir_preflight.scratch_root`` — tests monkeypatch
   the holoci module attribute). A fresh, workspace-unique TMPDIR
   is created per process under it and exported as ``TMPDIR`` so
   the runner and every suite subprocess inherit it. Nothing in a
   run writes temp to the shared /tmp by default any more.
2. Headroom floors (named, asserted before the run starts):
   - the effective TMPDIR's filesystem: >= TMPDIR_FLOOR_BYTES free
     (2 GiB — the Dec-13 scoped spec's free-space assertion);
   - the workspace filesystem (the runs_dir mount): >=
     WORKSPACE_FLOOR_BYTES free (2 GiB);
   - the system /tmp: >= SYSTEM_TMP_FLOOR_BYTES free (128 MiB),
     because some tools/tests write hardcoded-/tmp paths no TMPDIR
     can redirect — plus a real probe write to /tmp, so a
     read-only or vanished /tmp refuses even with space free.
   Any floor breach refuses the run (exit 4 via holoci.py) BEFORE
   anything is checked out or called. Floors may be overridden per
   config (``tmpdir_preflight`` block) — that is how the fault
   plants drive a refusal without filling a real disk.
3. Scratch-retention tripwire: entries under the scratch root older
   than RETENTION_AGE_S (24h) are per-run temp by construction;
   the preflight NAMES and prunes them on every pass and records
   the prune in its result (the tripwire firing is never silent).
   If the scratch total still exceeds RETENTION_MAX_BYTES (4 GiB)
   after pruning — young-but-huge accumulation — the run refuses:
   something is leaking scratch faster than retention, and that is
   a stop, not a shrug.

The preflight makes no GitHub calls and reads no pause marker
(the pause gate is holoci.py's own, ahead of it in main()).
"""

import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path

TMPDIR_FLOOR_BYTES = 2 * 1024 ** 3        # 2 GiB, Dec-13 scoped spec
WORKSPACE_FLOOR_BYTES = 2 * 1024 ** 3     # 2 GiB
SYSTEM_TMP_FLOOR_BYTES = 128 * 1024 ** 2  # 128 MiB for hardcoded /tmp
RETENTION_AGE_S = 24 * 3600
RETENTION_MAX_BYTES = 4 * 1024 ** 3       # 4 GiB

SYSTEM_TMP = Path("/tmp")


class PreflightRefused(Exception):
    """The run must not start. Carries the full result dict."""

    def __init__(self, result):
        self.result = result
        reasons = "; ".join(result.get("refusals", []))
        super().__init__(f"HoloCI preflight REFUSED: {reasons}")


def _dir_total_bytes(root):
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += (Path(dirpath) / f).stat().st_size
            except OSError:
                pass
    return total


def retention_sweep(scratch_root, now=None, age_s=RETENTION_AGE_S,
                    max_bytes=RETENTION_MAX_BYTES):
    """The retention tripwire. Prunes entries older than age_s
    (naming every one), then reports whether what remains fits
    under max_bytes. Returns (tripwire_dict, over_limit_bool)."""
    now = time.time() if now is None else now
    scratch_root = Path(scratch_root)
    tripwire = {"stale_entries": [], "pruned_bytes": 0,
                "total_bytes_after": 0}
    if not scratch_root.exists():
        return tripwire, False
    for entry in sorted(scratch_root.iterdir()):
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if age > age_s:
            size = (entry.stat().st_size if entry.is_file()
                    else _dir_total_bytes(entry))
            tripwire["stale_entries"].append(
                {"path": str(entry), "age_s": int(age), "bytes": size})
            tripwire["pruned_bytes"] += size
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    tripwire["total_bytes_after"] = _dir_total_bytes(scratch_root)
    return tripwire, tripwire["total_bytes_after"] > max_bytes


def run_preflight(scratch_root, workspace_dir=None, floors=None,
                  retention_age_s=RETENTION_AGE_S,
                  retention_max_bytes=RETENTION_MAX_BYTES, now=None):
    """Assert headroom, sweep retention, create + export the
    per-process TMPDIR. Returns the result dict on pass; raises
    PreflightRefused (carrying the dict) on any refusal. On pass,
    os.environ['TMPDIR'] points at the created dir, so child
    processes (pytest suites) inherit it."""
    scratch_root = Path(scratch_root)
    floors = floors or {}
    tmpdir_floor = int(floors.get("tmpdir_floor_bytes", TMPDIR_FLOOR_BYTES))
    workspace_floor = int(floors.get("workspace_floor_bytes",
                                     WORKSPACE_FLOOR_BYTES))
    system_tmp_floor = int(floors.get("system_tmp_floor_bytes",
                                      SYSTEM_TMP_FLOOR_BYTES))
    result = {"ok": False, "scratch_root": str(scratch_root),
              "refusals": [], "checks": {}}
    scratch_root.mkdir(parents=True, exist_ok=True)
    if workspace_dir is None:
        workspace_dir = scratch_root

    # Retention first: the floors below are measured on the swept
    # tree, and a retention breach is itself a refusal.
    tripwire, over = retention_sweep(
        scratch_root, now=now, age_s=retention_age_s,
        max_bytes=retention_max_bytes)
    result["tripwire"] = tripwire
    if tripwire["stale_entries"]:
        print("HoloCI preflight tripwire: pruned "
              f"{len(tripwire['stale_entries'])} stale scratch "
              f"entries ({tripwire['pruned_bytes']} bytes) under "
              f"{scratch_root}", file=sys.stderr)
    if over:
        result["refusals"].append(
            f"scratch retention: {tripwire['total_bytes_after']} "
            f"bytes remain under {scratch_root} after pruning "
            f"entries older than {retention_age_s}s, over the "
            f"{retention_max_bytes}-byte retention bound")

    def check(name, path, floor):
        # The floor is about the filesystem, not the leaf: a
        # runs_dir that does not exist yet stats its nearest
        # existing ancestor (same mount in every real layout).
        stat_path = Path(path)
        while not stat_path.exists() and stat_path.parent != stat_path:
            stat_path = stat_path.parent
        try:
            free = shutil.disk_usage(stat_path).free
        except OSError as e:
            result["checks"][name] = {"path": str(path),
                                      "error": f"{type(e).__name__}: {e}"}
            result["refusals"].append(f"{name}: cannot stat {path} ({e})")
            return
        result["checks"][name] = {"path": str(path), "free_bytes": free,
                                  "floor_bytes": floor}
        if free < floor:
            result["refusals"].append(
                f"{name}: {free} bytes free at {path}, below the "
                f"{floor}-byte floor")

    check("tmpdir_fs", scratch_root, tmpdir_floor)
    check("workspace_fs", workspace_dir, workspace_floor)
    check("system_tmp", SYSTEM_TMP, system_tmp_floor)

    # The hardcoded-/tmp write probe: space free is not enough if
    # /tmp itself will not take a write.
    try:
        fd, probe = tempfile.mkstemp(prefix="holoci-preflight-",
                                     dir=str(SYSTEM_TMP))
        os.write(fd, b"holoci preflight probe\n")
        os.close(fd)
        Path(probe).unlink(missing_ok=True)
        result["checks"]["system_tmp_write"] = {"ok": True}
    except OSError as e:
        result["checks"]["system_tmp_write"] = {
            "ok": False, "error": f"{type(e).__name__}: {e}"}
        result["refusals"].append(
            f"system_tmp_write: probe write to {SYSTEM_TMP} failed ({e})")

    if result["refusals"]:
        raise PreflightRefused(result)

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)) \
        if now else time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tmpdir = scratch_root / f"tmp-{os.getpid()}-{stamp}-{secrets.token_hex(3)}"
    tmpdir.mkdir(parents=True)
    os.environ["TMPDIR"] = str(tmpdir)
    result["tmpdir"] = str(tmpdir)
    result["ok"] = True
    return result


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scratch-root",
                    default=os.environ.get(
                        "HOLOCI_SCRATCH_ROOT",
                        str(Path(__file__).parent / "scratch")))
    ap.add_argument("--workspace-dir")
    args = ap.parse_args(argv)
    try:
        result = run_preflight(args.scratch_root,
                               workspace_dir=args.workspace_dir)
    except PreflightRefused as e:
        print(json.dumps(e.result, indent=1, sort_keys=True))
        return 4
    print(json.dumps(result, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
