"""The phone watcher against a real Postgres and the real center code.

Needs HOLOCI_MESH_TEST_DSN: a superuser login on a THROWAWAY server (it
makes and drops its own database, and creates roles). Without it the
store tests are skipped, and a skip is not a pass.
"""
import json
import os
import secrets
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RIDE, PHONE = "example-ride", "phone"
os.environ["HOLOCI_CENTER_RING"] = json.dumps(
    {"own_project": "example-hub", "voice_of": {RIDE: PHONE}})
sys.path[:0] = [str(HERE), str(ROOT / "center"), str(ROOT / "mesh")]

psycopg = pytest.importorskip("psycopg")
import center  # noqa: E402
import migration_m1  # noqa: E402
import migration_rls  # noqa: E402
import phone_watcher as pw  # noqa: E402
from psycopg.conninfo import make_conninfo  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

ADMIN = os.environ.get("HOLOCI_MESH_TEST_DSN")
needs_store = pytest.mark.skipif(not ADMIN, reason="HOLOCI_MESH_TEST_DSN not set")
ROLE = "phone_watcher_1"
LOGIN_WORD = secrets.token_hex(12)  # new each run, for throwaway roles


class Site:
    """A local web server that can be up, sick, or unreachable."""

    def __init__(self):
        site = self
        self.code, self.hits = 200, 0

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                site.hits += 1
                self.send_response(site.code)
                self.end_headers()
                self.wfile.write(b'{"ok": true, "ip": "203.0.113.9"}')

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/health"
        threading.Thread(target=self.srv.serve_forever, args=(0.02,),
                         daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def sites():
    made = {"ride": Site(), "center": Site(), "control": Site()}
    yield made
    for s in made.values():
        s.close()


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    """One fresh database with the repo's own schema, tenant step and
    row-level security on, then this node's two functions."""
    name = "phone_test_" + uuid.uuid4().hex[:8]
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(ADMIN, dbname=name)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as c:
        c.execute((ROOT / "mesh/schema.sql").read_text(encoding="utf-8"))
        # the tenant step reads a deployment's config.json; none here
        cfg = tmp_path_factory.mktemp("cfg")
        (cfg / "config.json").write_text('{"repos": []}')
        migration_m1.HOLOCI = str(cfg)
        migration_m1.apply(c)
        c.execute("INSERT INTO tenants(tenant_id, kind, display_name, "
                  "created_by) VALUES ('example', 'house', 'example', 'test') ON CONFLICT DO NOTHING")
        migration_rls.apply_schema(c)
        migration_rls.enable(c)
        c.execute((HERE / "phone_role.sql").read_text(encoding="utf-8"))
        c.execute(f"ALTER ROLE {ROLE} LOGIN PASSWORD '{LOGIN_WORD}'")
        c.execute(f"ALTER ROLE node_example_1 LOGIN PASSWORD '{LOGIN_WORD}'")
    yield dsn
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def db(base, monkeypatch):
    with psycopg.connect(base, autocommit=True, row_factory=dict_row) as c:
        c.execute("TRUNCATE events, nodes, watcher_logins CASCADE")
        for node, prof, role in [
                ("baby-ride-1", {"kind": "baby", "project": RIDE}, None),
                ("example-1", {"kind": "suite"}, "node_example_1"),
                ("phone-1", {"kind": "baby", "project": PHONE,
                             "ring_target": RIDE}, None)]:
            c.execute("INSERT INTO nodes(node_id, class, enrolled_by, status, "
                      "suite_profile, store_role, tenant_id) VALUES "
                      "(%s, 'house', 'test', 'advisory', %s, %s, 'example')",
                      [node, json.dumps(prof), role])
        c.execute("INSERT INTO watcher_logins VALUES (%s, 'phone-1', %s)",
                  [ROLE, RIDE])
        monkeypatch.setenv("HOLOCI_MESH_DSN", make_conninfo(
            base, user=ROLE, password=LOGIN_WORD))
        yield c


def ride_says(db, ok=True):
    """The Ride's own baby, reporting from inside."""
    db.execute("UPDATE nodes SET last_seen = now() WHERE node_id='baby-ride-1'")
    center.store.record_event(db, "baby_report", {
        "node": "baby-ride-1", "checks": [{"surface": "inside", "ok": ok}],
        "all_ok": ok}, "baby-ride-1")


def board(db):
    # a moment passes before the center looks: it reads an age of exactly
    # 0.0 s as "no age" (`age_s(...) or 1e9`), and these tests are that fast
    db.execute("UPDATE events SET at = at - interval '2 seconds'")
    return {r["node"]: r for r in center.compute_round(db, None)[0]["babies"]}


def filed(db, kind="baby_crosscheck"):
    return db.execute("SELECT node_id, payload FROM events WHERE kind=%s "
                      "ORDER BY id", [kind]).fetchall()


def watcher(sites, **kw):
    kw.setdefault("sleep", lambda s: None)
    return pw.Watcher(
        {"project": RIDE, "checks": [
            {"kind": "http", "name": "ride health", "url": sites["ride"].url}]},
        [{"kind": "http", "name": "center health", "url": sites["center"].url}],
        [sites["control"].url], **kw)


# ---- what the center sees

@needs_store
def test_center_pair_goes_from_no_pair_to_agree(db, sites):
    ride_says(db)
    before = board(db)["baby-ride-1"]["agreement"]
    assert before["state"] == "no_pair"
    w = watcher(sites)
    assert w.report() == "filed all_ok=True"
    assert w.crosscheck() == "filed all_ok=True"
    now = board(db)
    assert now["baby-ride-1"]["agreement"]["state"] == "agree"
    assert now["baby-ride-1"]["agreement"]["voice_node"] == "phone-1"
    assert now["phone-1"]["silence"] == "green"
    assert now["phone-1"]["status"] == "advisory"


@needs_store
def test_ride_down_and_phone_online_is_filed_as_a_failure(db, sites):
    ride_says(db)
    sites["ride"].code = 503
    assert watcher(sites).crosscheck() == "filed all_ok=False"
    assert board(db)["baby-ride-1"]["agreement"]["state"] == "disagreement"


@needs_store
def test_one_lost_request_is_not_an_outage(db, sites):
    sites["ride"].code = 503
    w = watcher(sites, sleep=lambda s: setattr(sites["ride"], "code", 200))
    assert w.crosscheck() == "filed all_ok=True"


# ---- own network

@needs_store
def test_phone_offline_files_nothing_against_the_ride(db, sites):
    sites["ride"].close(), sites["control"].close()
    w = watcher(sites)
    try:
        assert w.crosscheck() == "own network in doubt"
        assert filed(db) == []
    finally:
        sites["ride"], sites["control"] = Site(), Site()


@needs_store
def test_signal_dropping_during_the_second_try_files_nothing(db, sites):
    sites["ride"].code = 503
    w = watcher(sites)
    answers = iter([True, False])
    w.online = lambda: next(answers)
    assert w.crosscheck() == "own network in doubt"
    assert filed(db) == []


# ---- sleep

@needs_store
def test_sleep_mid_round_is_dropped_by_the_phone(db, sites):
    now = [0.0]

    def check(chk):
        now[0] += 3600
        return pw.baby.run_check(chk)

    assert watcher(sites, clock=lambda: now[0],
                   check=check).crosscheck() == "round too old"
    assert filed(db) == []


@needs_store
def test_store_refuses_an_old_round_even_if_the_phone_does_not(db, sites):
    w = watcher(sites)
    w.heartbeat = lambda: db.execute(
        "SELECT now() - interval '121 seconds' AS t").fetchone()["t"]
    assert w.crosscheck() == "not filed"
    w.heartbeat = lambda: db.execute(
        "SELECT now() + interval '1 hour' AS t").fetchone()["t"]
    assert w.crosscheck() == "not filed"
    assert filed(db) == []


# ---- store away and back

@needs_store
def test_store_away_then_back_files_only_a_fresh_look(db, sites, monkeypatch):
    good = os.environ["HOLOCI_MESH_DSN"]
    w = watcher(sites)
    monkeypatch.setenv("HOLOCI_MESH_DSN", "postgresql://x@127.0.0.1:1/x")
    sites["ride"].code = 503
    w.run(ticks=1)
    assert w.crosscheck() == "no store"
    monkeypatch.setenv("HOLOCI_MESH_DSN", good)
    sites["ride"].code = 200
    assert w.crosscheck() == "filed all_ok=True"
    assert [e["payload"]["all_ok"] for e in filed(db)] == [True]


@needs_store
def test_store_lost_mid_round_is_not_sent_later(db, sites, monkeypatch):
    good = os.environ["HOLOCI_MESH_DSN"]

    def check(chk):
        monkeypatch.setenv("HOLOCI_MESH_DSN", "postgresql://x@127.0.0.1:1/x")
        return pw.baby.run_check(chk)

    w = watcher(sites, check=check)
    assert w.crosscheck() == "not filed"
    monkeypatch.setenv("HOLOCI_MESH_DSN", good)
    assert w.heartbeat() is not None
    assert filed(db) == []


def test_loop_keeps_its_times_and_survives_a_broken_round(sites):
    now, seen = [0.0], []
    w = watcher(sites, clock=lambda: now[0],
                sleep=lambda s: now.__setitem__(0, now[0] + s))
    w.heartbeat = lambda: seen.append(("beat", now[0]))
    w.crosscheck = lambda: seen.append(("cross", now[0]))

    def broken():
        seen.append(("report", now[0]))
        raise RuntimeError("boom")

    w.report = broken
    w.run(ticks=121)  # ten minutes
    at = lambda k: [t for n, t in seen if n == k]
    assert at("beat") == [0, 120, 240, 360, 480, 600]
    assert at("report") == [0, 300, 600]
    assert at("cross") == [150, 450]


# ---- a stolen login

def as_phone():
    return psycopg.connect(os.environ["HOLOCI_MESH_DSN"], autocommit=True,
                           row_factory=dict_row)


@needs_store
@pytest.mark.parametrize("sql", [
    "UPDATE nodes SET status='trusted' WHERE node_id='phone-1'",
    "UPDATE nodes SET last_seen=now() WHERE node_id='baby-ride-1'",
    "INSERT INTO events(kind, node_id, payload) "
    "VALUES ('baby_report', 'baby-ride-1', '{}')",
    "DELETE FROM events",
    "UPDATE roles SET holder='phone-1'",
    "INSERT INTO results(repo, sha, verdict) VALUES ('r', 's', 'green')",
    "SET ROLE postgres",
    "SET SESSION AUTHORIZATION postgres",
    "SET ROLE tenant_example",
    "SET ROLE node_example_1",
])
def test_stolen_login_cannot_act(db, sql):
    with as_phone() as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute(sql)


@needs_store
def test_stolen_login_can_read_no_table(db):
    names = [r["t"] for r in db.execute(
        "SELECT tablename AS t FROM pg_tables WHERE schemaname='public'")]
    assert {"nodes", "events", "role_tenants"} <= set(names)
    with as_phone() as c:
        for t in names:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(f'SELECT * FROM public."{t}"')


@needs_store
def test_stolen_login_cannot_file_as_another_node_or_project(db):
    ok = {"checks": [{"surface": "x", "kind": "http", "ok": True}],
          "all_ok": True}
    bad = [
        ("baby_report", {**ok, "node": "baby-ride-1"}),
        ("baby_report", {**ok, "target_project": RIDE}),
        ("baby_crosscheck", ok),
        ("baby_crosscheck", {**ok, "target_project": "example-hub"}),
        ("center_board", ok), ("baby_movement", ok), (None, ok),
        ("baby_report", {**ok, "location": "home"}),
        ("baby_report", {"checks": [{"ok": True, "ip": "203.0.113.9"}],
                         "all_ok": True}),
        ("baby_report", {"checks": ["x"], "all_ok": True}),
        ("baby_report", {"checks": [], "all_ok": "yes"}),
        ("baby_report", {"checks": [{"surface": "x" * 9000}], "all_ok": True}),
        ("baby_report", []), ("baby_report", None),
    ]
    with as_phone() as c:
        for kind, payload in bad:
            with pytest.raises(psycopg.errors.RaiseException):
                c.execute("SELECT public.phone_file_report"
                          "(%s, clock_timestamp(), %s::jsonb)",
                          [kind, json.dumps(payload)])
        with pytest.raises(psycopg.errors.RaiseException):
            c.execute("SELECT public.phone_file_report('baby_report', NULL, %s)",
                      [json.dumps(ok)])
    assert db.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 0


@needs_store
def test_flooding_and_a_suspended_node_are_refused(db, sites):
    w = watcher(sites)
    assert w.crosscheck() == "filed all_ok=True"
    assert w.crosscheck() == "not filed"
    db.execute("UPDATE nodes SET status='suspended' WHERE node_id='phone-1'")
    assert w.heartbeat() is None
    assert len(filed(db)) == 1


@needs_store
def test_other_logins_cannot_call_the_phone_functions(db, base):
    dsn = make_conninfo(base, user="node_example_1", password=LOGIN_WORD)
    with psycopg.connect(dsn, autocommit=True) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT public.phone_heartbeat()")


@needs_store
def test_why_the_narrow_login_exists(db, base):
    """The repo's example node role CAN promote itself."""
    dsn = make_conninfo(base, user="node_example_1", password=LOGIN_WORD)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("UPDATE nodes SET status='trusted' WHERE node_id='example-1'")
    assert db.execute("SELECT status FROM nodes WHERE node_id='example-1'"
                      ).fetchone()["status"] == "trusted"


@needs_store
def test_the_checker_can_get_its_own_login_later(db, sites):
    """Same enrollment, second login: the watcher is not disturbed, and
    its own reach does not grow."""
    db.execute("UPDATE nodes SET store_role='node_example_1' "
               "WHERE node_id='phone-1'")
    assert watcher(sites).crosscheck() == "filed all_ok=True"
    assert filed(db)[0]["node_id"] == "phone-1"
    with as_phone() as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT * FROM work")


@needs_store
def test_a_login_with_no_row_is_nobody(db, sites):
    db.execute("DELETE FROM watcher_logins")
    assert watcher(sites).heartbeat() is None


# ---- privacy

@needs_store
def test_filed_events_hold_only_the_short_list(db, sites):
    w = watcher(sites)
    w.target["checks"][0]["pick"] = ["ip"]
    w.report(), w.crosscheck()
    for kind in ("baby_report", "baby_crosscheck"):
        [e] = filed(db, kind)
        assert e["node_id"] == e["payload"]["node"] == "phone-1"
        assert set(e["payload"]) <= {"node", "self", "checks", "all_ok",
                                     "target_project"}
        assert e["payload"]["self"] == {}
        for c in e["payload"]["checks"]:
            assert set(c) <= set(pw.FIELDS) | {"error"}
        assert "203.0.113.9" not in json.dumps(e["payload"])


def test_errors_are_filed_by_type_only():
    got = pw.public_facts({"surface": "s", "ok": False, "resolved": ["10.0.0.2"],
                           "error": "OSError: no route from 192.168.1.20"})
    assert got == {"surface": "s", "ok": False, "error": "OSError"}


def test_bad_config_stops_at_the_start():
    good = [{"kind": "http", "name": "x", "url": "http://x"}]
    for target, mine, controls in [
            ([{"kind": "dns", "name": "x", "host": "x"}], good, ["http://c"]),
            ([], good, ["http://c"]), (good, [], ["http://c"]),
            (good, good, [])]:
        with pytest.raises(ValueError):
            pw.Watcher({"project": "p", "checks": target}, mine, controls)
