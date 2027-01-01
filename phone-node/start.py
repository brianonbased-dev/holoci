#!/usr/bin/env python3
"""Starts the phone watcher and keeps it running.

  python phone-node/start.py

It reads the login and settings from phone-settings.json beside this
folder, starts phone_watcher.py, and starts it again if it stops. It
opens no connection and never prints or logs a setting.

  - The settings file must be a plain file that only its owner can
    open, or nothing starts.
  - One watcher at a time. The watcher holds the lock too, so if only
    this process is killed, a second start still can't double it.
  - If ../lib exists it goes first on the library path, for the watcher
    only. Termux's libpq can need a newer OpenSSL than the phone has.
  - Unless the login says otherwise, the store connection must be
    encrypted.
  - A process that runs is not proof of a watcher that works. One that
    writes nothing for 15 minutes is stopped and started again.
  - A replaced settings file is picked up within a minute. A broken one
    is reported, and the running watcher keeps the old settings.
  - Its log, watcher.log, is kept small.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WATCHER = Path(__file__).resolve().parent / "phone_watcher.py"
LOGIN = "HOLOCI_MESH_DSN"
JSON_KEYS = ("PHONE_RING_TARGET", "PHONE_SELF_CHECKS", "PHONE_CONTROL_URLS")

FIRST_WAIT_S, LONGEST_WAIT_S = 5, 300
STEADY_S = 600  # ran this long: the next stop is a new fault, not a loop
QUIET_S = 900  # the watcher logs a round at least every 5 minutes awake
LOG_MAX, LOG_KEEP = 1_000_000, 200_000


class Refused(Exception):
    """Nothing was started. The message never holds a setting's value."""


def check_shape(got: dict) -> str | None:
    """What is wrong, without any value. A text where a list belongs
    would load, look alive, and never report a real outage."""
    if not isinstance(got[LOGIN], str) or not got[LOGIN]:
        return LOGIN
    target = got["PHONE_RING_TARGET"]
    if (not isinstance(target, dict) or set(target) != {"project", "checks"}
            or not isinstance(target["project"], str) or not target["project"]):
        return "PHONE_RING_TARGET"
    for key, checks in (("PHONE_RING_TARGET", target["checks"]),
                        ("PHONE_SELF_CHECKS", got["PHONE_SELF_CHECKS"])):
        if not isinstance(checks, list) or not checks:
            return key
        for c in checks:
            if not isinstance(c, dict) or not isinstance(c.get("name"), str):
                return key
            if c.get("kind") == "http":
                good = str(c.get("url")).startswith(("https://", "http://"))
            else:
                good = (c.get("kind") == "tcp" and type(c.get("port")) is int
                        and isinstance(c.get("host"), str))
            if not good:
                return key
    urls = got["PHONE_CONTROL_URLS"]
    if (not isinstance(urls, list) or not urls
            or not all(str(u).startswith("https://") for u in urls)):
        return "PHONE_CONTROL_URLS"
    return None


def read_settings(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise Refused(f"can't open {path.name}: {type(e).__name__}") from None
    st = os.fstat(fd)  # the opened file, not the name
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise Refused(f"{path.name} is not a plain file")
    with os.fdopen(fd, encoding="utf-8") as f:
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused(f"{path.name} must belong to this user and be "
                          "closed to everyone else (chmod 600)")
        try:
            got = json.load(f)
        except ValueError:
            raise Refused(f"{path.name} is not valid JSON") from None
    if not isinstance(got, dict) or set(got) != {LOGIN, *JSON_KEYS}:
        raise Refused(f"{path.name} must hold exactly: "
                      + ", ".join((LOGIN, *JSON_KEYS)))
    wrong = check_shape(got)
    if wrong:
        raise Refused(f"{path.name} has an empty or wrong {wrong}")
    return {LOGIN: got[LOGIN], **{k: json.dumps(got[k]) for k in JSON_KEYS}}


def child_env(settings: dict, root: Path) -> dict:
    env = {**os.environ, **settings}
    env.setdefault("PGSSLMODE", "require")  # the login's own sslmode wins
    lib = root / "lib"
    if lib.is_dir():
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            p for p in (str(lib), env.get("LD_LIBRARY_PATH")) if p)
    return env


def take_lock(path: Path) -> int:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refused("a watcher is already running") from None
    return fd


def trim(path: Path) -> None:
    """Keep the newest part. Writers append, so they carry on after it."""
    with open(path, "r+b") as f:
        if f.seek(0, os.SEEK_END) <= LOG_MAX:
            return
        f.seek(-LOG_KEEP, os.SEEK_END)
        tail = f.read().split(b"\n", 1)[-1]
        f.seek(0)
        f.truncate()
        f.write(tail)


def mark(path: Path):
    """Changes whenever the file is edited or replaced."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def halt(child) -> None:
    child.terminate()
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def watch(child, settings: Path, used: dict, seen, log_path: Path, say,
          poll: float) -> bool:
    """Until the watcher ends. True if it was stopped for new settings."""
    size, since = -1, time.monotonic()  # a clock that stops in deep sleep
    while True:
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(poll)
        if child.poll() is not None:
            return False
        now = mark(settings)
        if now != seen:
            seen = now
            try:
                changed = read_settings(settings) != used
            except Refused as e:
                say(f"still on the old settings: {e}")
                changed = False
            if changed:
                say("settings replaced")
                halt(child)
                return True
        with contextlib.suppress(OSError):
            trim(log_path)
            if log_path.stat().st_size != size:
                size, since = log_path.stat().st_size, time.monotonic()
        if time.monotonic() - since > QUIET_S:
            say("the watcher went quiet")
            halt(child)
            return False


def keep_running(root: Path = ROOT, watcher: Path = WATCHER,
                 first_wait: float = FIRST_WAIT_S, poll: float = 30) -> None:
    lock = take_lock(root / "watcher.lock")
    log_path = root / "watcher.log"
    log = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

    def say(msg):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with contextlib.suppress(OSError):  # a full disk must not stop it
            os.write(log, f"[phone-start] {stamp} {msg}\n".encode())
        with contextlib.suppress(OSError, ValueError):
            print(f"[phone-start] {msg}", file=sys.stderr, flush=True)

    child = None

    def stop(signum, _frame):
        if child and child.poll() is None:
            child.terminate()
        say("told to stop")
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # a closed terminal

    settings = root / "phone-settings.json"
    wait = first_wait
    while True:
        began = time.monotonic()
        replaced = False
        try:
            seen = mark(settings)  # before reading, so no edit is missed
            used = read_settings(settings)
        except Refused as e:
            say(f"not started: {e}")
        else:
            try:
                child = subprocess.Popen(
                    [sys.executable, "-u", str(watcher)],
                    env=child_env(used, root), cwd=root,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    pass_fds=(lock,))
            except OSError as e:
                say(f"not started: {type(e).__name__}")
            else:
                say("watcher started")
                replaced = watch(child, settings, used, seen, log_path, say,
                                 poll)
                say(f"watcher stopped, code {child.returncode}")
        if replaced or time.monotonic() - began > STEADY_S:
            wait = first_wait
        say(f"trying again in {wait:g}s")
        time.sleep(wait)
        wait = min(wait * 2, LONGEST_WAIT_S)


def main() -> None:
    try:
        keep_running()
    except Refused as e:
        sys.exit(f"[phone-start] not started: {e}")


if __name__ == "__main__":
    main()
