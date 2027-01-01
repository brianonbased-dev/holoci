#!/usr/bin/env python3
"""What code under test is allowed to see (2026-12-31).

Suites run a pull request's own code. That code must not reach the
gate's credentials: the GitHub token, the store DSN, or the egress
proxy URL. Three separate doors, each closed here:

1. The environment handed to the suite is an allowlist, never a copy
   of the gate's. A suite that needs more names it in its config
   "env" block; HOLOCI_* names are refused there.
2. The gate's own environment stays readable through /proc after it
   is withheld, so the gate marks itself non-dumpable before any
   suite starts. That closes /proc to code running as the same user.
3. Root reads everything, so a gate running as root never runs a
   suite as root: it runs as HOLOCI_SUITE_USER (default "nobody").
   If that user cannot run the suite, the suite is refused and the
   head is ungradeable. There is no switch back to root.

Bounds. Run as a normal user, the gate shares that user with the
tests: any key file, or any other process, that user can read is
still readable. Give the gate its own machine user, or run it as root
so door 3 applies. Doors 2 and 3 are Linux mechanisms. Nothing here
limits the network, or processes a suite leaves running.

Stdlib only.
"""
import contextlib
import ctypes
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ALLOWED = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE",
           "TZ", "TMPDIR", "TERM", "VIRTUAL_ENV", "LD_LIBRARY_PATH",
           "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE"}
PR_SET_DUMPABLE = 4


class SuiteRefused(Exception):
    """The suite must not run: its isolation could not be set up."""


def build_env(tree_dir, extra=None, base=None):
    base = os.environ if base is None else base
    env = {k: v for k, v in base.items()
           if k in ALLOWED or k.startswith("LC_")}
    for k, v in (extra or {}).items():
        if k.upper().startswith("HOLOCI_"):
            raise SuiteRefused(f"suite env may not set {k}")
        env[k] = str(v)
    env["PYTHONPATH"] = str(tree_dir)
    return env


def seal_process():
    """Make this process's /proc entries unreadable to its own user."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise SuiteRefused("could not seal the gate's process "
                           f"(errno {ctypes.get_errno()})")


def suite_user():
    """The user suites run as, or None to keep the gate's own (only
    ever when the gate is not root)."""
    if os.geteuid() != 0:
        return None
    name = os.environ.get("HOLOCI_SUITE_USER") or "nobody"
    try:
        user = pwd.getpwnam(name)
    except KeyError:
        raise SuiteRefused(f"suite user {name} does not exist") from None
    if user.pw_uid == 0:
        raise SuiteRefused(f"suite user {name} is root")
    return user


def _give(tree_dir, user):
    """Hand the checkout to the suite user. Contents before their
    directory, root last, links never followed. A tree already handed
    over (a later suite or guard in the same run) is left alone."""
    tree_dir = Path(tree_dir)
    if tree_dir.stat().st_uid == user.pw_uid:
        return
    ids = (user.pw_uid, user.pw_gid)
    for here, dirs, files in os.walk(tree_dir, topdown=False):
        for name in files + dirs:
            os.chown(os.path.join(here, name), *ids, follow_symlinks=False)
    os.chown(tree_dir, *ids)


@contextlib.contextmanager
def isolated(tree_dir, python, extra=None):
    """Yield the subprocess arguments a suite must be started with.
    Raises SuiteRefused when the isolation cannot be given."""
    env = build_env(tree_dir, extra)
    seal_process()
    user = suite_user()
    if user is None:
        yield {"env": env}
        return
    _give(tree_dir, user)
    # Its own home and temp folder: the gate's are not readable to it.
    home = tempfile.mkdtemp(prefix="suite-home-", dir=Path(tree_dir).parent)
    try:
        os.chown(home, user.pw_uid, user.pw_gid)
        env.update(HOME=home, TMPDIR=home, USER=user.pw_name,
                   LOGNAME=user.pw_name)
        kwargs = {"env": env, "user": user.pw_uid, "group": user.pw_gid,
                  "extra_groups": []}
        try:
            probe = subprocess.run(
                # By full path: the inherited cwd hides a closed parent.
                [python, "-c", "import os, pytest, sys; "
                               "os.listdir(sys.argv[1])",
                 os.path.abspath(tree_dir)],
                cwd=tree_dir, capture_output=True, text=True, timeout=60,
                **kwargs)
            why = (probe.stderr.strip().splitlines() or ["no output"])[-1] \
                if probe.returncode else None
        except (OSError, subprocess.TimeoutExpired) as e:
            why = f"{type(e).__name__}: {e}"
        if why:
            raise SuiteRefused(
                f"suite user {user.pw_name} cannot run pytest here: {why}")
        yield kwargs
    finally:
        shutil.rmtree(home, ignore_errors=True)
