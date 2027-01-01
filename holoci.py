#!/usr/bin/env python3
"""HoloCI — self-hosted CI and merge gate for Harbor's repos.

Design (commission 2026-11-29, ci-doctor-commission-2026-11-29.md):
- Poll each configured repo every `poll_seconds` (default 300): one
  open-PR list call + one main-ref call per repo per poll.
- A new main sha or a new PR head sha queues a run; runs serialize.
- Checkout is a clean tree per run via the git trees/blobs API (the
  surrogate credential has no clone route), fresh dir per run, through
  the house GitHub broker (broker/gh_broker.py, 2026-12-13 economy
  swap): serialized + throttled, ledgered, budgeted, ETag-conditional
  polls, SHA-keyed hash-verified blob cache (unchanged blobs never
  refetched; the old 8-worker every-blob checkout is gone), and the
  pause marker checked in-process before every poll and every wire
  call — a standing or malformed PAUSED.json means zero GitHub calls.
  Any 403/429 writes the marker, records the repeat-failure event,
  and stops dead. The closed-merge audit runs only when main moved
  or a partial audit left a retry owed.
- Each suite runs under pytest; verdicts compare the observed failure
  set against a recorded BASELINE failure set for the repo — a run is
  GREEN when it produces no failures beyond the baseline, RED when it
  produces any new failure or a suite cannot execute. (The gated
  repo's suite is not green in absolute terms; its baseline is a
  measured control run, cited in the baseline file.)
- Verdicts are filed as a markdown report in the local reports
  directory (HOLOCI_REPORTS_DIR, else the config's reports_local_dir,
  else <tree>/reports) and as a commit status (context "HoloCI").
  The daemon makes no contents-API writes; its only GitHub write is
  the commit status (by design, the gate's token is scoped without
  Contents write).
  The gate: the gated repository's branch protection requires the
  HoloCI status on its main branch, and the break-glass audit
  below names any bypass merge that carries no BREAK-GLASS: reason.
- Self-trigger guard: a main commit whose changed files are ALL
  under reports/ci/ is recorded as skipped-report-only — no run.
- Heartbeat: state.json is rewritten on every poll with per-repo
  last_poll / last_run_sha / last_verdict. The repo doctor's
  workflow-health section reads it; a stale heartbeat is a FAIL.

Usage:
  holoci.py --config config.json --daemon
  holoci.py --config config.json --once          (one poll cycle)
  holoci.py --config config.json --run-sha SHA [--ref-label TEXT]
              [--repo NAME]                      (single run, now)
  holoci.py --config config.json --lower-floor REASON --repo NAME
              (accept what main last ran as the new test-count floor)
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

_helper_dir = os.environ.get("HOLOCI_CREDENTIAL_HELPER_DIR")
if _helper_dir:
    sys.path.insert(0, _helper_dir)
try:
    import dynamic_credentials as dc  # noqa: E402
except Exception:  # Railway runner: no Muse surrogate on the box; token auth below
    dc = None

API = "https://api.github.com"
MAX_BLOB = 3_000_000  # gate practice: oversized cache blobs are skipped

_HERE = Path(__file__).parent
for _d in ("broker", "repair"):
    sys.path.insert(0, str(_HERE / _d))
import gh_broker as gb  # noqa: E402
import count_floor  # noqa: E402
import suite_env  # noqa: E402
import tmpdir_preflight as tp  # noqa: E402
from repeat_failure import RepeatFailure  # noqa: E402

# Canonical roots (wiring packet 2026-12-13). The pause marker has
# NO environment override (2026-12-13 cure: HOLOCI_PAUSE_MARKER
# pointed at an absent path dodged a standing canonical marker, so
# the env var is now ignored entirely -- it can neither clear nor
# pause HoloCI). The marker is always PAUSED.json beside this file:
# the house marker on the VM, the box-local marker on Railway.
# Synthetic tests monkeypatch the module attribute (conftest.py);
# deliberate code in the process can still do that, which is the
# named bound -- no env, config, or CLI route can. Broker/repair/
# cache roots keep env overrides for tests/Railway; they cannot
# clear the pause (the broker is built with this marker), though a
# redirected broker root would split the ledger/budget.
PAUSE_MARKER = _HERE / "PAUSED.json"
BROKER_ROOT = Path(os.environ.get("HOLOCI_BROKER_ROOT", _HERE / "broker"))
REPAIR_ROOT = Path(os.environ.get("HOLOCI_REPAIR_ROOT", _HERE / "repair"))
BLOB_CACHE_ROOT = Path(os.environ.get("HOLOCI_BLOB_CACHE",
                                      BROKER_ROOT / "blob-cache"))
# TMPDIR preflight scratch root (Dec-14 spec, built 2026-12-17):
# env override exists for tests/Railway like the broker roots; it
# can only redirect scratch, never skip the preflight.
SCRATCH_ROOT = Path(os.environ.get("HOLOCI_SCRATCH_ROOT",
                                   _HERE / "scratch"))
_broker_state = {"key": None, "broker": None, "cache": None}
_preflight_state = {"done": False, "result": None}


def ensure_preflight(cfg=None):
    """The Dec-14 TMPDIR preflight, once per process, ahead of any
    checkout, suite, or GitHub call (tmpdir_preflight.py): a
    workspace-unique TMPDIR is created under SCRATCH_ROOT and
    exported, headroom floors are asserted for the temp filesystem,
    the workspace, and /tmp, and the scratch-retention tripwire
    sweeps stale scratch. A refusal raises tp.PreflightRefused;
    main() turns it into exit 4. Floors/retention may be set per
    config under "tmpdir_preflight" (that is how fault plants
    drive a refusal without filling a real disk)."""
    if _preflight_state["done"]:
        return _preflight_state["result"]
    block = (cfg or {}).get("tmpdir_preflight") or {}
    floors = {k: block[k] for k in
              ("tmpdir_floor_bytes", "workspace_floor_bytes",
               "system_tmp_floor_bytes") if k in block}
    workspace_dir = None
    if cfg and cfg.get("runs_dir"):
        workspace_dir = Path(cfg["runs_dir"])
    result = tp.run_preflight(
        SCRATCH_ROOT, workspace_dir=workspace_dir, floors=floors,
        retention_age_s=block.get("retention_age_s", tp.RETENTION_AGE_S),
        retention_max_bytes=block.get("retention_max_bytes",
                                      tp.RETENTION_MAX_BYTES))
    _preflight_state.update(done=True, result=result)
    return result


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_request(method, path, payload, headers):
    """The existing surrogate/token request build, carrying the
    broker's headers (If-None-Match) through. Auth is unchanged."""
    data = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Accept": "application/vnd.github+json",
            "Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(
        API + path, data=data, method=method, headers=hdrs)
    if dc is not None:
        # Muse host: auth rides the custom.github surrogate (unchanged).
        dc.add_surrogate_to_request(req, "custom.github", allowed_hosts=["api.github.com"])
    else:
        # Railway runner: no surrogate on the box; the statuses token
        # The operator mints goes in HOLOCI_GITHUB_TOKEN on the service.
        token = os.environ.get("HOLOCI_GITHUB_TOKEN")
        if not token:
            raise RuntimeError(
                "no GitHub auth: set HOLOCI_GITHUB_TOKEN (Railway runner) "
                "or run on a Muse host with the custom.github surrogate")
        req.add_header("Authorization", f"Bearer {token}")
    return req


def _get_broker():
    key = (str(BROKER_ROOT), str(PAUSE_MARKER), str(REPAIR_ROOT),
           str(BLOB_CACHE_ROOT))
    if _broker_state["key"] != key:
        transport = gb.urlopen_transport(
            _make_request,
            opener=lambda req, timeout=120: urllib.request.urlopen(
                req, timeout=timeout))
        broker = gb.Broker(
            transport, BROKER_ROOT, PAUSE_MARKER,
            failure_recorder=RepeatFailure(REPAIR_ROOT).record)
        _broker_state.update(key=key, broker=broker,
                             cache=gb.BlobCache(broker, BLOB_CACHE_ROOT))
    return _broker_state["broker"], _broker_state["cache"]


def gh(method, path, payload=None, slug=None, priority="ci",
       conditional=False):
    """Every GitHub call HoloCI makes, through the one broker door:
    pause check first, budget, throttle, ledger, stop-dead on 403/429.
    HoloCI is priority ci; the verdict status write rides merge
    priority so a finished grade's status never starves."""
    broker, _ = _get_broker()
    return broker.call(method, path, payload, priority=priority,
                       conditional=conditional)

def _is_rate_limit(e):
    """A real GitHub rate limit: 429 always; 403 only with a
    rate-limit signal (Retry-After, an exhausted quota header, or
    the rate-limit message). A plain 403 is a refused request, not
    a rate limit, and stays distinguishable from one."""
    if isinstance(e, gb.RateLimitStop):
        return True   # broker stop-dead: 403/429 or standing marker
    if not isinstance(e, urllib.error.HTTPError):
        return False
    if e.code == 429:
        return True
    if e.code != 403:
        return False
    headers = {}
    try:
        headers = {str(k).lower(): str(v)
                   for k, v in (e.headers or {}).items()}
    except Exception:
        pass
    if "retry-after" in headers:
        return True
    if headers.get("x-ratelimit-remaining") == "0":
        return True
    try:
        body = e.read().decode(errors="replace").lower()
    except Exception:
        body = ""
    return "rate limit" in body or "abuse detection" in body


def gh_or_none(method, path, payload=None, **kw):
    try:
        return gh(method, path, payload, **kw)
    except Exception as e:
        if _is_rate_limit(e) or isinstance(e, gb.BudgetRefused):
            raise  # stop dead: never retry or route around a limit
        return None


# ---------------------------------------------------------------- state

class State:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:
            self.data = {"repos": {}}
        self.data.setdefault("repos", {})

    def repo(self, name):
        return self.data["repos"].setdefault(
            name, {"seen": {}, "last_poll": None, "last_run_sha": None,
                   "last_verdict": None, "events": []})

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)


# ---------------------------------------------------------------- checkout

def checkout(slug, sha, dest):
    """Clean tree at sha: one tree call + changed blobs only, serial,
    from the shared hash-verified cache. Returns (files, skipped)."""
    gb.require_unpaused(PAUSE_MARKER)
    broker, cache = _get_broker()
    return gb.make_checkout(broker, cache, priority="ci")(slug, sha, dest)


def _cached_blob(slug, sha):
    """One blob through cache/broker (registry); pause checked first
    even for a cache hit, so a standing marker means no leg runs."""
    gb.require_unpaused(PAUSE_MARKER)
    _, cache = _get_broker()
    data, _hit = cache.get(slug, sha, priority="ci")
    return data

# ---------------------------------------------------------------- suites

FAILED_RE = re.compile(
    r"^(?:FAILED|ERROR|SUBFAILED.*?(?= \S+::)) (.+?)(?: - .*)?$", re.M)
PASSED_RE = re.compile(r"^PASSED (.+?)$", re.M)
SUMMARY_RE = re.compile(r"(\d+) (failed|passed|skipped|errors?|deselected)")
# pytest's closing line ("3 passed, 1 skipped in 0.12s"). It is
# printed only when a session runs to its end.
CLOSING_RE = re.compile(
    r"^(?:=+ )?(\d+ [a-z]+[^\n]*?) in \d[\d.]*s\b[^\n]*$", re.M)
# Pinned on the command line so the tree under test cannot change
# them from its own addopts: every pass, failure and error is listed, the
# closing line is printed, and the run never stops at the first
# failure (a baseline failure would otherwise hide every later one).
PYTEST_PINS = ["--verbosity=-1", "-rfEp", "--maxfail=0", "--color=no",
               "--tb=no", "-p", "no:cacheprovider"]


def run_suite(suite, tree_dir, python, timeout):
    """Run one pytest suite; return a result dict.

    Exit code 0 alone is not a pass. A suite is ERROR (ungradeable,
    with the reason in "note") when pytest did not finish, when no
    test passed or failed, or when the listed failures do not account
    for the counted ones. Setup and teardown errors and failed
    subtests count as failures of their test.

    Bound: the tests run in the same process as pytest, so code that
    forges pytest's own output is outside what this can catch."""
    cmd = [python, "-m", "pytest", *suite["paths"], *PYTEST_PINS]
    refused = {"name": suite["name"], "status": "ERROR", "rc": None,
               "failed_ids": [], "counts": {}}
    try:
        with suite_env.isolated(tree_dir, python, suite.get("env")) as iso:
            p = subprocess.run(cmd, cwd=tree_dir, capture_output=True,
                               text=True, timeout=timeout, **iso)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        return {**refused, "note": f"timeout after {timeout}s"}
    except suite_env.SuiteRefused as e:
        return {**refused, "note": f"not run: {e}"}
    listed = [m.group(1).strip() for m in FAILED_RE.finditer(p.stdout)]
    failed = sorted(set(listed))
    closing = CLOSING_RE.findall(p.stdout)
    counts = {}
    for n, kind in SUMMARY_RE.findall(closing[-1] if closing else ""):
        counts[kind.rstrip("s")] = counts.get(kind.rstrip("s"), 0) + int(n)
    n_bad = counts.get("failed", 0) + counts.get("error", 0)
    # By name, not from the closing line: that counts a failed subtest
    # or teardown on top of its test, so repairs would look like losses.
    counts["ran"] = len(set(failed) | {
        m.strip() for m in PASSED_RE.findall(p.stdout)})
    note = ""
    if rc not in (0, 1):
        note = f"pytest exit code {rc}"
    elif not closing:
        note = "pytest ended before finishing its run"
    elif not counts.get("passed", 0) and not n_bad:
        note = "no test passed or failed"
    elif len(listed) < n_bad or (rc == 1 and not failed):
        note = (f"pytest exit code {rc} with {n_bad} failures counted "
                f"but {len(listed)} listed")
    status = "ERROR" if note else "FAIL" if failed else "PASS"
    return {"name": suite["name"], "status": status, "rc": rc,
            "failed_ids": failed, "counts": counts, "note": note}


def ungradeable_reasons(suites, registry, skipped_blobs):
    """Every reason this run cannot be called green, whatever its
    failure set says. Shared by the daemon and the mesh node so the
    two cannot drift apart."""
    out = [f"{s['name']}: {s['note']}" for s in suites
           if s["status"] == "ERROR"]
    out += registry.get("unverified", [])
    out += [f"checkout: {p} is over the size limit and was left out"
            for p in (skipped_blobs or []) if p.endswith(".py")]
    return out


# ---------------------------------------------------------------- verdict + filing

def reports_dir(cfg, cfg_repo):
    """Where verdict reports live on disk. By design the gate's
    token carries no Contents write, so reports are local files:
    HOLOCI_REPORTS_DIR wins, then the repo config's
    reports_local_dir, then <tree>/reports."""
    env = os.environ.get("HOLOCI_REPORTS_DIR")
    if env:
        return Path(env).expanduser()
    if cfg_repo.get("reports_local_dir"):
        return Path(cfg_repo["reports_local_dir"]).expanduser()
    return Path(__file__).parent / "reports"


def file_report(cfg, cfg_repo, rel_name, content):
    """Write the report under the local reports directory. Returns
    "written", or "unchanged" when identical bytes already sit there.
    No GitHub call of any kind — the report leg is disk-only."""
    dest = reports_dir(cfg, cfg_repo) / rel_name
    data = content.encode()
    if dest.exists() and dest.read_bytes() == data:
        return "unchanged"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return "written"


NOT_JUDGED = "NOT JUDGED"
DOCS_ONLY_NOTE = (f"{NOT_JUDGED}: only documents changed, so no test ran. "
                  "This is not a pass.")


def status_state(verdict):
    """GitHub's word for a verdict. NOT JUDGED is "pending": the one
    state that is neither a pass nor a failure."""
    return {"GREEN": "success", NOT_JUDGED: "pending"}.get(
        verdict, "failure")


def post_status(cfg_repo, sha, verdict, description):
    slug = cfg_repo["slug"]
    state = status_state(verdict)
    return gh_or_none("POST", f"/repos/{slug}/statuses/{sha}",
                      {"state": state, "context": cfg_repo["status_context"],
                       "description": description[:140]},
                      priority="merge")


def render_report(repo_name, sha, ref_label, verdict, suites, baseline,
                  new_failures, still_failing, no_longer_failing, run_dir,
                  registry=None, ungradeable=(), below_floor=()):
    lines = [f"# HoloCI — {repo_name} — {verdict}",
             "",
             f"- sha: `{sha}`",
             f"- ref: {ref_label}",
             f"- run (UTC): {now_iso()}",
             f"- verdict: **{verdict}** (no failures beyond the "
             "recorded baseline is GREEN; the gated repo's "
             "branch protection requires this status)",
             f"- tree: {run_dir}",
             "",
             "## Suites",
             "",
             "| suite | result | passed | failed | skipped |",
             "|---|---|---|---|---|"]
    for s in suites:
        c = s["counts"]
        lines.append(f"| {s['name']} | {s['status']} | {c.get('passed', 0)} "
                     f"| {c.get('failed', len(s['failed_ids']))} | {c.get('skipped', 0)} |")
    lines += ["",
              f"Baseline: {baseline['source']}",
              f"Baseline failures still present: {len(still_failing)}; "
              f"no longer failing: {len(no_longer_failing)}.",
              ""]
    if ungradeable:
        lines += ["## Ungradeable", "",
                  "This run cannot be called green:", ""]
        lines += [f"- {r}" for r in ungradeable]
        lines.append("")
    if below_floor:
        lines += ["## Fewer tests than the floor", ""]
        lines += [f"- {r}" for r in below_floor]
        lines.append("")
    if new_failures:
        lines += ["## New failures (not in baseline)", ""]
        lines += [f"- `{f}`" for f in new_failures]
        lines.append("")
    else:
        lines += ["No failures beyond the recorded baseline.", ""]
    if registry is not None:
        lines += ["", "## Fix registry", ""]
        if registry.get("note"):
            lines.append(f"- {registry['note']}")
        else:
            lines.append(f"- {registry.get('checked', 0)} registered "
                         "invariants checked (presence + guard pass).")
        for w in registry.get("warnings", []):
            lines.append(f"- REVERT WATCH: {w}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------- the fix registry
# The landed-fix registry (ops/fix-registry.json, the operator's directive
# 2026-12-07): old work must not ride back into production inside
# new work. The registry is read FROM MAIN, never from the tree
# under grade, so a PR cannot unregister its own revert. Per run:
# every registered guard test must be PRESENT in the tree and must
# PASS (run directly, whatever suite it lives in); and a PR diff
# that deletes lines in files main changed after the PR's base is
# NAMED in the report — RED when the file carries a registered
# invariant or its guard.

def load_registry(slug, branch="main"):
    """The registry from the gated branch; {"entries": []} plus an
    "absent" flag when the branch was read whole and carries none;
    None when it could not be read (never the same thing as absent)."""
    # Read via the git blobs route, never the contents API: the
    # contents API serves cached copies of heavily-fetched paths
    # (a recorded operator finding, 2026-12-07), and a
    # stale registry read would grade against yesterday's invariants.
    head = gh_or_none("GET", f"/repos/{slug}/git/ref/heads/{branch}",
                      conditional=True)
    if not head:
        return None
    tree_sha = (head.get("object") or {}).get("sha")
    if not tree_sha:
        return None
    tree = gh_or_none("GET", f"/repos/{slug}/git/trees/{tree_sha}?recursive=1")
    if not tree or not isinstance(tree.get("tree"), list):
        return None
    blob_sha = None
    for e in tree["tree"]:
        if e.get("path") == "ops/fix-registry.json" and e.get("type") == "blob":
            blob_sha = e.get("sha")
            break
    if not blob_sha:
        return None if tree.get("truncated") else {"entries": [],
                                                   "absent": True}
    try:
        data = _cached_blob(slug, blob_sha)   # cache/broker, hash-verified
    except Exception as e:
        if _is_rate_limit(e) or isinstance(e, gb.BudgetRefused):
            raise
        return None
    try:
        reg = json.loads(data.decode())
    except Exception:
        return None
    if not isinstance(reg, dict) or not isinstance(reg.get("entries"), list):
        return None
    return reg


def _run_guard(python, target, run_dir):
    """None when the guard ran and passed; else why it did not. A
    guard that was skipped or cut short has guarded nothing."""
    try:
        r = run_suite({"name": "guard", "paths": [target]}, run_dir,
                      python, 900)
    except Exception as e:
        return f"guard failed: {target} — {type(e).__name__}"
    if r["status"] == "PASS":
        return None
    if r["status"] == "FAIL":
        return f"guard failed: {target}"
    return f"guard failed: {target} — {r['note']}"


def registry_leg(cfg, cfg_repo, sha, ref_label, run_dir):
    out = {"failures": [], "warnings": [], "note": "", "checked": 0,
           "unverified": []}
    reg = load_registry(cfg_repo["slug"], cfg_repo["branch"])
    if reg is None:
        out["note"] = (f"registry unreadable from {cfg_repo['branch']} — "
                       "leg unverified this run")
        out["unverified"].append("fix registry: " + out["note"])
        return out
    if reg.get("absent"):
        out["note"] = f"no fix registry on {cfg_repo['branch']}"
    entries = reg.get("entries", [])
    out["checked"] = len(entries)
    python = cfg_repo["python"]
    guard_paths = {}
    invariant_files = {}
    for e in entries:
        gpath = e["guard_test"].partition("::")[0]
        guard_paths[gpath] = e
        for f in e.get("files", []):
            invariant_files[f] = e
    for e in entries:
        guard = e["guard_test"]
        gpath, _, gname = guard.partition("::")
        f = Path(run_dir) / gpath
        if not gname:
            # Plain-path guard (no pytest target — e.g. a node client
            # test). Verify presence in the tree and test shape for its
            # kind; execution needs the client's dependency tree, which
            # the runner's bare checkout does not carry, so the report
            # names that limit as a warning instead of pretending to run
            # it — and instead of the old behavior, which searched the
            # file for a Python def and so reported every such guard
            # "missing" forever (found 2026-12-09 on the signed-out
            # entry: every head red on this leg since that guard landed).
            # A guard file that vanished still goes red: that is the
            # class this leg exists to catch. An unknown plain-path
            # kind fails closed as unrunnable.
            if not f.exists():
                out["failures"].append(
                    f"registry:{e['id']} (guard missing: {guard})")
                continue
            if f.suffix == ".py":
                # A plain Python guard IS runnable: the whole file is
                # the guard (a registered plain file with no ::target,
                # where "unrunnable" turned every head registry-red
                # from that landing, main included).
                why = _run_guard(python, gpath, run_dir)
                if why:
                    out["failures"].append(f"registry:{e['id']} ({why})")
                continue
            shape = {".mjs": "node:test", ".js": "node:test"}.get(f.suffix)
            if shape is None:
                out["failures"].append(
                    f"registry:{e['id']} (guard unrunnable: {guard})")
                continue
            if shape not in f.read_text(errors="ignore"):
                out["failures"].append(
                    f"registry:{e['id']} (guard missing: {guard})")
                continue
            out["warnings"].append(
                f"registry:{e['id']} guard presence-verified only "
                f"(execution needs client deps the runner lacks: {guard})")
            continue
        if not f.exists() or f"def {gname}(" not in f.read_text(errors="ignore"):
            out["failures"].append(
                f"registry:{e['id']} (guard missing: {guard})")
            continue
        why = _run_guard(python, f"{gpath}::{gname}", run_dir)
        if why:
            out["failures"].append(f"registry:{e['id']} ({why})")
    m = re.match(r"PR #(\d+)", ref_label or "")
    if m:
        slug = cfg_repo["slug"]
        num = int(m.group(1))
        pr = gh_or_none("GET", f"/repos/{slug}/pulls/{num}")
        main_sha = None
        ref = gh_or_none("GET", f"/repos/{slug}/git/ref/heads/{cfg_repo['branch']}")
        if ref:
            main_sha = ref["object"]["sha"]
        if not (pr and main_sha):
            out["unverified"].append(
                f"revert check: PR #{num} or the branch tip was unreadable")
        else:
            base = pr["base"]["sha"]
            cmp_main = gh_or_none(
                "GET", f"/repos/{slug}/compare/{base}...{main_sha}")
            if cmp_main is None:
                out["unverified"].append(
                    "revert check: the branch comparison was unreadable")
            main_changed = {f["filename"]
                            for f in (cmp_main or {}).get("files", [])}
            page, pr_files_list = 1, []
            while True:
                batch = gh_or_none(
                    "GET", f"/repos/{slug}/pulls/{num}/files"
                           f"?per_page=100&page={page}")
                if batch is None:
                    out["unverified"].append(
                        f"revert check: PR #{num}'s file list was unreadable")
                    break
                pr_files_list.extend(batch)
                if len(batch) < 100:
                    break
                page += 1
            for pf in pr_files_list:
                fn = pf["filename"]
                if pf.get("deletions", 0) > 0 and fn in main_changed:
                    e = invariant_files.get(fn) or guard_paths.get(fn)
                    if e:
                        out["failures"].append(
                            f"registry:{e['id']} (invariant reverted: "
                            f"PR #{num} deletes lines in {fn}, which "
                            "main changed after the PR's base)")
                    else:
                        out["warnings"].append(
                            f"PR #{num} deletes lines in {fn}, which "
                            "main changed after the PR's base — a "
                            "stale-base landing shape; re-base and "
                            "confirm the deletions are intended")
    return out


def run_once(cfg, cfg_repo, sha, ref_label, state):
    ensure_preflight(cfg)   # Dec-14 TMPDIR preflight, once per process
    name = cfg_repo["name"]
    baseline = json.loads(Path(cfg_repo["baseline_file"]).read_text())
    baseline_ids = set(baseline["failed_ids"])
    run_dir = Path(cfg["runs_dir"]) / f"{name}-{sha[:10]}-{int(time.time())}"
    n_files, skipped = checkout(cfg_repo["slug"], sha, run_dir)
    suites = [run_suite(s, run_dir, cfg_repo["python"], cfg.get("suite_timeout", 1200))
              for s in cfg_repo["suites"]]
    all_failed = sorted(set().union(*[set(s["failed_ids"]) for s in suites])) if suites else []
    new_failures = [f for f in all_failed if f not in baseline_ids]
    still = [f for f in all_failed if f in baseline_ids]
    gone = sorted(baseline_ids - set(all_failed))
    reg = registry_leg(cfg, cfg_repo, sha, ref_label, run_dir)
    new_failures = new_failures + reg["failures"]
    ungradeable = ungradeable_reasons(suites, reg, skipped)
    rs = state.repo(name)
    is_main = ref_label == cfg_repo["branch"]
    below = count_floor.shortfalls(suites, count_floor.of(rs), is_main)
    verdict = "RED" if (new_failures or ungradeable or below) else "GREEN"
    report = render_report(name, sha, ref_label, verdict, suites, baseline,
                           new_failures, still, gone, str(run_dir),
                           registry=reg, ungradeable=ungradeable,
                           below_floor=below)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rname = f"{stamp}-{sha[:10]}-{verdict.lower()}.md"
    rdir = reports_dir(cfg, cfg_repo)
    filed = file_report(cfg, cfg_repo, rname, report)
    rpath = str(rdir / rname)
    summary = "; ".join(
        f"{s['name']} {s['counts'].get('passed', 0)}p/{len(s['failed_ids'])}f"
        for s in suites)
    desc = f"{verdict}: {summary}; {len(new_failures)} new vs baseline"
    if below:   # ahead of the counts: the status is cut at 140
        desc = (f"{verdict}: fewer tests than the floor ({below[0]}); "
                f"{len(new_failures)} new vs baseline; {summary}")
    if ungradeable:
        desc = (f"{verdict}: ungradeable ({ungradeable[0]}); "
                f"{len(new_failures)} new vs baseline; {summary}")
    post_status(cfg_repo, sha, verdict, desc)
    if is_main:
        count_floor.learn(rs, sha, suites, now_iso())
    rs["seen"][sha] = {"verdict": verdict, "ref": ref_label, "at": now_iso(),
                       "report": rpath, "filed": filed}
    if below:   # graded again once the floor is changed
        rs["seen"][sha]["floor_rev"] = rs.get("floor_rev", 0)
    rs["last_run_sha"] = sha
    rs["last_verdict"] = verdict
    rs["last_activity"] = rs["seen"][sha]["at"]
    state.save()
    return {"verdict": verdict, "report_path": rpath, "report_dir": str(rdir),
            "new_failures": new_failures, "ungradeable": ungradeable,
            "below_floor": below,
            "suites": suites,
            "tree_files": n_files, "skipped_blobs": skipped}


# ---------------------------------------------------------------- polling

def commit_files(slug, sha):
    c = gh_or_none("GET", f"/repos/{slug}/commits/{sha}")
    if not c:
        return None
    return [f["filename"] for f in c.get("files", [])]


# ------------------------------------------------------- the merge gate
# The docs-only skip (approved design, 2026-12-07): a PR whose diff
# is entirely documents is not run. Nothing was tested, so its status
# is NOT JUDGED: neither green nor red, and never a pass.
# The rule is EXTENSION-based, never directory-based — research/
# holds .py and docs/ holds data, so a directory rule would lie.
# A document is prose or an image: extensions that cannot execute,
# cannot be imported, and cannot be read by the suites as code,
# config, or fixture data (.json and .csv are data and stay code
# class; extensionless files stay code class). The full run fires
# the moment ANY file is outside the set — that condition is the
# skip's whole safety, kept exact. A skipped PR's merge still lands
# on main, and main's own run grades the merged tree there.
DOC_EXTS = {".md", ".txt", ".png", ".jpg", ".jpeg", ".gif", ".svg",
            ".webp"}


def is_docs_only(filenames):
    """True iff every filename is a document by extension. An empty
    or unknown file list is NOT docs-only (fail toward the run)."""
    if not filenames:
        return False
    for f in filenames:
        ext = "." + f.rsplit(".", 1)[-1].lower() if "." in f else ""
        if ext not in DOC_EXTS:
            return False
    return True


def from_fork(pr, slug):
    """True unless the PR's head lives in the gated repo itself. Its
    author needed write access to put it there; a fork's author needed
    none, so a fork's code is never run. A head repo that is missing
    or deleted counts as a fork."""
    repo = (pr.get("head") or {}).get("repo") or {}
    return str(repo.get("full_name") or "").lower() != slug.lower()


def pr_files(slug, number):
    """All filenames in a PR's diff (paginated). A renamed file
    counts under both names: a.py renamed to a.md removes code."""
    out, page = [], 1
    while True:
        batch = gh("GET", f"/repos/{slug}/pulls/{number}/files"
                          f"?per_page=100&page={page}") or []
        for f in batch:
            out.append(f["filename"])
            if f.get("previous_filename"):
                out.append(f["previous_filename"])
        if len(batch) < 100:
            return out
        page += 1


def audit_decision(status_state, comments, docs_only=False):
    """The break-glass audit's verdict for one merged PR: 'clean'
    when the head's HoloCI status was success at merge, or when a
    BREAK-GLASS comment carries the reason; 'not-judged' when it
    changed only documents; 'file' otherwise."""
    if status_state == "success":
        return "clean"
    for c in comments or []:
        if "BREAK-GLASS:" in (c.get("body") or ""):
            return "clean"
    return "not-judged" if docs_only else "file"


def audit_merges(cfg, cfg_repo, state):
    """The logged break-glass (approved design, 2026-12-07): merges
    that landed while their head's HoloCI status was not success
    are lawful only with a BREAK-GLASS: comment on the PR. Any
    other such merge is written as a failing HoloCI/break-glass
    status on the merge commit, with the finding in its
    description (token scope, by design: the gate's token is
    scoped to Commit statuses write, Contents read and PRs read,
    with no Issues write, and that scope is a design invariant). A
    failed write never marks a PR audited: it is logged, and the
    PR stays unaudited so the next pass retries. An unreadable
    status or comments read is UNREADABLE, never absence: it is
    logged as unknown, nothing is posted, and the PR stays
    unaudited; only a successfully read
    absent/non-success status plus successfully read comments may
    file. A real rate limit (429, or 403 with a rate-limit signal)
    stops the pass dead. Inert until
    config enforce_from (an ISO timestamp) is set at enforcement;
    only merges after that stamp are audited. Returns
    {complete, retry_owed, filed}: unreadable inputs and failed
    writes are the retry items, so run_incremental_audit never marks
    a partial pass audited."""
    enforce_from = cfg_repo.get("enforce_from")
    if not enforce_from:
        return {"complete": True, "retry_owed": [], "filed": []}
    name, slug = cfg_repo["name"], cfg_repo["slug"]
    rs = state.repo(name)
    audited = rs.setdefault("audited_merges", {})
    closed = gh("GET", f"/repos/{slug}/pulls?state=closed"
                       "&sort=updated&direction=desc&per_page=50",
                conditional=True) or []
    filed, retry_owed = [], []
    for pr in closed:
        merged_at = pr.get("merged_at")
        if not merged_at or merged_at < enforce_from:
            continue
        num = str(pr["number"])
        if num in audited:
            continue
        head = (pr.get("head") or {}).get("sha") or ""
        try:
            status = gh("GET", f"/repos/{slug}/commits/{head}/status")
            if (not isinstance(status, dict)
                    or not isinstance(status.get("statuses"), list)):
                raise ValueError("combined status payload is not "
                                 "a statuses list")
            mine = [s for s in status["statuses"]
                    if s.get("context") == cfg_repo["status_context"]]
            if mine and not mine[0].get("state"):
                raise ValueError("HoloCI status carries no state")
            status_state = mine[0]["state"] if mine else None
            # The status is a claim about the PR as it then was; its
            # base may have moved since. Look at what was merged.
            docs_only = False
            if (status_state == "pending" and str(mine[0].get(
                    "description")).startswith(NOT_JUDGED)):
                files = pr_files(slug, pr["number"])
                if not files:
                    raise ValueError("file list unreadable")
                docs_only = is_docs_only(files)
            comments = gh(
                "GET", f"/repos/{slug}/issues/{pr['number']}/comments"
                       "?per_page=100")
            if not isinstance(comments, list):
                raise ValueError("comments payload is not a list")
            if any(not isinstance(c, dict)
                   or not isinstance(c.get("body"), str)
                   for c in comments):
                raise ValueError("comments payload carries a "
                                 "malformed entry or body")
        except Exception as e:
            if _is_rate_limit(e):
                state.save()
                raise  # stop dead: no retry, no alternate route
            # Unknown, not absent: post nothing, mark nothing.
            print(f"HoloCI break-glass audit: PR #{pr['number']} "
                  f"inputs UNREADABLE ({type(e).__name__}: {e}); "
                  "verdict unknown, PR left unaudited for the "
                  "next pass", file=sys.stderr)
            retry_owed.append({"pr": pr["number"], "reason": "unreadable"})
            continue
        verdict = audit_decision(status_state, comments, docs_only)
        if verdict == "file":
            merge = pr.get("merge_commit_sha") or ""
            description = (
                f"PR #{pr['number']} merged without green HoloCI "
                f"({status_state or 'absent'}) or a BREAK-GLASS: "
                "reason; file it on the PR or re-grade its tree")
            try:
                if not merge:
                    raise ValueError("merged PR carries no "
                                     "merge_commit_sha")
                written = gh(
                    "POST", f"/repos/{slug}/statuses/{merge}",
                    {"state": "failure",
                     "context": "HoloCI/break-glass",
                     "description": description[:140]})
                if not written:
                    raise ValueError("status write returned nothing")
            except Exception as e:
                if _is_rate_limit(e):
                    state.save()
                    raise  # stop dead: no retry, no alternate route
                # Never mark a failed write audited: log it
                # and leave the PR unaudited so the next pass retries.
                print(f"HoloCI break-glass audit: PR #{pr['number']} "
                      f"status write failed ({type(e).__name__}: {e}); "
                      "PR left unaudited for the next pass",
                      file=sys.stderr)
                retry_owed.append({"pr": pr["number"],
                                   "reason": "status-write-failed"})
                continue
            filed.append(pr["number"])
        audited[num] = {"verdict": verdict, "at": now_iso(),
                        "head": head[:12]}
    state.save()   # persisted either way, complete or partial
    return {"complete": not retry_owed, "retry_owed": retry_owed,
            "filed": filed}


def poll_repo(cfg, cfg_repo, state):
    gb.require_unpaused(PAUSE_MARKER)   # in-process, before every poll
    name, slug = cfg_repo["name"], cfg_repo["slug"]
    rs = state.repo(name)
    rs["last_poll"] = now_iso()
    rs["last_activity"] = rs["last_poll"]
    count_floor.apply_request(state.path, name, rs, now_iso())
    rev = rs.get("floor_rev", 0)
    main_sha = gh("GET", f"/repos/{slug}/git/ref/heads/{cfg_repo['branch']}",
                  conditional=True)["object"]["sha"]
    prs = gh("GET", f"/repos/{slug}/pulls?state=open&per_page=100",
             conditional=True) or []
    queue = []

    def outdated(seen):   # below the floor, and the floor has changed
        return "floor_rev" in seen and seen["floor_rev"] != rev

    if main_sha not in rs["seen"] or outdated(rs["seen"][main_sha]):
        files = commit_files(slug, main_sha)
        report_dir = cfg_repo["report_dir"].rstrip("/") + "/"
        if files and all(f.startswith(report_dir) for f in files):
            rs["seen"][main_sha] = {"verdict": "skipped-report-only",
                                    "ref": cfg_repo["branch"], "at": now_iso()}
            rs.setdefault("events", []).append(
                {"type": "skipped-report-only", "sha": main_sha, "at": now_iso()})
        else:
            queue.append((main_sha, cfg_repo["branch"]))
    # No floor yet for a configured suite: main sets it, so grade main
    # even if it was seen before. Once per main head.
    if (count_floor.missing(rs, [s["name"] for s in
                                 cfg_repo.get("suites", [])])
            and rs.get("floor_tried") != main_sha):
        rs["floor_tried"] = main_sha
        if not queue:
            queue.append((main_sha, cfg_repo["branch"]))
    for pr in prs:
        head = pr["head"]["sha"]
        fork = from_fork(pr, slug)
        # Docs-only is a fact about a PR and its base, not about the
        # head: the same head can carry code in another PR.
        as_pr = f"{pr['number']}:{(pr.get('base') or {}).get('ref')}"
        seen = rs["seen"].get(head)
        # A refused fork head is graded once the same commit is
        # offered from the gated repo itself.
        if (seen is None or outdated(seen)
                or (seen.get("verdict") == "refused-fork" and not fork)
                or (seen.get("verdict") == "skipped-docs-only"
                    and as_pr not in seen.get("prs", []))):
            label = f"PR #{pr['number']} ({pr['head']['ref']})"
            if is_docs_only(pr_files(slug, pr["number"])):
                post_status(cfg_repo, head, NOT_JUDGED, DOCS_ONLY_NOTE)
                rs["seen"][head] = {
                    "verdict": "skipped-docs-only", "ref": label,
                    "prs": (seen or {}).get("prs", []) + [as_pr],
                    "at": now_iso()}
                rs.setdefault("events", []).append(
                    {"type": "skipped-docs-only", "sha": head,
                     "ref": label, "at": now_iso()})
                continue
            if fork:
                post_status(cfg_repo, head, "RED",
                            "not run: the code comes from a fork; push the "
                            "commit to this repo's own branch to grade it")
                rs["seen"][head] = {"verdict": "refused-fork",
                                    "ref": label, "at": now_iso()}
                rs.setdefault("events", []).append(
                    {"type": "refused-fork", "sha": head,
                     "ref": label, "at": now_iso()})
                continue
            queue.append((head, label))
    try:
        gb.run_incremental_audit(
            rs, main_sha, lambda: audit_merges(cfg, cfg_repo, state))
    finally:
        state.save()   # retry-owed persists even when the audit raised
    results = []
    for sha, label in queue:
        results.append(run_once(cfg, cfg_repo, sha, label, state))
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(Path(__file__).parent / "config.json"))
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--run-sha")
    ap.add_argument("--ref-label", default="manual")
    ap.add_argument("--repo")
    ap.add_argument("--lower-floor", metavar="REASON")
    args = ap.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    if args.lower_floor is not None:
        if args.repo not in [r["name"] for r in cfg["repos"]]:
            raise SystemExit("HoloCI: --lower-floor needs --repo with a "
                             "configured repo's name")
        try:
            note = count_floor.request_lowering(
                cfg["state_path"], args.repo, args.lower_floor)
        except (OSError, ValueError) as e:
            raise SystemExit(f"HoloCI: floor not lowered: {e}")
        print(json.dumps(note, indent=1))
        print("The daemon applies this at its next poll.")
        return
    if dc is None and not os.environ.get("HOLOCI_GITHUB_TOKEN"):
        # Fail at startup, with the fix named, instead of 401ing on the
        # first poll an hour into a Railway boot.
        print("HoloCI: no GitHub auth — set HOLOCI_GITHUB_TOKEN "
              "(Railway runner) or run on a Muse host with the "
              "custom.github surrogate.", file=sys.stderr)
        raise SystemExit(2)
    cfg["runs_dir"] = str(Path(cfg["runs_dir"]).expanduser())
    try:
        ensure_preflight(cfg)
    except tp.PreflightRefused as e:
        # No checkout, no suite, no GitHub call has happened or will:
        # the run refuses before it starts (exit 4, distinct from
        # the pause gate's 3).
        print(f"HoloCI: {e}", file=sys.stderr)
        raise SystemExit(4)
    state = State(cfg["state_path"])
    repos = cfg["repos"]
    if args.repo:
        repos = [r for r in repos if r["name"] == args.repo]
    if args.run_sha:
        if gb.pause_state(PAUSE_MARKER) is not None:
            print("HoloCI: pause marker standing; no GitHub calls",
                  file=sys.stderr)
            raise SystemExit(3)
        out = run_once(cfg, repos[0], args.run_sha, args.ref_label, state)
        print(json.dumps({k: out[k] for k in ("verdict", "report_path", "report_dir", "new_failures")}, indent=1))
        return
    while True:
        if gb.pause_state(PAUSE_MARKER) is not None:
            # Standing or malformed marker: skip the whole cycle, zero
            # GitHub calls. The daemon never probes whether a pause is
            # over; lifting the marker is the operator's explicit act.
            print("HoloCI: pause marker standing; cycle skipped, "
                  "no GitHub calls", file=sys.stderr)
            if not args.daemon:
                raise SystemExit(3)
            time.sleep(cfg.get("poll_seconds", 300))
            continue
        for r in repos:
            try:
                poll_repo(cfg, r, state)
            except Exception as e:  # keep the daemon alive; doctor watches heartbeat
                rs = state.repo(r["name"])
                poll_stamp = now_iso()
                rs.setdefault("events", []).append(
                    {"type": "poll-error", "error": f"{type(e).__name__}: {e}", "at": poll_stamp})
                state.save()
                if not isinstance(e, gb.RateLimitStop):
                    # Broker site already recorded 403/429; other poll
                    # errors count here, stable event_id per poll.
                    try:
                        RepeatFailure(REPAIR_ROOT).record(
                            "holoci-poll-error", f"{type(e).__name__}: {e}",
                            event_id=f"holoci-poll:{poll_stamp}:{type(e).__name__}")
                    except Exception as re_:
                        print(f"HoloCI: failure recording failed: {re_}",
                              file=sys.stderr)
        if not args.daemon:
            break
        time.sleep(cfg.get("poll_seconds", 300))


if __name__ == "__main__":
    main()
