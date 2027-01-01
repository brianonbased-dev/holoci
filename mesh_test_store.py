"""A throwaway Postgres for the mesh suites. Test support only.

`server()` yields a Server. When HOLOCI_MESH_TEST_DSN names a store,
that server is used: its database name must contain "shadow", and only
databases created here are touched there. Otherwise a private server is
started from the Postgres installed on this machine: no network port,
its own folder, removed afterwards. Raises Unavailable when there is
neither, and only then; a store that is named or installed but does not
work is an error, never a reason to skip.
"""
import contextlib
import glob
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


class Unavailable(Exception):
    """No Postgres to run the mesh suites on."""


def _postgres_bin():
    found = shutil.which("initdb")
    if found:
        return Path(found).resolve().parent
    dirs = glob.glob("/usr/lib/postgresql/*/bin/initdb")
    if not dirs:
        raise Unavailable(
            "no Postgres: install its server programs, or name a "
            "throwaway store in HOLOCI_MESH_TEST_DSN")
    return Path(max(dirs, key=lambda p: [
        int(n) for n in re.findall(r"\d+", p)])).parent


@contextlib.contextmanager
def _local_server():
    bin_dir = _postgres_bin()
    # A short path of our own: unix socket paths have a low limit.
    home = tempfile.mkdtemp(prefix="hcpg-", dir="/tmp")
    who = {}
    if os.geteuid() == 0:   # Postgres refuses to run as root
        import pwd
        nobody = pwd.getpwnam("nobody")
        os.chown(home, nobody.pw_uid, nobody.pw_gid)
        who = {"user": nobody.pw_uid, "group": nobody.pw_gid,
               "extra_groups": []}
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
           "HOME": home}

    def run(*command):
        log = Path(home, "log")
        r = subprocess.run([str(c) for c in command], cwd=home, env=env,
                           stdin=subprocess.DEVNULL, timeout=120,
                           stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, **who)
        if r.returncode:
            raise RuntimeError(
                f"{command[0]} failed: {r.stdout[-2000:]}"
                + (log.read_text()[-2000:] if log.exists() else ""))

    try:
        run(bin_dir / "initdb", "-D", f"{home}/data", "-A", "trust",
            "-U", "postgres", "-E", "UTF8", "--no-sync")
        try:
            run(bin_dir / "pg_ctl", "-D", f"{home}/data", "-w",
                "-l", f"{home}/log", "-o",
                f"-k {home} -c listen_addresses='' -c fsync=off", "start")
            yield f"host={home} user=postgres dbname=postgres"
        finally:
            if Path(home, "data", "postmaster.pid").exists():
                run(bin_dir / "pg_ctl", "-D", f"{home}/data", "-w",
                    "-m", "immediate", "stop")
    finally:
        shutil.rmtree(home, ignore_errors=True)


class Server:
    def __init__(self, dsn, work_dir):
        self.dsn = dsn
        self.id = secrets.token_hex(4)
        self.databases = []
        self.roles = (f"gate_{self.id}_group", f"gate_{self.id}_node")
        # The suites read config.json beside the code, and that file
        # may not stand in the repository: run them on a copy.
        self.tree = Path(work_dir, "tree")
        shutil.copytree(ROOT, self.tree, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", ".pytest_cache", "runs", "config.json",
            "state.json"))
        shutil.copy(ROOT / "config.example.json",
                    self.tree / "config.json")
        (self.tree / "state.json").write_text(json.dumps({"repos": {}}))

    def _sql(self, statement, dbname=None):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True,
                             **({"dbname": dbname} if dbname else {})) as c:
            c.execute(statement)

    def _create(self, name, template=None):
        self._sql(f'CREATE DATABASE "{name}"'
                  + (f' TEMPLATE "{template}"' if template else ""))
        self.databases.append(name)

    def run(self, script, database, timeout=300):
        """Run one script of the copied tree on `database`."""
        from psycopg.conninfo import make_conninfo
        env = dict(os.environ)
        env["HOLOCI_MESH_DSN"] = make_conninfo(self.dsn, dbname=database)
        env["HOLOCI_FAULT_SUITE_OUT"] = str(self.tree / "results" / database)
        return subprocess.run(
            [sys.executable, *script], cwd=self.tree, env=env,
            capture_output=True, text=True, timeout=timeout)

    def build(self):
        """The schema, made by the repository's own migrations."""
        self.template = f"holoci_shadow_{self.id}"
        self._create(self.template)
        group, node = self.roles
        spec = {"house_group": group, "groups": [(group, "house")],
                "node_roles": [(node, group, "house", None)]}
        rls = ("import sys; sys.path.insert(0, 'mesh'); "
               "import migration_rls as m, store; "
               f"m.apply_schema(store.connect(), spec={spec!r})")
        for script in (["mesh/init_store.py"], ["mesh/migration_m1.py"],
                       ["-c", rls], ["mesh/migration_step4.py"]):
            r = self.run(script, self.template)
            if r.returncode:
                raise RuntimeError(f"{script[0]} failed on a fresh store:\n"
                                   f"{r.stdout[-2000:]}{r.stderr[-3000:]}")

    def fresh_database(self):
        name = f"holoci_shadow_{self.id}_{len(self.databases)}"
        self._create(name, self.template)
        return name

    def drop(self):
        for name in reversed(self.databases):
            self._sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        for role in reversed(self.roles):
            self._sql(f'DROP ROLE IF EXISTS "{role}"')


@contextlib.contextmanager
def server(work_dir):
    named = os.environ.get("HOLOCI_MESH_TEST_DSN")
    if named:
        from psycopg.conninfo import conninfo_to_dict
        db = conninfo_to_dict(named).get("dbname") or ""
        if "shadow" not in db:
            raise RuntimeError(
                "HOLOCI_MESH_TEST_DSN must name a throwaway store: its "
                f'database name must contain "shadow", got "{db}"')
        source = contextlib.nullcontext(named)
    else:
        source = _local_server()
    with source as dsn:
        s = Server(dsn, work_dir)
        try:
            s.build()
            yield s
        finally:
            s.drop()
