"""Synthetic-test isolation (2026-12-13 economy swap): every HoloCI
test runs against a tmp pause marker / broker / repair / cache root,
so tests never read the live PAUSED.json, never write the live call
ledger or failure registry, and never make a real GitHub call (each
test still stubs its own transport/gh seam)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import holoci  # noqa: E402
import tmpdir_preflight as tp  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_broker(tmp_path, monkeypatch):
    monkeypatch.setattr(holoci, "PAUSE_MARKER", tmp_path / "PAUSED.json")
    monkeypatch.setattr(holoci, "BROKER_ROOT", tmp_path / "broker")
    monkeypatch.setattr(holoci, "REPAIR_ROOT", tmp_path / "repair")
    monkeypatch.setattr(holoci, "BLOB_CACHE_ROOT",
                        tmp_path / "broker" / "blob-cache")
    monkeypatch.setattr(holoci, "SCRATCH_ROOT", tmp_path / "scratch")
    # TMPDIR preflight isolation (2026-12-17): synthetic roots live
    # on the 512M /tmp tmpfs, so the production headroom floors
    # (2 GiB) would refuse every synthetic run for the wrong reason.
    # Pin the floors to bytes; the preflight's own test file drives
    # the production values and the refusal plants explicitly.
    monkeypatch.setattr(tp, "TMPDIR_FLOOR_BYTES", 1024)
    monkeypatch.setattr(tp, "WORKSPACE_FLOOR_BYTES", 1024)
    monkeypatch.setattr(tp, "SYSTEM_TMP_FLOOR_BYTES", 1024)
    # A root gate runs suites as an unprivileged user (suite_env.py);
    # pytest's own temp folders are 0700, so let that user through.
    if os.geteuid() == 0:
        for d in (tmp_path, *list(tmp_path.parents)[:2]):
            d.chmod(d.stat().st_mode | 0o011)
    holoci._broker_state.update(key=None, broker=None, cache=None)
    holoci._preflight_state.update(done=False, result=None)
    yield
    holoci._broker_state.update(key=None, broker=None, cache=None)
    holoci._preflight_state.update(done=False, result=None)
