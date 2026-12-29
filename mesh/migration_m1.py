#!/usr/bin/env python3
"""M1 — the tenant dimension, additive (SERVICE-DESIGN.md §4, §7-M1).

New tables: tenants, installations, tenant_repos. A tenant_id
column lands on exactly the tables §4 names — work, results,
baselines, nodes — NOT NULL DEFAULT 'house' REFERENCES tenants, so
Build 1's whole world re-expresses as tenant = house, installation
= NULL (the PAT route) and every existing query, which never names
the column, behaves byte-identically. No renames, no drops, no
rewrites of existing rows; the only other write is one events row
(kind 'm1_tenant_dimension') carrying the before/after counts.

Idempotent: safe to re-apply (IF NOT EXISTS / ON CONFLICT DO
NOTHING throughout; the events row is written once).

Rollback (the additive shape's own reversibility; rehearsed on a
scratch schema before the live run — BUILD-M1M2.md):

    ALTER TABLE work DROP COLUMN tenant_id;  -- and results,
    ALTER TABLE results DROP COLUMN tenant_id;   baselines, nodes
    DROP TABLE tenant_repos; DROP TABLE installations;
    DROP TABLE tenants;
    DELETE FROM events WHERE kind = 'm1_tenant_dimension';

DSN from HOLOCI_MESH_DSN only, as everywhere in this tree.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

HOLOCI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOUSE = "house"

DDL = [
    # The house tenant exists before any FK can point at it.
    """CREATE TABLE IF NOT EXISTS tenants (
        tenant_id    text PRIMARY KEY,
        kind         text NOT NULL CHECK (kind IN ('house','outside')),
        display_name text NOT NULL,
        status       text NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active','suspended','retired')),
        created_at   timestamptz NOT NULL DEFAULT now(),
        created_by   text NOT NULL,
        payload      jsonb NOT NULL DEFAULT '{}'::jsonb
    )""",
    """INSERT INTO tenants(tenant_id, kind, display_name, created_by)
       VALUES ('house', 'house', 'House (operator tenant)',
               'systems-ops:m1')
       ON CONFLICT (tenant_id) DO NOTHING""",
    # Installations: the service-side record of a GitHub App
    # installation (§2). github_installation_id stays NULL until
    # M3 — the house rides the PAT route, installation = NULL.
    """CREATE TABLE IF NOT EXISTS installations (
        installation_id        text PRIMARY KEY,
        tenant_id              text NOT NULL REFERENCES tenants(tenant_id),
        github_installation_id bigint,
        account_login          text,
        account_type           text
            CHECK (account_type IN ('user','organization')),
        repo_selection         text NOT NULL DEFAULT 'selected'
            CHECK (repo_selection IN ('all','selected')),
        status                 text NOT NULL DEFAULT 'active'
            CHECK (status IN ('active','suspended','uninstalled')),
        installed_at           timestamptz NOT NULL DEFAULT now(),
        payload                jsonb NOT NULL DEFAULT '{}'::jsonb
    )""",
    """CREATE TABLE IF NOT EXISTS tenant_repos (
        tenant_id       text NOT NULL REFERENCES tenants(tenant_id),
        installation_id text REFERENCES installations(installation_id),
        repo            text NOT NULL,
        connected_at    timestamptz NOT NULL DEFAULT now(),
        connected_by    text NOT NULL,
        status          text NOT NULL DEFAULT 'connected'
            CHECK (status IN ('connected','disconnected')),
        PRIMARY KEY (tenant_id, repo)
    )""",
    # The dimension itself. PG fills existing rows from the
    # constant default; new rows written by pre-M1 code (which
    # never names the column) take it too — the invisibility
    # mechanism, and the reason no client file changes here.
    """ALTER TABLE work
         ADD COLUMN IF NOT EXISTS tenant_id text NOT NULL
           DEFAULT 'house' REFERENCES tenants(tenant_id)""",
    """ALTER TABLE results
         ADD COLUMN IF NOT EXISTS tenant_id text NOT NULL
           DEFAULT 'house' REFERENCES tenants(tenant_id)""",
    """ALTER TABLE baselines
         ADD COLUMN IF NOT EXISTS tenant_id text NOT NULL
           DEFAULT 'house' REFERENCES tenants(tenant_id)""",
    """ALTER TABLE nodes
         ADD COLUMN IF NOT EXISTS tenant_id text NOT NULL
           DEFAULT 'house' REFERENCES tenants(tenant_id)""",
    "CREATE INDEX IF NOT EXISTS work_tenant_idx ON work(tenant_id)",
    "CREATE INDEX IF NOT EXISTS results_tenant_idx ON results(tenant_id)",
    "CREATE INDEX IF NOT EXISTS nodes_tenant_idx ON nodes(tenant_id)",
    "CREATE INDEX IF NOT EXISTS baselines_tenant_idx "
    "ON baselines(tenant_id, repo)",
]

TABLES_COUNTED = ("work", "claims", "results", "nodes", "agreements",
                  "roles", "events", "baselines")


def _counts(cur) -> dict:
    out = {}
    for t in TABLES_COUNTED:
        cur.execute(f"SELECT COUNT(*) AS n FROM {t}")
        out[t] = cur.fetchone()["n"]
    return out


def apply(conn) -> dict:
    """Run the whole migration in ONE transaction. Returns the
    before/after evidence the build record carries."""
    with conn.transaction():
        with conn.cursor() as cur:
            before = _counts(cur)
            for stmt in DDL:
                cur.execute(stmt)
            # The house tenant's connected repos: the house config
            # is the record of what the PAT route gates today.
            config = json.load(open(os.path.join(HOLOCI, "config.json")))
            for repo_cfg in config["repos"]:
                cur.execute(
                    """INSERT INTO tenant_repos(tenant_id, installation_id,
                                                repo, connected_by)
                       VALUES ('house', NULL, %s, 'systems-ops:m1')
                       ON CONFLICT (tenant_id, repo) DO NOTHING""",
                    [repo_cfg["name"]],
                )
            after = _counts(cur)
            bound = {}
            for t in ("work", "results", "baselines", "nodes"):
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM {t} WHERE tenant_id = 'house'")
                bound[t] = cur.fetchone()["n"]
                cur.execute(
                    f"SELECT COUNT(*) AS n FROM {t} WHERE tenant_id <> 'house'")
                other = cur.fetchone()["n"]
                if other or bound[t] != after[t]:
                    raise RuntimeError(
                        f"tenant binding wrong on {t}: house={bound[t]} "
                        f"other={other} total={after[t]}")
            cur.execute("SELECT COUNT(*) AS n FROM events "
                        "WHERE kind = 'm1_tenant_dimension'")
            if cur.fetchone()["n"] == 0:
                cur.execute(
                    "INSERT INTO events(kind, payload) "
                    "VALUES ('m1_tenant_dimension', %s)",
                    [json.dumps({"before": before, "after": after,
                                 "bound_house": bound,
                                 "by": "systems-ops:m1"})],
                )
    return {"before": before, "after": after, "bound_house": bound}


def main() -> None:
    conn = store.connect()
    ev = apply(conn)
    print(json.dumps(ev, indent=1, sort_keys=True))
    conn.close()


if __name__ == "__main__":
    main()
