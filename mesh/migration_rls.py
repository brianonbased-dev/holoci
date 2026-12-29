#!/usr/bin/env python3
"""RLS enforcement increment — the decided binding, landed
(RLS-CHECK-M1.md decisions 1–2 + five bounds; RLS-GRADE-M1.md
concurring + the map-read-path bound; BUILD-RLS-ENFORCEMENT.md
carries the mechanics and the rollback act).

What this module builds, in the target schema (default public):

- `claims.tenant_id` / `agreements.tenant_id`: NOT NULL, no
  default, FK to tenants, backfilled from the work row; a
  BEFORE INSERT OR UPDATE trigger re-derives the value from
  the work row on every write, so a mismatched tenant cannot
  be stored by any writer (Decision 2's transactional fill,
  made unconditional).
- `role_tenants(role_name, tenant_id)`: the role->tenant map.
  The operator alone writes it (no grants to tenant roles,
  REVOKE ALL from PUBLIC).
- `holoci_current_tenant()`: SECURITY DEFINER, STABLE, no
  parameter; returns the map entry for SESSION_USER (the
  authenticated identity — CURRENT_USER inside a definer
  function is the owner, and SET ROLE never moves
  SESSION_USER). The only read path to the map.
- Roles per spec: one NOLOGIN group role per tenant; node
  roles (NOLOGIN) as members; map entries for group + nodes;
  `nodes.store_role` named for live node roles.
- Grants on the group roles (the policy set is the second
  gate): tenant tables DML per the record's table; baselines
  SELECT only; registry SELECT only; events SELECT+INSERT;
  roles SELECT (the house group also INSERT/UPDATE/DELETE).
- Policies: one isolation policy per tenant-bearing table
  (tenant match OR the operator disjunct, both directions);
  events reads operator-only, appends for mapped roles; the
  roles table's pause row readable by mapped roles, lease rows
  for the house group + operator.

`apply_schema()` does everything EXCEPT enabling RLS (policies
are inert until enabled), so the landing can verify roles and
map entries by read-back before any policy bites (the review's
ordering condition A). `enable()` flips all eleven tables in
one transaction. `rollback()` is the act stated in the build
record, rehearsed on the scratch schema before the live run.

Idempotent throughout (check-then-act / DROP IF EXISTS), so a
re-run converges instead of erroring. DSN from HOLOCI_MESH_DSN
only, as everywhere in this tree.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

OPERATOR = "postgres"

TENANT_TABLES = ("work", "results", "baselines", "nodes",
                 "claims", "agreements", "installations",
                 "tenant_repos")
ALL_TABLES = TENANT_TABLES + ("tenants", "events", "roles")

# Grants riding on every tenant group role. The policies are
# the second gate; baselines/registry carry no write grant at
# all (bound 3 / bound 1).
GROUP_GRANTS = [
    ("work", "SELECT, INSERT, UPDATE"),
    ("claims", "SELECT, INSERT, UPDATE, DELETE"),
    ("results", "SELECT, INSERT, UPDATE"),
    ("baselines", "SELECT"),
    ("nodes", "SELECT, UPDATE"),
    ("agreements", "SELECT, INSERT"),
    ("tenants", "SELECT"),
    ("installations", "SELECT"),
    ("tenant_repos", "SELECT"),
    ("events", "SELECT, INSERT"),
    ("roles", "SELECT"),
]
OPERATOR_EXTRA_GRANTS = [("roles", "INSERT, UPDATE, DELETE")]
SEQUENCES = ("results_id_seq", "agreements_id_seq", "events_id_seq")

# EXAMPLE SEED — substitute your own tenant and node names
# before running. Seed data is deployment data: it is
# exemplified here, never carried from any live store. The
# migration's mechanics are unchanged.
EXAMPLE_SPEC = {
    "house_group": "tenant_example",
    "groups": [("tenant_example", "example")],
    "node_roles": [
        ("node_example_1", "tenant_example", "example", "example-1"),
    ],
}


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _role_exists(cur, name: str) -> bool:
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [name])
    return cur.fetchone() is not None


def _ensure_role(cur, name: str) -> None:
    if not _role_exists(cur, name):
        cur.execute(f"CREATE ROLE {_q(name)} NOLOGIN")


def ddl_columns_and_fill(schema: str) -> list[str]:
    s = _q(schema)
    return [
        f"ALTER TABLE {s}.claims "
        "ADD COLUMN IF NOT EXISTS tenant_id text",
        f"ALTER TABLE {s}.agreements "
        "ADD COLUMN IF NOT EXISTS tenant_id text",
        # Backfill from the work row (the claim/work pair).
        f"UPDATE {s}.claims c SET tenant_id = w.tenant_id "
        f"FROM {s}.work w WHERE w.repo = c.repo AND w.sha = c.sha "
        "AND c.tenant_id IS NULL",
        f"UPDATE {s}.agreements a SET tenant_id = w.tenant_id "
        f"FROM {s}.work w WHERE w.repo = a.repo AND w.sha = a.sha "
        "AND a.tenant_id IS NULL",
        f"""DO $$ BEGIN
              IF EXISTS (SELECT 1 FROM {s}.claims
                          WHERE tenant_id IS NULL)
                 OR EXISTS (SELECT 1 FROM {s}.agreements
                             WHERE tenant_id IS NULL) THEN
                RAISE EXCEPTION 'tenant backfill incomplete';
              END IF;
            END $$""",
        f"ALTER TABLE {s}.claims ALTER COLUMN tenant_id SET NOT NULL",
        f"ALTER TABLE {s}.agreements ALTER COLUMN tenant_id SET NOT NULL",
        f"""DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_constraint
                              WHERE conname = 'claims_tenant_fk') THEN
                ALTER TABLE {s}.claims ADD CONSTRAINT claims_tenant_fk
                  FOREIGN KEY (tenant_id) REFERENCES {s}.tenants(tenant_id);
              END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_constraint
                              WHERE conname = 'agreements_tenant_fk') THEN
                ALTER TABLE {s}.agreements
                  ADD CONSTRAINT agreements_tenant_fk
                  FOREIGN KEY (tenant_id) REFERENCES {s}.tenants(tenant_id);
              END IF;
            END $$""",
        # The fill guarantee: whatever a writer supplies, the
        # stored tenant is the work row's, re-derived inside
        # the writing transaction.
        f"""CREATE OR REPLACE FUNCTION {s}.mesh_fill_tenant()
            RETURNS trigger LANGUAGE plpgsql AS $f$
            BEGIN
              SELECT tenant_id INTO NEW.tenant_id
                FROM {s}.work
               WHERE repo = NEW.repo AND sha = NEW.sha;
              IF NEW.tenant_id IS NULL THEN
                RAISE EXCEPTION
                  'no work row for % @ %', NEW.repo, NEW.sha;
              END IF;
              RETURN NEW;
            END $f$""",
        f"DROP TRIGGER IF EXISTS mesh_fill_tenant_claims ON {s}.claims",
        f"""CREATE TRIGGER mesh_fill_tenant_claims
              BEFORE INSERT OR UPDATE ON {s}.claims
              FOR EACH ROW EXECUTE FUNCTION {s}.mesh_fill_tenant()""",
        f"DROP TRIGGER IF EXISTS mesh_fill_tenant_agreements "
        f"ON {s}.agreements",
        f"""CREATE TRIGGER mesh_fill_tenant_agreements
              BEFORE INSERT OR UPDATE ON {s}.agreements
              FOR EACH ROW EXECUTE FUNCTION {s}.mesh_fill_tenant()""",
    ]


def ddl_map_and_lookup(schema: str) -> list[str]:
    s = _q(schema)
    return [
        f"""CREATE TABLE IF NOT EXISTS {s}.role_tenants (
              role_name text PRIMARY KEY,
              tenant_id text NOT NULL REFERENCES {s}.tenants(tenant_id)
            )""",
        f"REVOKE ALL ON {s}.role_tenants FROM PUBLIC",
        # The only read path: definer-owned, no parameter, keyed
        # on SESSION_USER. search_path pinned so the unqualified
        # table name resolves to this schema's map at run time.
        f"""CREATE OR REPLACE FUNCTION {s}.holoci_current_tenant()
            RETURNS text LANGUAGE sql STABLE SECURITY DEFINER
            SET search_path = {schema}, pg_catalog
            AS $f$
              SELECT tenant_id FROM role_tenants
               WHERE role_name = SESSION_USER
            $f$""",
        f"REVOKE ALL ON FUNCTION {s}.holoci_current_tenant() FROM PUBLIC",
        f"GRANT EXECUTE ON FUNCTION {s}.holoci_current_tenant() TO PUBLIC",
    ]


def policy_statements(schema: str, spec: dict) -> list[str]:
    s = _q(schema)
    fn = f"{s}.holoci_current_tenant()"
    iso = (f"(tenant_id = {fn} OR CURRENT_USER = '{OPERATOR}')")
    out = []
    for t in TENANT_TABLES:
        out += [
            f"DROP POLICY IF EXISTS tenant_isolation ON {s}.{_q(t)}",
            f"""CREATE POLICY tenant_isolation ON {s}.{_q(t)}
                  FOR ALL TO PUBLIC
                  USING {iso} WITH CHECK {iso}""",
        ]
    out += [
        # tenants: the key column is its own id.
        f"DROP POLICY IF EXISTS tenant_isolation ON {s}.tenants",
        f"""CREATE POLICY tenant_isolation ON {s}.tenants
              FOR ALL TO PUBLIC
              USING {iso} WITH CHECK {iso}""",
        # events: reads service-only; appends for mapped roles.
        f"DROP POLICY IF EXISTS events_read_operator ON {s}.events",
        f"""CREATE POLICY events_read_operator ON {s}.events
              FOR SELECT TO PUBLIC
              USING (CURRENT_USER = '{OPERATOR}')""",
        f"DROP POLICY IF EXISTS events_append_mapped ON {s}.events",
        f"""CREATE POLICY events_append_mapped ON {s}.events
              FOR INSERT TO PUBLIC
              WITH CHECK ({fn} IS NOT NULL
                          OR CURRENT_USER = '{OPERATOR}')""",
        # roles: the pause row readable by any mapped role (the
        # pause is global by design); lease rows for the house
        # group + operator only, in this increment.
        f"DROP POLICY IF EXISTS roles_pause_read ON {s}.roles",
        f"""CREATE POLICY roles_pause_read ON {s}.roles
              FOR SELECT TO PUBLIC
              USING (name = 'pause' AND ({fn} IS NOT NULL
                          OR CURRENT_USER = '{OPERATOR}'))""",
        f"DROP POLICY IF EXISTS roles_house_lease ON {s}.roles",
        f"""CREATE POLICY roles_house_lease ON {s}.roles
              FOR ALL TO {_q(spec['house_group'])}
              USING (true) WITH CHECK (true)""",
        f"DROP POLICY IF EXISTS roles_operator ON {s}.roles",
        f"""CREATE POLICY roles_operator ON {s}.roles
              FOR ALL TO PUBLIC
              USING (CURRENT_USER = '{OPERATOR}')
              WITH CHECK (CURRENT_USER = '{OPERATOR}')""",
    ]
    return out


def apply_schema(conn, schema: str = "public",
                 spec: dict = EXAMPLE_SPEC) -> dict:
    """Everything except ENABLE. One transaction for the table
    DDL; roles/grants/policies in a second (role DDL is
    transactional in Postgres, but the split keeps the phases
    readable and the read-back gate between them honest)."""
    s = _q(schema)
    evidence = {}
    with conn.transaction():
        with conn.cursor() as cur:
            for stmt in ddl_columns_and_fill(schema):
                cur.execute(stmt)
            for stmt in ddl_map_and_lookup(schema):
                cur.execute(stmt)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(f"GRANT USAGE ON SCHEMA {s} TO PUBLIC")
            for group, tenant in spec["groups"]:
                _ensure_role(cur, group)
                cur.execute(
                    f"INSERT INTO {s}.role_tenants(role_name, tenant_id) "
                    "VALUES (%s, %s) ON CONFLICT (role_name) DO NOTHING",
                    [group, tenant])
            for role, group, tenant, node_id in spec["node_roles"]:
                _ensure_role(cur, role)
                cur.execute(f"GRANT {_q(group)} TO {_q(role)}")
                cur.execute(
                    f"INSERT INTO {s}.role_tenants(role_name, tenant_id) "
                    "VALUES (%s, %s) ON CONFLICT (role_name) DO NOTHING",
                    [role, tenant])
                if node_id is not None:
                    cur.execute(
                        f"UPDATE {s}.nodes SET store_role = %s "
                        "WHERE node_id = %s", [role, node_id])
            for group, tenant in spec["groups"]:
                grants = list(GROUP_GRANTS)
                if group == spec["house_group"]:
                    grants += OPERATOR_EXTRA_GRANTS
                for table, privs in grants:
                    cur.execute(
                        f"GRANT {privs} ON {s}.{_q(table)} TO {_q(group)}")
                for seq in SEQUENCES:
                    cur.execute(
                        f"GRANT USAGE ON SEQUENCE {s}.{_q(seq)} "
                        f"TO {_q(group)}")
            for stmt in policy_statements(schema, spec):
                cur.execute(stmt)
            cur.execute(f"SELECT role_name, tenant_id FROM {s}.role_tenants "
                        "ORDER BY role_name")
            evidence["map"] = cur.fetchall()
    return evidence


def enable(conn, schema: str = "public") -> None:
    """The flip: all eleven tables in ONE transaction
    (the review's condition B — enforcement lands whole or not
    at all)."""
    s = _q(schema)
    with conn.transaction():
        with conn.cursor() as cur:
            for t in ALL_TABLES:
                cur.execute(
                    f"ALTER TABLE {s}.{_q(t)} ENABLE ROW LEVEL SECURITY")


def disable(conn, schema: str = "public") -> None:
    s = _q(schema)
    with conn.transaction():
        with conn.cursor() as cur:
            for t in ALL_TABLES:
                cur.execute(
                    f"ALTER TABLE {s}.{_q(t)} DISABLE ROW LEVEL SECURITY")


def rollback(conn, schema: str = "public",
             spec: dict = EXAMPLE_SPEC) -> None:
    """The rollback act from the build record, verbatim in
    substance — one transaction, the disables included, so the
    act lands whole or not at all. Events rows are append-only
    and stay."""
    s = _q(schema)
    with conn.transaction():
        with conn.cursor() as cur:
            for t in ALL_TABLES:
                cur.execute(
                    f"ALTER TABLE {s}.{_q(t)} DISABLE ROW LEVEL SECURITY")
            for t in TENANT_TABLES + ("tenants",):
                cur.execute(
                    f"DROP POLICY IF EXISTS tenant_isolation ON {s}.{_q(t)}")
            for p in ("events_read_operator", "events_append_mapped"):
                cur.execute(f"DROP POLICY IF EXISTS {p} ON {s}.events")
            for p in ("roles_pause_read", "roles_house_lease",
                      "roles_operator"):
                cur.execute(f"DROP POLICY IF EXISTS {p} ON {s}.roles")
            cur.execute(f"DROP TRIGGER IF EXISTS mesh_fill_tenant_claims "
                        f"ON {s}.claims")
            cur.execute(f"DROP TRIGGER IF EXISTS mesh_fill_tenant_agreements "
                        f"ON {s}.agreements")
            cur.execute(f"DROP FUNCTION IF EXISTS {s}.mesh_fill_tenant()")
            cur.execute(f"DROP FUNCTION IF EXISTS {s}.holoci_current_tenant()")
            cur.execute(f"ALTER TABLE {s}.claims DROP COLUMN IF EXISTS tenant_id")
            cur.execute(
                f"ALTER TABLE {s}.agreements DROP COLUMN IF EXISTS tenant_id")
            cur.execute(f"DROP TABLE IF EXISTS {s}.role_tenants")
            for role, group, tenant, node_id in spec["node_roles"]:
                if node_id is not None:
                    cur.execute(
                        f"UPDATE {s}.nodes SET store_role = NULL "
                        "WHERE node_id = %s", [node_id])
                cur.execute(f"REVOKE {_q(group)} FROM {_q(role)}")
            # A role holding grants cannot be dropped until the
            # grants go; DROP OWNED removes exactly the
            # privileges this increment granted (the roles own
            # no objects).
            for role, group, tenant, node_id in spec["node_roles"]:
                cur.execute(f"DROP OWNED BY {_q(role)}")
            for group, tenant in spec["groups"]:
                cur.execute(f"DROP OWNED BY {_q(group)}")
            for role, group, tenant, node_id in spec["node_roles"]:
                cur.execute(f"DROP ROLE IF EXISTS {_q(role)}")
            for group, tenant in spec["groups"]:
                cur.execute(f"DROP ROLE IF EXISTS {_q(group)}")


def verify_map(conn, schema: str = "public") -> list:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT role_name, tenant_id FROM {_q(schema)}.role_tenants "
            "ORDER BY role_name")
        return cur.fetchall()


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "apply"
    conn = store.connect()
    if mode == "apply":
        ev = apply_schema(conn)
        print(json.dumps({"map": ev["map"]}, indent=1, default=str))
    elif mode == "enable":
        enable(conn)
        print("RLS enabled on all tables")
    elif mode == "rollback":
        rollback(conn)
        print("rollback executed")
    else:
        raise SystemExit(f"unknown mode {mode}")
    conn.close()


if __name__ == "__main__":
    main()
