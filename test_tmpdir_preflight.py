"""TMPDIR preflight tests (Dec-14 spec, built 2026-12-17 for A5).

Fault-first shape: each refusal is driven by a plant (an impossible
floor, a stale scratch entry, a young-but-huge scratch tree) and
each plant's clean side passes. All scratch roots are tmp dirs;
nothing here touches the live scratch root, the live state, or
GitHub."""
import os
import time

import pytest

import holoci
import tmpdir_preflight as tp

# Unit plants run under pytest's /tmp basetemp, whose filesystem is
# the 512M tmpfs the preflight exists to escape — so the clean-side
# tests pin tiny floors and the plant tests pin impossible ones.
# The production floor values are asserted in
# test_production_floors_are_the_spec_values.
SMALL = {"tmpdir_floor_bytes": 1024, "workspace_floor_bytes": 1024,
         "system_tmp_floor_bytes": 1024}


def test_clean_pass_creates_workspace_unique_tmpdir(tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    scratch = tmp_path / "scratch"
    out = tp.run_preflight(scratch, workspace_dir=tmp_path, floors=SMALL)
    assert out["ok"] is True
    tmpdir = scratch / os.path.basename(out["tmpdir"])
    assert tmpdir.is_dir()
    assert os.environ["TMPDIR"] == out["tmpdir"]
    assert out["tripwire"]["stale_entries"] == []


def test_low_space_plant_refuses_red(tmp_path):
    scratch = tmp_path / "scratch"
    with pytest.raises(tp.PreflightRefused) as ei:
        tp.run_preflight(
            scratch, workspace_dir=tmp_path,
            floors={"tmpdir_floor_bytes": 10 ** 15})
    assert "tmpdir_fs" in str(ei.value)
    assert ei.value.result["ok"] is False


def test_system_tmp_floor_plant_refuses_red(tmp_path):
    with pytest.raises(tp.PreflightRefused) as ei:
        tp.run_preflight(
            tmp_path / "scratch", workspace_dir=tmp_path,
            floors={"system_tmp_floor_bytes": 10 ** 15})
    assert "system_tmp" in str(ei.value)


def test_stale_scratch_tripwire_fires_and_prunes(tmp_path):
    scratch = tmp_path / "scratch"
    stale = scratch / "tmp-old-run"
    stale.mkdir(parents=True)
    (stale / "junk").write_bytes(b"x" * 64)
    old = time.time() - 48 * 3600
    os.utime(stale, (old, old))
    young = scratch / "tmp-young-run"
    young.mkdir()
    (young / "keep").write_bytes(b"y" * 8)
    out = tp.run_preflight(scratch, workspace_dir=tmp_path, floors=SMALL)
    assert out["ok"] is True
    fired = [e["path"] for e in out["tripwire"]["stale_entries"]]
    assert fired == [str(stale)]
    assert not stale.exists()          # pruned, and named in the result
    assert young.exists()              # young scratch is not the plant


def test_young_but_huge_scratch_refuses_red(tmp_path):
    scratch = tmp_path / "scratch"
    big = scratch / "tmp-leak"
    big.mkdir(parents=True)
    (big / "blob").write_bytes(b"z" * 4096)
    with pytest.raises(tp.PreflightRefused) as ei:
        tp.run_preflight(scratch, workspace_dir=tmp_path,
                         retention_max_bytes=1024)
    assert "retention" in str(ei.value)


def test_production_floors_are_the_spec_values():
    # conftest pins the module constants to bytes for isolation, so
    # the production values are asserted against the source text.
    src = open(tp.__file__).read()
    for line in ("TMPDIR_FLOOR_BYTES = 2 * 1024 ** 3",
                 "WORKSPACE_FLOOR_BYTES = 2 * 1024 ** 3",
                 "SYSTEM_TMP_FLOOR_BYTES = 128 * 1024 ** 2",
                 "RETENTION_AGE_S = 24 * 3600",
                 "RETENTION_MAX_BYTES = 4 * 1024 ** 3"):
        assert line in src, line


def test_holoci_entry_refuses_before_any_run(tmp_path, monkeypatch):
    """Through holoci.ensure_preflight with an impossible config
    floor: refusal raises, and no TMPDIR is exported."""
    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.setattr(holoci, "SCRATCH_ROOT", tmp_path / "scratch")
    holoci._preflight_state.update(done=False, result=None)
    cfg = {"runs_dir": str(tmp_path),
           "tmpdir_preflight": {"tmpdir_floor_bytes": 10 ** 15}}
    with pytest.raises(tp.PreflightRefused):
        holoci.ensure_preflight(cfg)
    assert "TMPDIR" not in os.environ
    holoci._preflight_state.update(done=False, result=None)


def test_holoci_ensure_preflight_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(holoci, "SCRATCH_ROOT", tmp_path / "scratch")
    holoci._preflight_state.update(done=False, result=None)
    cfg = {"runs_dir": str(tmp_path),
           "tmpdir_preflight": dict(SMALL)}
    first = holoci.ensure_preflight(cfg)
    second = holoci.ensure_preflight(cfg)
    assert first is second
    holoci._preflight_state.update(done=False, result=None)
