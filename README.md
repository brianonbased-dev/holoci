# HoloCI

HoloCI is a self-hosted CI gate. It polls GitHub for new
pull-request heads on the repos you configure, runs each repo's own
test suites, compares the failures against a recorded baseline, and
posts the verdict back as a commit status — GREEN when a run adds
no failures beyond the baseline, RED when it does or when it runs
fewer tests than the repo's recorded floor. A pull request that only
changes documents is NOT JUDGED: its status stays pending, because
nothing was tested. A run that
cannot be graded is reported as ungradeable, never rounded to
green.

Around the gate sits a mesh protocol: independent nodes re-run the
same heads and cross-check each other's verdicts through a shared
Postgres store, using claim leases and fencing so two nodes never
believe they own the same job. Small "baby" nodes co-located with a
deployment heartbeat and report what their project actually serves.
Nothing in the mesh posts to GitHub — the gate stays the single
voice, and mesh verdicts are advisory until an operator promotes a
node under the protocol's rules.

The repository also carries the machinery that keeps the gate
itself honest: a pause gate that can stop every GitHub call before
it is made, a quota broker that every call passes through, and a
repair loop that records failures and watches for repeats of the
same failure class.

## Layout

- `holoci.py` — the daemon: poll, run suites, compare to the
  baseline, post the status. `branch_files.py` commits report files
  to a branch (never merges).
- `github_guard.py`, `github_pause_gate.py`, `pause_gate.py`,
  `github_refresh_fence.py` — the pause and scope discipline every
  GitHub call passes before it reaches the wire.
- `count_floor.py` — the test-count floor, shared by the daemon and
  the mesh node.
- `suite_env.py` — what the code under test may see: its
  environment, its user, and the sealed gate process.
- `broker/` — the quota broker (`gh_broker.py`): one ledgered,
  throttled route for GitHub calls with a shared call budget, plus
  `installation_view.py`, the read-only token-scope inventory.
- `mesh/` — the verification mesh: `schema.sql`, `store.py` (the
  protocol in one module), `node_agent.py`, the migrations
  (`migration_m1.py`, `migration_rls.py`, `migration_step4.py`),
  the store bootstrap (`init_store.py`), and the fault suites
  (`fault_suite.py`, `harness_faults.py`, `exercise_claims.py`).
- `baby/` — the baby node service: `baby.py` + `store.py` with
  container packaging.
- `repair/` — the self-repair machinery: the failure registry
  (`repeat_failure.py`), the approach watch, the tripwire episode
  ledger, and the repair sweep. `death_record.py`,
  `stall_tripwire.py`, and `tmpdir_preflight.py` watch the daemon
  itself.
- `resurrect.sh`, `install.sh`, `holoci.service` — install and
  self-resurrection for a single-host deployment.
- `tools/gates.py` — the repository gates: secret scan, tree
  validation, tests.

## Running your own

1. Copy `config.example.json` to `config.json` and point it at
   your repo. (`baselines/example.json` shows the baseline shape:
   the failure set a run is compared against.)
2. Record a baseline: run your repo's suites once on a known head
   and save the failure set as the baseline file.
3. Install with `install.sh` (systemd), or run
   `python3 holoci.py --daemon --config config.json` directly.
4. Keep the gate's credentials away from the code it tests. Run as
   root, the gate runs every suite as `HOLOCI_SUITE_USER` (default
   `nobody`); that user must be able to reach `runs_dir` and the
   configured Python, or the run is ungradeable. Run as a normal
   user, give the gate a machine user of its own: suites share it
   and can read any file it can. Suites get a short allowlist of
   environment variables; name anything else one needs in its
   config `env` block. Pull requests from forks are never run.
5. Every GitHub call the daemon makes passes the pause gate and
   the broker first. A `PAUSED.json` marker beside the daemon stops
   all of it — that is the first thing to reach for, not the last.

Dependencies: the daemon and broker are stdlib-only. The mesh
store client needs `psycopg`; the tests need `pytest`
(`requirements.txt`).

The first run of your main branch records how many tests each suite
runs. From then on a run with fewer tests is RED. When you mean to
have fewer, merge the change, let main be graded, then run
`python3 holoci.py --config config.json --repo NAME --lower-floor
"reason"`.

## Gates

```
python tools/gates.py
```

runs the whole-tree secret scan, the tree validation, and the
test suites. It ends in one of three answers: GREEN (exit 0) means
every check ran and passed, RED (exit 1) means something failed, and
INCOMPLETE (exit 3) means nothing failed but some tests did not run.
INCOMPLETE is not a pass.

The three mesh suites need Postgres. If its server programs are
installed, the tests start a private throwaway server and remove it
afterwards. To use another server, name a throwaway store on it in
`HOLOCI_MESH_TEST_DSN`: the database name must contain "shadow", and
the user must be allowed to create databases and roles. Without
either, the gates end INCOMPLETE.

## Design notes

`docs/DESIGN.md` summarizes the mesh protocol — claims, fencing,
the trust ladder, baby nodes — and the gate's baseline discipline
in public form. The code's docstrings carry the detailed
rationale; section marks (§) in them refer to the design record
the code was built against, which the summary distills.

## License

Apache-2.0. See `LICENSE`.
