"""Synthetic-test isolation (2026-12-13 economy swap): every HoloCI
test runs against a tmp pause marker / broker / repair / cache root,
so tests never read the live PAUSED.json, never write the live call
ledger or failure registry, and never make a real GitHub call (each
test still stubs its own transport/gh seam)."""
import os
import shutil
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import holoci  # noqa: E402
import tmpdir_preflight as tp  # noqa: E402


def pytest_configure(config):
    """A root gate runs suites as an unprivileged user (suite_env.py),
    who must be able to reach the trees these tests build. Pytest's
    shared /tmp/pytest-of-root cannot be opened for that: every other
    pytest that starts closes it again, mid-run. So use our own."""
    if os.geteuid() == 0 and not config.option.basetemp:
        own = tempfile.mkdtemp(prefix="holoci-tests-")
        os.chmod(own, 0o755)
        config.option.basetemp = os.path.join(own, "t")
        config.add_cleanup(lambda: shutil.rmtree(own, ignore_errors=True))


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
    if os.geteuid() == 0:   # let the suite user through (see below)
        for d in (tmp_path, tmp_path.parent):
            d.chmod(d.stat().st_mode | 0o011)
    holoci._broker_state.update(key=None, broker=None, cache=None)
    holoci._preflight_state.update(done=False, result=None)
    yield
    holoci._broker_state.update(key=None, broker=None, cache=None)
    holoci._preflight_state.update(done=False, result=None)
