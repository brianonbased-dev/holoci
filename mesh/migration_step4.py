#!/usr/bin/env python3
"""Step 4 — the queue admits verification work (BUILD-4).

Design §7 puts verification items in the same queue as gate
work ("a claim type in the same queue"), but the Build-1 store
cannot hold one: work's kind CHECK refuses 'verification'
(probed in BUILD-3) and the (repo, sha) primary key leaves no
room for a second row beside the gate row. This migration is
the cure by design, not by bypass:

  * work: PRIMARY KEY (repo, sha) -> (repo, sha, kind); the
    kind CHECK admits 'verification' alongside the gate kinds.
  * claims: gains a kind column (backfilled from its work
    row), PRIMARY KEY (repo, sha, kind), and the foreign key
    to work(repo, sha, kind) — a claim now names the exact
    queue row it holds.
  * the RLS tenant-fill trigger (migration_rls) learns the
    kind: a claims row fills its tenant from the SAME-KIND
    work row (the (repo, sha) join is ambiguous once two rows
    can stand for one head); an agreements row pins to the
    gate row (kind <> 'verification', preferred by ordering).

One events row (kind 'step4_verification_queue') carries the
act. Idempotent: re-applying is a no-op (shape-checked).

Rollback (stated before the live run, rehearsed on the
shadow — BUILD-4): verification rows are step-4-new, so the
rollback deletes them (and their claims) first, restores the
RLS trigger text from migration_rls.ddl_columns_and_fill,
drops claims.kind, and restores the Build-1 primary keys and
the three-kind CHECK:

    DELETE FROM claims WHERE kind = 'verification';
    DELETE FROM work   WHERE kind = 'verification';
    -- trigger text restored from migration_rls (see rollback())
    ALTER TABLE claims DROP CONSTRAINT <the claims->work FK>;
    ALTER TABLE claims DROP CONSTRAINT claims_pkey;
    ALTER TABLE claims ADD PRIMARY KEY (repo, sha);
    ALTER TABLE claims ADD CONSTRAINT claims_work_fk
        FOREIGN KEY (repo, sha) REFERENCES work(repo, sha);
    ALTER TABLE claims DROP COLUMN kind;
    ALTER TABLE work DROP CONSTRAINT work_pkey;
    ALTER TABLE work ADD PRIMARY KEY (repo, sha);
    ALTER TABLE work DROP CONSTRAINT work_kind_check;
    ALTER TABLE work ADD CONSTRAINT work_kind_check
        CHECK (kind IN ('main','pr','docs-skip'));
    DELETE FROM events WHERE kind = 'step4_verification_queue';

DSN from HOLOCI_MESH_DSN only, as everywhere in this tree.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import migration_rls  # noqa: E402

GATE_KINDS = "('main','pr','docs-skip')"
ALL_KINDS = "('main','pr','docs-skip','verification')"


def _pk_cols(cur, table: str) -> list[str]:
    cur.execute(
        """SELECT a.attname FROM pg_constraint c
             JOIN pg_attribute a
               ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = %s::regclass AND c.contype = 'p'
            ORDER BY array_position(c.conkey, a.attnum)""",
        [table])
    return [r["attname"] for r in cur.fetchall()]


def shape(conn) -> dict:
    with conn.cursor() as cur:
        out = {"work_pk": _pk_cols(cur, "work"),
               "claims_pk": _pk_cols(cur, "claims")}
        cur.execute(
            """SELECT 1 FROM information_schema.columns
                WHERE table_name='claims' AND column_name='kind'""")
        out["claims_has_kind"] = cur.fetchone() is not None
        cur.execute(
            """SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint
                WHERE conrelid = 'work'::regclass
                  AND conname = 'work_kind_check'""")
        row = cur.fetchone()
        out["work_kind_check"] = row["d"] if row else None
        cur.execute("SELECT prosrc FROM pg_proc WHERE proname='mesh_fill_tenant'")
        row = cur.fetchone()
        out["trigger_knows_kind"] = bool(row) and "NEW.kind" in row["prosrc"]
        return out


def _claims_fk(cur) -> str | None:
    cur.execute(
        """SELECT conname FROM pg_constraint
            WHERE conrelid = 'claims'::regclass AND contype = 'f'
              AND confrelid = 'work'::regclass""")
    row = cur.fetchone()
    return row["conname"] if row else None


def apply(conn) -> dict:
    """One transaction; returns the before/after shapes."""
    before = shape(conn)
    if (before["work_pk"] == ["repo", "sha", "kind"]
            and before["claims_has_kind"]
            and before["trigger_knows_kind"]):
        return {"before": before, "after": before, "applied": False}
    with conn.transaction():
        with conn.cursor() as cur:
            fk = _claims_fk(cur)
            # the claims foreign key rides on work's key: it goes
            # first and returns last, widened to the triple.
            if fk:
                cur.execute(f"ALTER TABLE claims DROP CONSTRAINT {fk}")
            # work: widen the key, admit the fourth kind.
            cur.execute("ALTER TABLE work DROP CONSTRAINT work_pkey")
            cur.execute("ALTER TABLE work ADD PRIMARY KEY (repo, sha, kind)")
            cur.execute("ALTER TABLE work DROP CONSTRAINT work_kind_check")
            cur.execute(
                f"ALTER TABLE work ADD CONSTRAINT work_kind_check "
                f"CHECK (kind IN {ALL_KINDS})")
            # claims: the kind column, backfilled from its work row.
            cur.execute("ALTER TABLE claims ADD COLUMN kind text")
            cur.execute(
                "UPDATE claims c SET kind = w.kind FROM work w "
                "WHERE w.repo = c.repo AND w.sha = c.sha")
            cur.execute("ALTER TABLE claims ALTER COLUMN kind SET NOT NULL")
            cur.execute("ALTER TABLE claims DROP CONSTRAINT claims_pkey")
            cur.execute(
                "ALTER TABLE claims ADD PRIMARY KEY (repo, sha, kind)")
            cur.execute(
                "ALTER TABLE claims ADD CONSTRAINT claims_work_fk "
                "FOREIGN KEY (repo, sha, kind) REFERENCES work(repo, sha, kind)")
            # the tenant-fill trigger learns the kind.
            cur.execute(_trigger_sql())
            cur.execute(
                "INSERT INTO events(kind, payload) VALUES "
                "('step4_verification_queue', %s)",
                [json.dumps({"act": "work/claims keys widened to "
                                    "(repo, sha, kind); verification kind "
                                    "admitted; tenant-fill trigger "
                                    "kind-aware",
                             "by": "systems-ops:step4"})])
    return {"before": before, "after": shape(conn), "applied": True}


def _trigger_sql() -> str:
    return """
CREATE OR REPLACE FUNCTION public.mesh_fill_tenant()
RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  IF TG_TABLE_NAME = 'claims' THEN
    SELECT tenant_id INTO NEW.tenant_id
      FROM public.work
     WHERE repo = NEW.repo AND sha = NEW.sha AND kind = NEW.kind;
  ELSE
    SELECT tenant_id INTO NEW.tenant_id
      FROM public.work
     WHERE repo = NEW.repo AND sha = NEW.sha
     ORDER BY (kind = 'verification') ASC
     LIMIT 1;
  END IF;
  IF NEW.tenant_id IS NULL THEN
    RAISE EXCEPTION 'no work row for % @ %', NEW.repo, NEW.sha;
  END IF;
  RETURN NEW;
END $f$"""


def rollback(conn) -> dict:
    """The stated rollback act (see module docstring). Deletes
    step-4 verification rows, restores the RLS trigger text and
    the Build-1 keys. One transaction."""
    before = shape(conn)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("DELETE FROM claims WHERE kind = 'verification'")
            cur.execute("DELETE FROM work WHERE kind = 'verification'")
            for stmt in migration_rls.ddl_columns_and_fill("public"):
                if "mesh_fill_tenant" in stmt:
                    cur.execute(stmt)
            fk = _claims_fk(cur)
            if fk:
                cur.execute(f"ALTER TABLE claims DROP CONSTRAINT {fk}")
            cur.execute("ALTER TABLE claims DROP CONSTRAINT claims_pkey")
            # work's key narrows back first — the claims foreign
            # key can only reference it once it stands
            cur.execute("ALTER TABLE work DROP CONSTRAINT work_pkey")
            cur.execute("ALTER TABLE work ADD PRIMARY KEY (repo, sha)")
            cur.execute("ALTER TABLE claims ADD PRIMARY KEY (repo, sha)")
            cur.execute(
                "ALTER TABLE claims ADD CONSTRAINT claims_work_fk "
                "FOREIGN KEY (repo, sha) REFERENCES work(repo, sha)")
            cur.execute("ALTER TABLE claims DROP COLUMN kind")
            cur.execute("ALTER TABLE work DROP CONSTRAINT work_kind_check")
            cur.execute(
                f"ALTER TABLE work ADD CONSTRAINT work_kind_check "
                f"CHECK (kind IN {GATE_KINDS})")
            cur.execute(
                "DELETE FROM events WHERE kind = 'step4_verification_queue'")
    return {"before": before, "after": shape(conn), "applied": True}


def main() -> None:
    import os
    import psycopg
    from psycopg.rows import dict_row
    dsn = os.environ["HOLOCI_MESH_DSN"]
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database() AS db")
            db = cur.fetchone()["db"]
        print("database:", db)
        if "--rollback" in sys.argv:
            print(json.dumps(rollback(conn), indent=1, default=str))
        else:
            print(json.dumps(apply(conn), indent=1, default=str))


if __name__ == "__main__":
    main()
