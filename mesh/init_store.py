#!/usr/bin/env python3
"""Mesh store init: apply schema, seed the pause row, load the
baseline, and run the §10.1 migration dry-run — today's state.json
seen-set loads into results as historical records, proving the
schema carries today's state shape. Idempotent."""
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store  # noqa: E402

HOLOCI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def suite_profile(config_repo: dict) -> tuple[dict, str]:
    profile = {"suites": config_repo["suites"], "slug": config_repo["slug"],
               "branch": config_repo["branch"]}
    canon = json.dumps(profile, sort_keys=True).encode()
    return profile, hashlib.sha256(canon).hexdigest()


def main() -> None:
    schema = open(os.path.join(HOLOCI, "mesh", "schema.sql")).read()
    config = json.load(open(os.path.join(HOLOCI, "config.json")))
    state = json.load(open(os.path.join(HOLOCI, "state.json")))

    conn = store.connect()
    with conn.cursor() as cur:
        cur.execute(schema)
        cur.execute(
            """INSERT INTO roles(name, payload)
               VALUES ('pause', '{"paused": false, "reason": null, "set_by": "init", "release": null}'::jsonb)
               ON CONFLICT (name) DO NOTHING""")
    conn.commit()

    for repo_cfg in config["repos"]:
        name = repo_cfg["name"]
        profile, profile_hash = suite_profile(repo_cfg)
        baseline_bytes = open(repo_cfg["baseline_file"], "rb").read()
        baseline = json.loads(baseline_bytes)
        baseline_hash = hashlib.sha256(baseline_bytes).hexdigest()
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SELECT content_hash FROM baselines WHERE repo=%s", [name])
                row = cur.fetchone()
                if row is None:
                    cur.execute(
                        "INSERT INTO baselines(repo, content, content_hash, updated_by) "
                        "VALUES (%s, %s, %s, 'systems-ops:init')",
                        [name, json.dumps(baseline), baseline_hash])
                    cur.execute(
                        "INSERT INTO events(kind, payload) VALUES ('baseline_initial_load', %s)",
                        [json.dumps({"repo": name, "content_hash": baseline_hash})])
                    print(f"baseline loaded for {name}: sha256 {baseline_hash[:12]}…")
                else:
                    print(f"baseline already present for {name} "
                          f"(match: {row['content_hash'] == baseline_hash})")

        seen = state["repos"].get(name, {}).get("seen", {})
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM results WHERE repo=%s AND kind='historical'",
                [name])
            already = cur.fetchone()["n"]
        if already:
            print(f"migration: {already} historical rows already present for {name}; skip")
            continue
        n = 0
        with conn.transaction():
            with conn.cursor() as cur:
                for sha, entry in seen.items():
                    report = entry.get("report") or ""
                    verdict = None
                    if report.endswith("-green.md"):
                        verdict = "green"
                    elif report.endswith("-red.md"):
                        verdict = "red"
                    cur.execute(
                        """INSERT INTO results(repo, sha, ref_label, verdict, kind, finished_at, report_md)
                           VALUES (%s, %s, %s, %s, 'historical', %s, %s)""",
                        [name, sha, entry.get("ref"), verdict,
                         entry.get("at"), report or None])
                    n += 1
                cur.execute(
                    "INSERT INTO events(kind, payload) VALUES ('migration_dry_run', %s)",
                    [json.dumps({"repo": name, "seen_loaded": n,
                                 "suite_profile_hash": profile_hash})])
        print(f"migration: loaded {n} seen entries for {name} as historical results")
    conn.close()


if __name__ == "__main__":
    main()
