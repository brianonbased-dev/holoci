#!/usr/bin/env python3
"""HoloCI mesh — the node agent (MESH-DESIGN §10 step 2, BUILD-2).

`holoci.py` split into its three roles over the queue store, in
single-node mode: one node runs discoverer + runner + poster, the
gate unchanged. The daemon's proven primitives are reused, not
rewritten — checkout, suite execution, the registry leg, the
report renderer, the docs-only rule and the break-glass audit are
`holoci.py`'s own functions, called here. What this file adds is
the mesh shape around them: discovery writes work rows instead of
running heads itself (§1); the runner claims, heartbeats, and
completes into the store (§3); the poster posts only from an
accepted completion record, read-before-post (§4).

Custody framing (BUILD-2 §F, the operator's direction,
2026-12-28): the service holds its identity; nodes hold service
credentials and never authenticate to GitHub. This agent makes
its GitHub calls through the host's broker door — the host's
credential surrogate — which is the service's identity on this
host, NOT a per-node key: no key_pointer is ever drawn, no
node-side token exists in this code. Surfaces that still carry
the old shape are flagged in BUILD-2 §X, not built deeper.

The standing daemon is untouched by this module: it reads the
daemon's config for the repo profile, writes only to the store,
its own runs directory, and its own audit-state file.

Modes:
  node_agent.py --once            one full cycle (live store)
  node_agent.py --discover-only   discovery + audit leg only
  node_agent.py --standby N       door-watch cycles for N seconds
                                  (class-3 harness drives this
                                  in-process; see harness_faults.py)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

MESH_DIR = Path(__file__).resolve().parent
HOLOCI_DIR = MESH_DIR.parent
sys.path.insert(0, str(MESH_DIR))
sys.path.insert(0, str(HOLOCI_DIR))

import store  # noqa: E402
import count_floor  # noqa: E402
import holoci  # noqa: E402
import gh_broker as gb  # noqa: E402  (holoci put broker/ on sys.path)
from init_store import suite_profile  # noqa: E402


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def profile_hash(cfg_repo: dict) -> str:
    _, h = suite_profile(cfg_repo)
    return h


# ---------------------------------------------------------------- doors

def doors_healthy(conn, marker_path=None):
    """Claim preconditions (design §5), checked before any GitHub
    act: store reachable, store pause clear, local pause marker
    clear. GitHub reachability is the broker's to prove on the
    claim's own calls — a broker refusal there is a stop, never a
    claim. `marker_path` is injectable so the harness can prove the
    check without standing the production marker; production runs
    take holoci.PAUSE_MARKER, always."""
    marker_path = marker_path or holoci.PAUSE_MARKER
    if gb.pause_state(marker_path) is not None:
        return False, "local pause marker standing"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        if store.pause_standing(conn):
            return False, "store pause standing"
    except Exception as e:  # store unreachable in any form
        return False, f"store unreachable: {type(e).__name__}: {e}"
    return True, "ok"


# ------------------------------------------------------------ discoverer

class Discoverer:
    """Design §1: the leased singleton's work, run here in
    single-node mode. Polls GitHub exactly as the daemon does (the
    same two conditional GETs), but writes work rows into the
    store; the store's results replace state.json's seen set as
    the memory. The break-glass audit leg rides along, code
    unchanged (design addendum: audit stays with the discoverer),
    against the agent's OWN audit-state file — seeded from the
    daemon's audited set at the migration seam (seed_audit_state),
    never the daemon's live file."""

    def __init__(self, cfg, cfg_repo, node_id, audit_state_path=None):
        self.cfg = cfg
        self.cfg_repo = cfg_repo
        self.node_id = node_id
        self.audit_state_path = audit_state_path

    def poll(self, conn, *, audit: bool = True):
        gb.require_unpaused(holoci.PAUSE_MARKER)
        cfg_repo = self.cfg_repo
        name, slug = cfg_repo["name"], cfg_repo["slug"]
        ph = profile_hash(cfg_repo)
        main_sha = holoci.gh(
            "GET", f"/repos/{slug}/git/ref/heads/{cfg_repo['branch']}",
            conditional=True)["object"]["sha"]
        prs = holoci.gh(
            "GET", f"/repos/{slug}/pulls?state=open&per_page=100",
            conditional=True) or []
        enqueued, skipped_report_only, refused_forks = [], [], []
        if (not store.has_result(conn, name, main_sha)
                and store.work_row(conn, name, main_sha) is None):
            files = holoci.commit_files(slug, main_sha)
            report_dir = cfg_repo["report_dir"].rstrip("/") + "/"
            if files and all(f.startswith(report_dir) for f in files):
                store.record_event(
                    conn, "skipped_report_only",
                    {"repo": name, "sha": main_sha,
                     "note": "main commit touches only the report dir; "
                             "recorded, no run (daemon parity)"},
                    node_id=self.node_id)
                skipped_report_only.append(main_sha)
            elif store.enqueue(conn, repo=name, sha=main_sha,
                               ref_label=cfg_repo["branch"], kind="main",
                               suite_profile_hash=ph,
                               enqueued_by=self.node_id):
                enqueued.append((main_sha, "main"))
        for pr in prs:
            head = pr["head"]["sha"]
            if (store.has_result(conn, name, head)
                    or store.work_row(conn, name, head) is not None):
                continue
            label = f"PR #{pr['number']} ({pr['head']['ref']})"
            files = holoci.pr_files(slug, pr["number"])
            if holoci.is_docs_only(files):
                if store.enqueue(conn, repo=name, sha=head,
                                 ref_label=label, kind="docs-skip",
                                 suite_profile_hash=ph,
                                 enqueued_by=self.node_id):
                    store.record_event(
                        conn, "docs_skip_evidence",
                        {"repo": name, "sha": head, "files": files},
                        node_id=self.node_id)
                    enqueued.append((head, "docs-skip"))
            elif holoci.from_fork(pr, slug):
                refused_forks.append(head)   # never run, no work row
            elif store.enqueue(conn, repo=name, sha=head,
                               ref_label=label, kind="pr",
                               suite_profile_hash=ph,
                               enqueued_by=self.node_id):
                enqueued.append((head, "pr"))
        outcome = {"main_sha": main_sha, "enqueued": enqueued,
                   "skipped_report_only": skipped_report_only,
                   "refused_forks": refused_forks}
        if audit and self.audit_state_path is not None:
            outcome["audit"] = self._audit(main_sha)
        return outcome

    def _audit(self, main_sha):
        """The daemon's audit leg, unchanged: holoci.audit_merges
        under gb.run_incremental_audit, against the agent's own
        state file. RateLimitStop propagates (stop dead)."""
        state = holoci.State(str(self.audit_state_path))
        rs = state.repo(self.cfg_repo["name"])
        try:
            return gb.run_incremental_audit(
                rs, main_sha,
                lambda: holoci.audit_merges(self.cfg, self.cfg_repo,
                                            state))
        finally:
            state.save()


def seed_audit_state(daemon_state_path, agent_state_path, repo_name):
    """Migration seam (read-only against the daemon): copy the
    daemon's audited_merges for the repo into the agent's own audit
    state, so the agent's audit leg starts from the same memory
    instead of re-auditing history. Returns the count copied."""
    daemon = json.loads(Path(daemon_state_path).read_text())
    audited = (daemon.get("repos", {}).get(repo_name, {})
               .get("audited_merges", {}))
    agent_path = Path(agent_state_path)
    data = {"repos": {}}
    if agent_path.exists():
        data = json.loads(agent_path.read_text())
    repo = data["repos"].setdefault(
        repo_name, {"seen": {}, "last_poll": None, "last_run_sha": None,
                    "last_verdict": None, "events": []})
    merged = dict(audited)
    merged.update(repo.get("audited_merges", {}))
    repo["audited_merges"] = merged
    agent_path.parent.mkdir(parents=True, exist_ok=True)
    agent_path.write_text(json.dumps(data, indent=1, sort_keys=True))
    return len(audited)


def decide_head(cfg_repo, sha, ref_label):
    """The discoverer's decision for one head, re-derived from the
    immutable record (the shadow comparison's decision leg):
    'run' | 'docs-skip' | 'report-only'. Uses the daemon's own
    rule functions — the extension-based docs rule, never a
    directory rule; an empty/unknown file list fails toward run."""
    slug = cfg_repo["slug"]
    if ref_label == cfg_repo["branch"]:
        files = holoci.commit_files(slug, sha)
        report_dir = cfg_repo["report_dir"].rstrip("/") + "/"
        if files and all(f.startswith(report_dir) for f in files):
            return "report-only"
        return "run"
    m = re.match(r"PR #(\d+)", ref_label or "")
    if not m:
        return "run"
    files = holoci.pr_files(slug, int(m.group(1)))
    return "docs-skip" if holoci.is_docs_only(files) else "run"


# ---------------------------------------------------------------- runner

class Runner:
    """Design §3: claim, heartbeat, run, complete. The verdict math
    is holoci.run_once's, line for line — same checkout, same suite
    runner, same registry leg, same renderer — with three mesh
    substitutions, each named: the baseline comes from the STORE's
    copy (design §12.4), the filing goes to the store's results
    (report_md), and posting is NOT done here (the poster's door,
    §4). The registry source is injectable so the shadow replay can
    pin the era registry; live runs take the daemon's default
    (registry read from current main)."""

    def __init__(self, cfg, cfg_repo, node_id, runs_dir,
                 registry_override=None, extra_counts=None):
        self.cfg = cfg
        self.cfg_repo = cfg_repo
        self.node_id = node_id
        self.runs_dir = Path(runs_dir)
        self.registry_override = registry_override
        # Step 4: provenance the run files with its result —
        # era_main (the fourth term), tree source, driver name.
        self.extra_counts = extra_counts or {}

    # -- the run itself (no store writes; pure verdict computation)
    def compute(self, conn, sha, ref_label):
        cfg_repo = self.cfg_repo
        name = cfg_repo["name"]
        got = store.get_baseline(conn, name)
        if got is None:
            raise KeyError(f"no baseline in store for {name}")
        baseline, baseline_hash = got
        baseline_ids = set(baseline["failed_ids"])
        holoci.ensure_preflight(self.cfg)
        run_dir = self.runs_dir / f"{name}-{sha[:10]}-{int(time.time())}"
        n_files, skipped = holoci.checkout(cfg_repo["slug"], sha,
                                            run_dir)
        node = store.node_row(conn, self.node_id)
        profile = (node or {}).get("suite_profile") or {}
        suites_cfg = profile.get("suites") or cfg_repo["suites"]
        suites = [holoci.run_suite(s, run_dir, cfg_repo["python"],
                                   self.cfg.get("suite_timeout", 1200))
                  for s in suites_cfg]
        all_failed = (sorted(set().union(
            *[set(s["failed_ids"]) for s in suites])) if suites else [])
        new_failures = [f for f in all_failed if f not in baseline_ids]
        still = [f for f in all_failed if f in baseline_ids]
        gone = sorted(baseline_ids - set(all_failed))
        reg = self._registry_leg(sha, ref_label, run_dir)
        # Step 4 (§6, BUILD-4's reading): the node's own
        # calibration-proven delta comes out of the new-failure
        # math — the verdict judges the HEAD, and a failure the
        # node's calibration already proved host-bound says
        # nothing about the head. The raw set is recorded whole
        # (failure_set below); the delta applied is named in
        # counts. Registry failures are never delta (disjoint
        # namespaces by construction).
        delta = store.node_delta(conn, self.node_id)
        delta_applied = sorted(delta & set(all_failed))
        adjusted_new = [f for f in new_failures if f not in delta]
        new_full = adjusted_new + reg["failures"]
        ungradeable = holoci.ungradeable_reasons(suites, reg, skipped)
        below = count_floor.shortfalls(
            suites, store.test_floor(conn, name, cfg_repo["branch"]),
            ref_label == cfg_repo["branch"])
        verdict = "RED" if (new_full or ungradeable or below) else "GREEN"
        report = holoci.render_report(
            name, sha, ref_label, verdict, suites, baseline, new_full,
            still, gone, str(run_dir), registry=reg,
            ungradeable=ungradeable, below_floor=below)
        counts = {s["name"]: s["counts"] for s in suites}
        counts["delta_applied"] = delta_applied
        counts["raw_new_failures"] = len(new_failures) + len(reg["failures"])
        counts["adjusted_new_failures"] = len(new_full)
        counts["ungradeable"] = ungradeable
        counts["below_floor"] = below
        if self.extra_counts:
            counts.update(self.extra_counts)
        return {
            "verdict": verdict, "suites": suites,
            "failure_set": sorted(set(all_failed) | set(reg["failures"])),
            "new_failures": new_full, "still": still, "gone": gone,
            "counts": counts,
            "registry": {"checked": reg["checked"],
                         "warnings": reg["warnings"],
                         "note": reg["note"]},
            "report_md": report, "run_dir": str(run_dir),
            "tree_files": n_files, "skipped_blobs": skipped,
            "baseline_hash": baseline_hash,
        }

    def _registry_leg(self, sha, ref_label, run_dir):
        if self.registry_override is None:
            return holoci.registry_leg(self.cfg, self.cfg_repo, sha,
                                       ref_label, run_dir)
        orig = holoci.load_registry
        holoci.load_registry = lambda *a: self.registry_override
        try:
            return holoci.registry_leg(self.cfg, self.cfg_repo, sha,
                                       ref_label, run_dir)
        finally:
            holoci.load_registry = orig

    # -- claim execution: heartbeat alongside, completion at the end
    def execute(self, claim, conn_factory=None):
        conn_factory = conn_factory or store.connect
        repo, sha, epoch = claim["repo"], claim["sha"], claim["claim_epoch"]
        work_kind = claim.get("kind")
        work_conn = conn_factory()
        try:
            work = store.work_row(work_conn, repo, sha, kind=work_kind)
            if work is None:
                raise KeyError(f"no work row {repo}@{sha}")
            work_kind = work["kind"]
            if work["kind"] == "docs-skip":
                return self._complete_docs_skip(work_conn, claim, work)
        finally:
            work_conn.close()

        stop = threading.Event()
        hb_state = {}

        def _heartbeat():
            try:
                hconn = conn_factory()
                while not stop.wait(store.HEARTBEAT_S):
                    store.heartbeat(hconn, node_id=self.node_id,
                                    repo=repo, sha=sha,
                                    claim_epoch=epoch, kind=work_kind)
                hconn.close()
            except Exception as e:  # stale epoch / store loss: the
                hb_state["error"] = f"{type(e).__name__}: {e}"  # completion files as shadow

        t = threading.Thread(target=_heartbeat, daemon=True)
        t.start()
        try:
            bconn = conn_factory()
            try:
                result = self.compute(bconn, sha, work["ref_label"])
            finally:
                bconn.close()
        finally:
            stop.set()
            t.join(timeout=5)
        cconn = conn_factory()
        try:
            outcome = store.complete(
                cconn, node_id=self.node_id, repo=repo, sha=sha,
                claim_epoch=epoch, verdict=result["verdict"],
                failure_set=result["failure_set"],
                counts=result["counts"], report_md=result["report_md"],
                kind="run", work_kind=work_kind)
            if work_kind == "verification" and outcome == "done":
                # §7: the pair is judged and recorded by the
                # protocol's own act, on the verifier's completion.
                agreement = store.record_agreement(
                    cconn, repo=repo, sha=sha,
                    era_main=self.extra_counts.get("era_main"),
                    recorded_by=f"protocol:verify:{self.node_id}")
                result["agreement"] = (
                    None if agreement is None else {
                        "id": agreement["id"], "agree": agreement["agree"],
                        "kind": agreement["kind"],
                        "divergence_case_id":
                            agreement.get("divergence_case_id")})
        finally:
            cconn.close()
        result["complete_outcome"] = outcome
        if "error" in hb_state:
            result["heartbeat_error"] = hb_state["error"]
        return result

    def _complete_docs_skip(self, conn, claim, work):
        repo, sha = claim["repo"], claim["sha"]
        files = []
        with conn.cursor() as cur:
            cur.execute(
                """SELECT payload FROM events
                    WHERE kind='docs_skip_evidence'
                      AND payload->>'repo' = %s AND payload->>'sha' = %s
                    ORDER BY id DESC LIMIT 1""",
                [repo, sha])
            row = cur.fetchone()
            if row:
                payload = row["payload"]
                if isinstance(payload, str):
                    payload = json.loads(payload)
                files = payload.get("files", [])
        lines = [f"# HoloCI — {repo} — docs-only skip", "",
                 f"- sha: `{sha}`", f"- ref: {work['ref_label']}",
                 f"- run (UTC): {now_iso()}",
                 f"- verdict: **{holoci.NOT_JUDGED}** (only documents "
                 "changed, so no test ran; this is not a pass)", "",
                 "## Files", ""]
        lines += [f"- `{f}`" for f in files] or ["- (file list not recorded)"]
        outcome = store.complete(
            conn, node_id=self.node_id, repo=repo, sha=sha,
            claim_epoch=claim["claim_epoch"], verdict=holoci.NOT_JUDGED,
            failure_set=[], counts={},
            report_md="\n".join(lines) + "\n", kind="docs-skip")
        return {"verdict": holoci.NOT_JUDGED, "complete_outcome": outcome,
                "docs_skip_files": files}


# ---------------------------------------------------------------- poster

class Poster:
    """Design §4: exactly one post, from the completion record.
    Read-before-post against the real status surface; a standing
    status with the completion's verdict closes the record without
    a post; a standing status with a DIFFERENT verdict is a
    conflict — recorded, never posted over.

    Identity (§F): the post rides the host's broker credential —
    the service's identity on this host — never a node key. The
    acting node is recorded store-side (results.posted_by) as the
    audit trail of WHO ran the poster role, not as the GitHub
    identity, which is the service's.

    Trust: the poster acts for a TRUSTED node, or in single-node
    mode (design §10.2: the VM as sole node, gate unchanged) —
    the N=1 transitional shape, recorded in BUILD-2 and removed
    when a second node enrolls."""

    def __init__(self, cfg, cfg_repo, node_id, single_node_mode=False):
        self.cfg = cfg
        self.cfg_repo = cfg_repo
        self.node_id = node_id
        self.single_node_mode = single_node_mode

    def standing_state(self, sha):
        slug = self.cfg_repo["slug"]
        status = holoci.gh(
            "GET", f"/repos/{slug}/commits/{sha}/status")
        if not isinstance(status, dict):
            return None
        mine = [s for s in status.get("statuses", [])
                if s.get("context") == self.cfg_repo["status_context"]]
        return mine[0].get("state") if mine else None

    def _description(self, conn, comp):
        if comp["kind"] == "docs-skip":
            return holoci.DOCS_ONLY_NOTE
        got = store.get_baseline(conn, comp["repo"])
        baseline_ids = set(got[0]["failed_ids"]) if got else set()
        failures = comp["failure_set"] or []
        if isinstance(failures, str):
            failures = json.loads(failures)
        n_new = len([f for f in failures if f not in baseline_ids])
        counts = comp["counts"] or {}
        if isinstance(counts, str):
            counts = json.loads(counts)
        summary = "; ".join(
            f"{name} {c.get('passed', 0)}p/{c.get('failed', 0)}f"
            for name, c in counts.items() if isinstance(c, dict))
        below = counts.get("below_floor")
        if below:
            return (f"{comp['verdict']}: fewer tests than the floor "
                    f"({below[0]}); {n_new} new vs baseline; {summary}")
        return f"{comp['verdict']}: {summary}; {n_new} new vs baseline"

    def post_for(self, conn, repo, sha):
        node = store.node_row(conn, self.node_id)
        trusted = bool(node and node["status"] == "trusted")
        if not (trusted or self.single_node_mode):
            return {"outcome": "refused-untrusted", "sha": sha}
        epoch = store.begin_post(conn, node_id=self.node_id,
                                 repo=repo, sha=sha)
        if epoch is None:
            return {"outcome": "no-lease", "sha": sha}
        comp = store.completion(conn, repo, sha)
        if comp is None:
            return {"outcome": "no-completion", "sha": sha}
        expected = holoci.status_state(comp["verdict"])
        stood = self.standing_state(sha)  # RateLimitStop propagates
        if stood == expected:
            store.mark_posted(conn, node_id=self.node_id, repo=repo,
                              sha=sha, post_epoch=epoch)
            return {"outcome": "already-standing", "sha": sha,
                    "state": stood}
        if stood is not None:
            store.record_event(
                conn, "post_conflict",
                {"repo": repo, "sha": sha, "standing": stood,
                 "completion_verdict": comp["verdict"]},
                node_id=self.node_id)
            return {"outcome": "conflict", "sha": sha,
                    "standing": stood, "expected": expected}
        desc = self._description(conn, comp)
        written = holoci.post_status(self.cfg_repo, sha,
                                     comp["verdict"], desc)
        if not written:
            store.record_event(
                conn, "post_failed",
                {"repo": repo, "sha": sha,
                 "note": "status write returned nothing; record left "
                         "unposted for the next poster"},
                node_id=self.node_id)
            return {"outcome": "post-failed", "sha": sha}
        store.mark_posted(conn, node_id=self.node_id, repo=repo,
                          sha=sha, post_epoch=epoch)
        return {"outcome": "posted", "sha": sha, "state": expected}


# ------------------------------------------------------------------ agent

class Agent:
    """Single-node wiring: doors first, then discover → run →
    post. A broker rate-limit stop anywhere in a cycle sets the
    store pause (design §4: one node's limit stops the mesh) and
    ends the cycle — the local broker has already written its own
    marker and stopped dead on its side."""

    def __init__(self, cfg, node_id, runs_dir, audit_state_path=None,
                 single_node_mode=True):
        self.cfg = cfg
        self.cfg_repo = cfg["repos"][0]
        self.node_id = node_id
        self.runs_dir = runs_dir
        self.single_node_mode = single_node_mode
        self.discoverer = Discoverer(cfg, self.cfg_repo, node_id,
                                     audit_state_path)
        self.runner = Runner(cfg, self.cfg_repo, node_id, runs_dir)
        self.poster = Poster(cfg, self.cfg_repo, node_id,
                             single_node_mode=single_node_mode)

    def handle_rate_limit(self, conn, exc):
        try:
            store.set_pause(
                conn, reason=f"broker rate-limit stop via {self.node_id}: "
                             f"{type(exc).__name__}: {exc}",
                set_by=self.node_id)
        except Exception:
            pass  # the local marker already stands; the store row
            # is the mesh-wide reinforcement, retried next contact

    def cycle(self, conn, *, discover=True):
        ok, why = doors_healthy(conn)
        if not ok:
            return {"acted": False, "why": why}
        out = {"acted": True}
        try:
            if discover:
                out["discovery"] = self.discoverer.poll(conn)
            store.touch_node(conn, self.node_id)
            ran = []
            while True:
                claim = store.claim(conn, node_id=self.node_id,
                                    repo=self.cfg_repo["name"])
                if claim is None:
                    break
                try:
                    res = self.runner.execute(claim)
                    ran.append({"sha": claim["sha"],
                                "verdict": res["verdict"],
                                "outcome": res["complete_outcome"]})
                except gb.RateLimitStop:
                    raise
                except Exception as e:
                    store.record_event(
                        conn, "run_error",
                        {"repo": claim["repo"], "sha": claim["sha"],
                         "error": f"{type(e).__name__}: {e}"},
                        node_id=self.node_id)
                    ran.append({"sha": claim["sha"],
                                "error": f"{type(e).__name__}: {e}"})
            out["ran"] = ran
            posted = []
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT sha FROM work WHERE repo=%s AND state='done' "
                    "AND kind <> 'verification' "
                    "ORDER BY enqueued_at", [self.cfg_repo["name"]])
                done = [r["sha"] for r in cur.fetchall()]
            for sha in done:
                posted.append(self.poster.post_for(
                    conn, self.cfg_repo["name"], sha))
            out["posted"] = posted
        except gb.RateLimitStop as e:
            self.handle_rate_limit(conn, e)
            out["rate_limit_stop"] = f"{type(e).__name__}: {e}"
        return out

    def standby_cycle(self, conn_factory=None):
        """Door-watch only (design §5): if the store is down or a
        pause stands, the cycle makes ZERO GitHub calls — it never
        reaches a role. Returns (healthy, why)."""
        conn_factory = conn_factory or store.connect
        try:
            conn = conn_factory()
        except Exception as e:
            return False, f"store unreachable: {type(e).__name__}: {e}"
        try:
            return doors_healthy(conn)
        finally:
            conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config",
                    default=str(HOLOCI_DIR / "config.json"))
    ap.add_argument("--node", default="node-1")
    ap.add_argument("--runs-dir",
                    default=str(MESH_DIR / "runs"))
    ap.add_argument("--audit-state",
                    default=str(MESH_DIR / "agent-state.json"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--discover-only", action="store_true")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    cfg["runs_dir"] = args.runs_dir
    agent = Agent(cfg, args.node, args.runs_dir,
                  audit_state_path=args.audit_state)
    conn = store.connect()
    try:
        if args.discover_only:
            print(json.dumps(agent.discoverer.poll(conn), indent=1))
        else:
            print(json.dumps(agent.cycle(conn), indent=1))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
