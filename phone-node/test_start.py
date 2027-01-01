"""The start file, run for real with a stand-in for the watcher.

Needs Linux or Android (file modes and locks). Elsewhere it skips, and
a skip is not a pass.
"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("fcntl")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import start  # noqa: E402

SECRET = "not-a-real-login-5f2c"
GOOD = {"HOLOCI_MESH_DSN": f"postgresql://phone:{SECRET}@db.example/x",
        "PHONE_RING_TARGET": {"project": "p", "checks": [
            {"kind": "http", "name": "a", "url": "https://a.example"}]},
        "PHONE_SELF_CHECKS": [
            {"kind": "tcp", "name": "b", "host": "b.example", "port": 443}],
        "PHONE_CONTROL_URLS": ["https://control.example"]}
DUMP = ("import json, os, sys, time\n"
        "open('seen', 'a').write(json.dumps({**os.environ, "
        "'pid': os.getpid()}) + '\\n')\n")


@pytest.fixture
def root(tmp_path):
    write(tmp_path, GOOD)
    procs = []
    yield tmp_path, procs
    for p in procs:
        p.kill()
        p.wait()
    for run in seen(tmp_path):
        try:
            os.kill(run["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass


def write(root, settings, mode=0o600):
    f = root / "phone-settings.json"
    f.write_text(settings if isinstance(settings, str) else json.dumps(settings))
    f.chmod(mode)
    return f


def target(**check):
    return {**GOOD, "PHONE_RING_TARGET": {"project": "p", "checks": [
        {"kind": "http", "name": "a", "url": "https://a", **check}]}}


def launch(root, body, quiet=900, **env):
    """Run the real loop, in its own process, around a stand-in watcher."""
    path, procs = root
    (path / "fake.py").write_text(DUMP + body)
    code = ("import sys, pathlib; sys.path.insert(0, sys.argv[1]); import start\n"
            "r = pathlib.Path(sys.argv[2])\n"
            "start.QUIET_S = float(sys.argv[3])\n"
            "try: start.keep_running(r, r / 'fake.py', first_wait=0.1, poll=0.1)\n"
            "except start.Refused as e: sys.exit(str(e))")
    p = subprocess.Popen([sys.executable, "-c", code, str(HERE), str(path),
                          str(quiet)],
                         env={**os.environ, **env}, stderr=subprocess.PIPE)
    procs.append(p)
    return p


def seen(path):
    f = path / "seen"
    lines = f.read_text().split("\n")[:-1] if f.exists() else []
    return [json.loads(x) for x in lines]


def until(what, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if what():
            return
        time.sleep(0.02)
    pytest.fail("did not happen in time")


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def log(path):
    return (path / "watcher.log").read_text()


def test_it_starts_the_watcher_with_its_settings(root):
    launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    got = seen(root[0])[0]
    assert got["HOLOCI_MESH_DSN"] == GOOD["HOLOCI_MESH_DSN"]
    for k in start.JSON_KEYS:
        assert json.loads(got[k]) == GOOD[k]


def test_it_restarts_a_crash_and_waits_longer_each_time(root):
    launch(root, "sys.exit(3)")
    until(lambda: len(seen(root[0])) >= 3)
    assert "watcher stopped, code 3" in log(root[0])
    assert "again in 0.1s" in log(root[0])
    assert "again in 0.2s" in log(root[0])


def test_the_wait_has_a_ceiling(root, monkeypatch):
    waits = []

    def sleep(s):
        waits.append(s)
        if len(waits) == 12:
            raise KeyboardInterrupt
    write(root[0], "{}")  # refused every time, so no child
    monkeypatch.setattr(start.time, "sleep", sleep)
    old = {s: signal.getsignal(s) for s in
           (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        with pytest.raises(KeyboardInterrupt):
            start.keep_running(root[0])
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    assert waits[:3] == [5, 10, 20] and waits[-1] == start.LONGEST_WAIT_S


def test_a_long_steady_run_resets_the_wait(root, monkeypatch):
    waits, clock = [], iter([0, 1, 1, 2, 2, 3, 3, 3 + start.STEADY_S + 1])

    def sleep(s):
        waits.append(s)
        if len(waits) == 4:
            raise KeyboardInterrupt
    write(root[0], "{}")
    monkeypatch.setattr(start.time, "sleep", sleep)
    monkeypatch.setattr(start.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(start.signal, "signal", lambda *a: None)
    with pytest.raises(KeyboardInterrupt):
        start.keep_running(root[0])
    assert waits == [5, 10, 20, 5]


def test_a_replaced_login_reaches_a_watcher_that_never_stops(root):
    launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    write(root[0], {**GOOD, "HOLOCI_MESH_DSN": "postgresql://new"})
    until(lambda: len(seen(root[0])) == 2)
    old, new = seen(root[0])
    assert new["HOLOCI_MESH_DSN"] == "postgresql://new"
    assert not alive(old["pid"]) and alive(new["pid"])


def test_a_replaced_login_does_not_wait_out_old_crashes(root):
    launch(root, "if len(open('seen').readlines()) < 4: sys.exit(1)\n"
                 "time.sleep(60)")
    until(lambda: len(seen(root[0])) == 4)
    assert "again in 0.4s" in log(root[0])
    write(root[0], {**GOOD, "HOLOCI_MESH_DSN": "postgresql://new"})
    until(lambda: len(seen(root[0])) == 5)
    assert "again in 0.1s" in log(root[0]).split("settings replaced")[1]


def test_a_broken_edit_is_reported_and_the_watcher_kept(root):
    launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    write(root[0], "half a file " + SECRET)
    until(lambda: "still on the old settings" in log(root[0]))
    time.sleep(0.5)
    assert log(root[0]).count("still on the old settings") == 1
    assert len(seen(root[0])) == 1 and alive(seen(root[0])[0]["pid"])
    assert SECRET not in log(root[0])


def test_touching_the_file_restarts_nothing(root):
    launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    write(root[0], GOOD)
    time.sleep(0.5)
    assert len(seen(root[0])) == 1


def test_a_frozen_watcher_is_restarted_even_if_it_ignores_being_told(root):
    launch(root, "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                 "time.sleep(60)", quiet=0.5)
    until(lambda: len(seen(root[0])) == 2, 20)
    assert "went quiet" in log(root[0])
    assert not alive(seen(root[0])[0]["pid"])


def test_a_talking_watcher_is_left_alone(root):
    launch(root, "while True: print('round', flush=True); time.sleep(0.2)",
           quiet=1)
    until(lambda: seen(root[0]))
    time.sleep(2.5)
    assert len(seen(root[0])) == 1


def test_only_one_can_run(root):
    launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    second = launch(root, "time.sleep(60)")
    assert second.wait(10) != 0
    assert b"already running" in second.stderr.read()
    assert len(seen(root[0])) == 1


def test_an_orphaned_watcher_still_blocks_a_second(root):
    first = launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    first.kill()
    first.wait()
    assert alive(seen(root[0])[0]["pid"])
    second = launch(root, "time.sleep(60)")
    assert second.wait(10) != 0
    assert len(seen(root[0])) == 1


def test_the_running_log_is_trimmed(root):
    launch(root, "print('x' * 1_200_000, flush=True)\nprint('end', flush=True)\n"
                 "time.sleep(60)")
    until(lambda: seen(root[0]) and "end" in log(root[0]))
    until(lambda: (root[0] / "watcher.log").stat().st_size < 1_000)


def test_a_full_disk_does_not_stop_it(root, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "no space")

    def sleep(s):
        raise KeyboardInterrupt  # reached the wait, so it lived
    monkeypatch.setattr(start.os, "write", full)
    monkeypatch.setattr(start.subprocess, "Popen", full)
    monkeypatch.setattr(start.time, "sleep", sleep)
    monkeypatch.setattr(start.signal, "signal", lambda *a: None)
    with pytest.raises(KeyboardInterrupt):
        start.keep_running(root[0])


def test_telling_it_to_stop_stops_the_watcher_too(root):
    p = launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    p.terminate()
    assert p.wait(10) == 0
    until(lambda: not alive(seen(root[0])[0]["pid"]))


def test_closing_the_terminal_does_not_stop_it(root):
    p = launch(root, "time.sleep(60)")
    until(lambda: seen(root[0]))
    p.send_signal(signal.SIGHUP)
    time.sleep(0.3)
    assert p.poll() is None and alive(seen(root[0])[0]["pid"])


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o602, 0o610, 0o601])
def test_a_file_others_can_open_is_refused(root, mode):
    with pytest.raises(start.Refused, match="chmod 600"):
        start.read_settings(write(root[0], GOOD, mode))


def test_another_users_file_is_refused(root, monkeypatch):
    f = write(root[0], GOOD)
    monkeypatch.setattr(start.os, "getuid", lambda: f.stat().st_uid + 1)
    with pytest.raises(start.Refused, match="belong to this user"):
        start.read_settings(f)


def test_a_link_or_pipe_is_refused(root):
    real = write(root[0], GOOD)
    link, pipe = root[0] / "link", root[0] / "pipe"
    link.symlink_to(real)
    os.mkfifo(pipe, 0o600)
    for path in (link, pipe, root[0], root[0] / "missing"):
        with pytest.raises(start.Refused):
            start.read_settings(path)


@pytest.mark.parametrize("bad", [
    "not json " + SECRET, "[]", "{}",
    {k: v for k, v in GOOD.items() if k != "PHONE_CONTROL_URLS"},
    {**GOOD, "LD_PRELOAD": SECRET},
    {**GOOD, "HOLOCI_MESH_DSN": ""},
    {**GOOD, "HOLOCI_MESH_DSN": [SECRET]},
    {**GOOD, "PHONE_SELF_CHECKS": []},
    {**GOOD, "PHONE_SELF_CHECKS": {"kind": "http"}},
    {**GOOD, "PHONE_CONTROL_URLS": "https://" + SECRET},
    {**GOOD, "PHONE_CONTROL_URLS": []},
    {**GOOD, "PHONE_CONTROL_URLS": {"https://" + SECRET: 1}},
    {**GOOD, "PHONE_SELF_CHECKS": 7},
    {**GOOD, "PHONE_CONTROL_URLS": ["http://" + SECRET]},
    {**GOOD, "PHONE_RING_TARGET": []},
    {**GOOD, "PHONE_RING_TARGET": {"project": "", "checks": [1]}},
    {**GOOD, "PHONE_RING_TARGET": {"project": "p", "checks": []}},
    target(name=None), target(url=None), target(kind="dns"),
    target(kind="tcp"), target(kind="tcp", host="h", port="443"),
])
def test_wrong_settings_are_refused_without_showing_them(root, bad):
    with pytest.raises(start.Refused) as e:
        start.read_settings(write(root[0], bad))
    assert SECRET not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__ or \
        e.value.__context__ is None


def test_the_login_is_never_logged(root):
    launch(root, "sys.exit(1)")
    until(lambda: len(seen(root[0])) >= 2)
    write(root[0], "broken " + SECRET)
    until(lambda: "not started" in log(root[0]))
    assert SECRET not in log(root[0])
    assert (root[0] / "watcher.log").stat().st_mode & 0o077 == 0


def test_private_library_folder_goes_first_for_the_watcher_only(root):
    assert "LD_LIBRARY_PATH" not in start.child_env({}, root[0]) or \
        "LD_LIBRARY_PATH" in os.environ
    (root[0] / "lib").mkdir()
    launch(root, "time.sleep(60)", LD_LIBRARY_PATH="/other")
    until(lambda: seen(root[0]))
    assert seen(root[0])[0]["LD_LIBRARY_PATH"] == f"{root[0]}/lib:/other"


def test_the_store_connection_must_be_encrypted_by_default(root, monkeypatch):
    monkeypatch.delenv("PGSSLMODE", raising=False)
    assert start.child_env({}, root[0])["PGSSLMODE"] == "require"


def test_the_log_stays_small_while_the_watcher_writes(root, monkeypatch):
    path = root[0] / "watcher.log"
    monkeypatch.setattr(start, "LOG_MAX", 1000)
    monkeypatch.setattr(start, "LOG_KEEP", 200)
    with open(path, "ab", buffering=0) as writer:
        for i in range(200):
            writer.write(b"line %03d\n" % i)
        start.trim(path)
        writer.write(b"after\n")
    lines = path.read_bytes().split(b"\n")
    assert path.stat().st_size < 300
    assert lines[0].startswith(b"line ") and lines[-2] == b"after"
    assert lines[-3] == b"line 199"


def test_bad_settings_at_boot_leave_a_trace_and_heal(tmp_path):
    (tmp_path / "phone-node").mkdir()
    copy = tmp_path / "phone-node" / "start.py"
    copy.write_bytes((HERE / "start.py").read_bytes())
    p = subprocess.Popen([sys.executable, str(copy)], stderr=subprocess.PIPE)
    try:
        until(lambda: (tmp_path / "watcher.log").exists()
              and "trying again" in log(tmp_path))
        assert "not started" in log(tmp_path) and p.poll() is None
        assert b"not started" in p.stderr.readline()
    finally:
        p.kill()
        p.wait()
