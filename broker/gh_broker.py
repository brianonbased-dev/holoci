#!/usr/bin/env python3
"""Single house GitHub broker + content-addressed blob cache (staged).

Local prototype, 2026-12-13. Legitimate economy only: fewer, slower,
deduplicated requests on the ONE existing credential. No token or
account rotation, no rate-limit evasion, no alternate routes.

Why: HoloCI checkout() fetched every blob of every head separately
with 8 parallel workers (~1,380 blob GETs per grade, measured),
while successive PR trees differ by 3-6 blobs (measured locally).
That burst shape is what secondary limits punish.

Transport is injected: transport(method, path, payload, headers)
-> (status, headers_dict, body) where body is parsed JSON or None.
``urlopen_transport`` below is the live seam: urllib RAISES HTTPError
for 304/403/429 (review fault 1), so the adapter normalizes
raised and returned responses to that same triple before the broker
sees them. The request factory supplied at swap time wraps the
existing custom.github surrogate request, host api.github.com only,
and must carry the broker's headers (If-None-Match) through.

"Single door" is interprocess (review fault 2): a reentrant thread lock
plus an flock on <root>/broker.lock held across budget check,
throttle, wire call, ledger, ETag store, and blob-cache writes, so
separate daemon/desk/watch processes sharing one broker root cannot
race them. Processes that do not adopt the broker are outside the
claim, and REPORT.md says so.
"""
import base64
import contextlib
import email.utils
import fcntl
import hashlib
import http.client
import json
import math
import os
import re
import threading
import unicodedata
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path, PurePosixPath

PRIORITIES = ("merge", "ci", "watcher")  # merges first, watchers last
MAX_BLOB = 3_000_000
BLOB_MODES = ("100644", "100755", "120000")
# P18: the pause marker lives at the installation root — the
# parent of this broker directory — derived from this file,
# never from a home-directory layout.
DEFAULT_PAUSE_MARKER = Path(__file__).resolve().parent.parent / "PAUSED.json"


class RateLimitStop(RuntimeError):
    """403/429: stop dead. Pause marker written; no retry, ever."""


class PauseRefused(RateLimitStop):
    """Pause marker standing at entry or at the wire; zero transport.
    A RateLimitStop, so every stop-dead handler still catches it;
    named so guard/gh_call can keep their GithubPaused interface."""


class BudgetRefused(RuntimeError):
    """Local budget/priority refusal — no request was made."""


class IntegrityError(RuntimeError):
    pass


class LedgerIntegrityError(IntegrityError):
    """A wire call could not be accounted for; fail closed, no retry.
    Distinct from ordinary integrity refusals (e.g. an uncached 304)
    so an adapter preserving an old return shape cannot swallow it."""


class TripwireRefused(BudgetRefused):
    """Pre-limit tripwire firing; watcher calls stop, no wire call."""


class ProofSessionRefused(BudgetRefused):
    """Armed proof session refused a call BEFORE transport: cap
    reached, call outside the proof shape, session expired or
    malformed, or ledger state the session cannot account for.
    A BudgetRefused, so HoloCI's gh_or_none, gh_call, and the scoped
    adapter propagate it instead of swallowing it as an ordinary
    miss (zero wire for the refused call, always)."""


ERROR_BODY_LIMIT = 2000  # chars of a >=400 body an exception may carry

# Finite allowlist projection for >=400 bodies (2026-12-17,
# github-pr-500; the operator's decision after review cures 1-4).
# Four cures proved
# denylisting arbitrary credential key spellings is unbounded: every
# structural rule still had a next spelling. So the exception never
# carries the body -- it carries a projection whose whole contract is
# pinned here, and anything outside it is dropped by construction,
# whatever it is called:
#
#   Body must be a JSON object (a dict, or str/bytes parsing to one).
#   Exact, case-sensitive top-level keys, wrong types dropped, never
#   stringified:
#     message            str, <=500 chars
#     status             int 100-599 (bool excluded) or a 3-digit
#                        string in that range, normalized to int
#     documentation_url  str full-matching https://docs.github.com
#                        with an optional path and fragment, <=300
#                        chars; the query has no diagnostic need and
#                        is dropped
#     errors             list, first 10 items, dict items only, each
#                        projected to exact keys resource/field/code
#                        (str, [A-Za-z0-9_./ -]{1,64}) and message
#                        (str, <=300 chars); empty projections omitted
#   Every retained string: invisibles stripped (Unicode category C*
#   -- controls, BOM, zero-width, RTL overrides, private use --
#   except tab/newline/CR), known secret shapes redacted (below),
#   then capped with a named truncation. The name fields and the
#   x-github-request-id are shape-dropped whole on the same finite
#   shapes (the request id checked raw and sanitized, so a shape
#   joined by stripping cannot slip through). A retained string
#   whose stripped form starts "{" or "[" is structured text, not
#   prose, and is dropped whole -- invisibles go first, so a
#   control/BOM prefix cannot smuggle nested JSON back in. Unknown keys/values at every level are
#   dropped, unknown diagnostics (token_count, key_id, sha, author)
#   included: that loss is the named cost of a finite contract.
#   Empty body/dict stays "". A non-empty body with no allowlisted
#   field, a JSON non-object, and a non-JSON body are each dropped
#   with a named reason (non-JSON keeps only its char count); the
#   HTTP status and request id on the exception remain the diagnosis.
#   Final projection JSON is capped at ERROR_BODY_LIMIT with a named
#   truncation; body_truncated is true when any field, the errors
#   count, or the final text was capped (dropped unknown fields are
#   the contract, not truncation).
#
# Bound, honest, for ALL retained prose/URL: message, errors
# message/resource/field/code, the docs path/fragment, and the
# request id are server diagnostic text. An arbitrary secret the
# server itself places in any of them, in no known shape below,
# will appear, capped -- no projection that keeps the diagnostic
# can prevent that, prose-then-JSON included, and shape redaction
# is defence in depth, not a proof (a shape with a non-canonical
# tail or separator is not the canonical shape claimed). What is
# proven by construction is narrower and finite: no key outside
# the list above, no wrong-typed value, no non-JSON text, no docs
# query, and no known shape in a retained string reaches an
# exception. Ledger and pause marker never carry any of it.
_SECRET_SHAPES = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\bBasic\s+(?=[A-Za-z0-9+/=]*[0-9+/=])[A-Za-z0-9+/=]{8,}"),
    # Canonical HTTP credential headers only, whole value to end of
    # line -- a finite shape, not a key dictionary; other spellings
    # cannot arrive, because unknown keys and non-JSON never do.
    re.compile(r"(?im)\b(?:proxy-)?(?:authorization|cookie|set-cookie)"
               r"\s*[:=][^\r\n]*"),
    # Bare JWT/JWE: the eyJ header start, two to five parts total;
    # the JWE direct form's key part is empty.
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*){1,4}={0,2}"),
    # PEM and kin, terminated or truncated: PGP PRIVATE KEY BLOCK,
    # lowercase headers, RSA/EC/OPENSSH/ENCRYPTED; an unterminated
    # block redacts to the end of the scanned string.
    re.compile(r"(?i)-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
               r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|$)",
               re.S),
)
_URL_USERINFO = re.compile(r"(://[^/\s:@\"']*):[^/\s@\"']+@")
_DOC_URL = re.compile(r"(https://docs\.github\.com(?:/[^\s\"'?#]*)?)"
                      r"(?:\?[^\s\"'#]*)?(#[^\s\"']*)?")
_ERROR_NAME = re.compile(r"[A-Za-z0-9_./ -]{1,64}")
_SCAN_LIMIT = 10000  # chars of one string shape-scanned before capping


def _visible(text):
    """Text minus Unicode category C* (controls/BOM/zero-width/RTL/
    private use/surrogates), tab/newline/CR kept."""
    return "".join(c for c in text if c in "\t\n\r"
                   or not unicodedata.category(c).startswith("C"))


def _has_secret_shape(text):
    return any(pat.search(text) for pat in _SECRET_SHAPES) \
        or bool(_URL_USERINFO.search(text))


def _retained_string(value, cap):
    """(text or None, capped): one allowlisted string, or dropped."""
    if not isinstance(value, str):
        return None, False
    capped = len(value) > _SCAN_LIMIT
    text = _visible(value[:_SCAN_LIMIT])
    if text.strip()[:1] in ("{", "["):
        return None, False
    for pat in _SECRET_SHAPES:
        text = pat.sub("[redacted]", text)
    text = _URL_USERINFO.sub(r"\1:[redacted]@", text)
    if len(text) > cap:
        text, capped = text[:cap] + "...[truncated]", True
    return (text or None), capped


def _project_error_body(body):
    """(projection dict or None, capped) under the pinned contract."""
    out, capped = {}, False
    text, c = _retained_string(body.get("message"), 500)
    if text is not None:
        out["message"], capped = text, capped or c
    status = body.get("status")
    if isinstance(status, str) and re.fullmatch(r"[1-5][0-9]{2}", status):
        status = int(status)
    if isinstance(status, int) and not isinstance(status, bool) \
            and 100 <= status <= 599:
        out["status"] = status
    url = body.get("documentation_url")
    match = _DOC_URL.fullmatch(url) if isinstance(url, str) \
        and len(url) <= _SCAN_LIMIT else None
    if match:
        # Query dropped by construction; path + fragment only.
        text, c = _retained_string(match.group(1) + (match.group(2) or ""), 300)
        if text is not None:
            out["documentation_url"], capped = text, capped or c
    errors = body.get("errors")
    if isinstance(errors, list):
        capped = capped or len(errors) > 10
        kept = []
        for item in errors[:10]:
            if not isinstance(item, dict):
                continue
            one = {}
            for key in ("resource", "field", "code"):
                value = item.get(key)
                if isinstance(value, str) and _ERROR_NAME.fullmatch(value) \
                        and not _has_secret_shape(value):
                    one[key] = value
            text, c = _retained_string(item.get("message"), 300)
            if text is not None:
                one["message"], capped = text, capped or c
            if one:
                kept.append(one)
        if kept:
            out["errors"] = kept
    return (out or None), capped


def _bounded_error_body(body):
    """(text, truncated): allowlist projection, at most ERROR_BODY_LIMIT."""
    if body is None or body == {} or body == "" or body == b"":
        return "", False
    if isinstance(body, (bytes, bytearray, str)):
        text = bytes(body).decode("utf-8", "replace") \
            if isinstance(body, (bytes, bytearray)) else body
        if not text.strip():
            return "", False
        try:
            body = json.loads(text)
        except (TypeError, ValueError, RecursionError):
            return f"[body dropped: non-JSON, {len(text)} chars]", False
        if not isinstance(body, dict):
            return "[body dropped: JSON non-object]", False
        if not body:
            return "", False
    if not isinstance(body, dict):
        return "[body dropped: JSON non-object]", False
    projection, capped = _project_error_body(body)
    if projection is None:
        return "[body dropped: no allowlisted diagnostic fields]", False
    text = json.dumps(projection, ensure_ascii=False)
    if len(text) <= ERROR_BODY_LIMIT:
        return text, capped
    tail = f"...[truncated {len(text) - ERROR_BODY_LIMIT} chars]"
    return text[:ERROR_BODY_LIMIT - len(tail)] + tail, True

def _error_parts(body, headers):
    """(bounded redacted text, truncated, sanitized request-id)."""
    text, truncated = _bounded_error_body(body)
    rid = None
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == "x-github-request-id":
                # Same finite shapes, raw and sanitized: sanitizing
                # must neither hide a shape (Bearer<space>...) nor
                # join one (ghp_!...). Shape-dropped whole.
                raw = _visible(str(v))
                clean = re.sub(r"[^A-Za-z0-9:._-]", "", raw)
                if not _has_secret_shape(raw) and not _has_secret_shape(clean):
                    rid = clean[:128] or None
                break
    return text, truncated, rid


def _http_error(exc_type, status, method, path, body, headers):
    """HTTP >=400 exception carrying status + bounded redacted body.

    ``exc_type`` stays exactly what callers already catch: plain
    RuntimeError for ordinary >=400 (gh_call and github_guard test
    ``type(e) is RuntimeError``), RateLimitStop for 403/429. The
    message keeps its ``HTTP <code> <method> <path>`` prefix, then
    the GitHub request id when present, then the body. Ledger and
    pause marker never carry the body.
    """
    text, truncated, rid = _error_parts(body, headers)
    msg = f"HTTP {status} {method} {path}"
    if rid:
        msg += f" request-id={rid}"
    if text:
        msg += f": {text}"
    e = exc_type(msg)
    e.status = status
    e.response_body = text
    e.request_id = rid
    e.body_truncated = truncated
    return e


def _ledger_integrity_error(msg, status, body, headers):
    """Ledger/marker-error exception, body kept for >=400 (review cure 2).

    Diagnosis is hardest exactly when accounting failed, so a >=400
    LedgerIntegrityError carries the same bounded redacted body and
    attributes as _http_error. Fail-closed flow is unchanged; the
    ledger and pause marker still never carry the body. Below 400
    is outside the >=400 claim and attaches nothing.
    """
    if not isinstance(status, int) or status < 400:
        return LedgerIntegrityError(msg)
    text, truncated, rid = _error_parts(body, headers)
    if rid:
        msg += f" request-id={rid}"
    if text:
        msg += f": {text}"
    e = LedgerIntegrityError(msg)
    e.status = status
    e.response_body = text
    e.request_id = rid
    e.body_truncated = truncated
    return e


def parse_ledger(text):
    """Strict ledger parse: malformed lines fail closed, never skip.

    A ledger that silently drops lines undercounts consumption —
    exactly the failure the ledger exists to catch (review amendment).
    """
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError as e:
            raise IntegrityError(f"malformed ledger line {i}: {e}")
        if not isinstance(r, dict) or "kind" not in r:
            raise IntegrityError(f"malformed ledger line {i}: not a record")
        if r["kind"] == "call":
            _validate_call(r, i)
        out.append(r)
    return out


_CALL_KEYS = {"kind", "at", "method", "path", "priority", "status",
              "pid", "rate_limit", "scoped_clearance", "outcome",
              "error_type", "error", "caller", "installation", "tenant"}
_CALL_BASE = {"kind", "at", "method", "path", "priority", "pid", "outcome"}


def _validate_call(r, i):
    """Call-row schema (review adoption fault 2). A call that reached the
    wire is either outcome ``http`` WITH an integer status and no
    error fields, or outcome ``unknown`` (transport exception: it may
    have reached GitHub) with error_type/error and NO status — never
    a blend, never extra fields. Rows without ``outcome`` are the
    pre-cure legacy shape (status optional, error fields forbidden),
    so old ledgers and seeds still parse; new rows always carry it.
    Both outcomes are kind ``call``, so budget, tripwire, throttle,
    and proof accounting count unknown outcomes identically."""
    def bad(why):
        raise IntegrityError(f"malformed ledger line {i}: call {why}")
    if not set(r) <= _CALL_KEYS:
        bad(f"has extra fields {sorted(set(r) - _CALL_KEYS)}")
    # ``caller`` (github-tripwire gen 2, 2026-12-28): a deliberate,
    # reviewed widening of this closed schema. Optional like
    # ``scoped_clearance``; when present it is the free-form house
    # name the guard's caller volunteered, evidence not
    # authentication (pid stays on every row as the cross-check).
    # Absent means unattributed — never a default string.
    if "caller" in r and (not isinstance(r["caller"], str)
                          or not r["caller"]):
        bad("caller is not a non-empty string")
    # ``installation`` / ``tenant`` (service-shape M2, 2026-12-28):
    # the same deliberate widening, for the same reason — optional,
    # free-form house names the caller volunteers, evidence not
    # authentication. Absent means unattributed, which the budget
    # accounting reads as the house pseudo-installation
    # (``installation_of``), never as a default string on the row.
    for k in ("installation", "tenant"):
        if k in r and (not isinstance(r[k], str) or not r[k]):
            bad(f"{k} is not a non-empty string")
    at = r.get("at")
    # Range, not math.isfinite: a hand-corrupted 10**400 int must be
    # the named IntegrityError below, never an OverflowError (PF
    # bucket recheck Fault 4; same 2100-01-01Z bound as the windows).
    if (not isinstance(at, (int, float)) or isinstance(at, bool)
            or not 0 <= at <= 4_102_444_800):
        bad("lacks a finite at")
    if "status" in r and (not isinstance(r["status"], int)
                          or isinstance(r["status"], bool)
                          or not 100 <= r["status"] <= 599):
        bad("status is not an HTTP status")
    for k in ("rate_limit", "scoped_clearance"):
        if k in r and not isinstance(r[k], dict):
            bad(f"{k} is not a record")
    outcome = r.get("outcome", "legacy")
    if outcome == "legacy":
        if {"error_type", "error"} & set(r):
            bad("has error fields without outcome unknown")
        return
    if outcome not in ("http", "unknown"):
        bad(f"outcome {outcome!r} is not http/unknown")
    required = _CALL_BASE | ({"status"} if outcome == "http"
                             else {"error_type", "error"})
    allowed = required | {"scoped_clearance", "caller",
                          "installation", "tenant"} | (
        {"rate_limit"} if outcome == "http" else set())
    if not required <= set(r) <= allowed:
        bad(f"{outcome} fields {sorted(r)} do not match the schema")
    if (not isinstance(r["method"], str) or not r["method"]
            or not isinstance(r["path"], str) or not r["path"]
            or r["priority"] not in PRIORITIES
            or not isinstance(r["pid"], int)
            or isinstance(r["pid"], bool) or r["pid"] <= 0):
        bad("method/path/priority/pid malformed")
    if outcome == "unknown" and (
            not isinstance(r["error_type"], str) or not r["error_type"]
            or not isinstance(r["error"], str)):
        bad("unknown error fields malformed")


def evaluate_tripwire(records, now, hourly_budget=3000,
                      burst_per_minute=120, warn_fraction=0.6,
                      sustain_fraction=0.3):
    """Fires BEFORE the limit: burst rate, a projected hourly burn
    that is also sustained on the budget's own trailing hour, or a
    sustained trailing-hour burn at the warn fraction of budget.

    Recalibrated 2026-12-23 (github-tripwire gen 1): the projection
    leg alone annualized a trailing 10 minutes x6, and this system's
    dominant load shape is a finite ~6-minute blob-fetch burst
    (~300 calls, self-terminating) — two such bursts fired the
    tripwire while their trailing hours held 565/650 calls and core
    remaining never dropped below 2,465/5,000. A lone burst cannot
    satisfy the sustain floor (trailing-60 >= 30% of budget); a
    continuing burn satisfies it with most of the budget still in
    hand, and the sustained leg (trailing-60 >= 60% of budget)
    catches slower burns the projection leg cannot see. Named
    bound: a burn under ~29/min sustained stays silent — it can
    reach neither the budget's trailing-hour ceiling nor GitHub's
    5,000/hr core limit, and the quota windows still watch it."""
    calls = [r["at"] for r in records if r.get("kind") == "call"]
    last_min = sum(1 for t in calls if now - 60 <= t <= now)
    last_10 = sum(1 for t in calls if now - 600 <= t <= now)
    last_60 = sum(1 for t in calls if now - 3600 <= t <= now)
    projected = last_10 * 6
    reasons = []
    if last_min >= burst_per_minute:
        reasons.append(f"burst {last_min}/min >= {burst_per_minute}")
    if projected >= hourly_budget * warn_fraction \
            and last_60 >= hourly_budget * sustain_fraction:
        reasons.append(f"projected {projected}/hr >= "
                       f"{warn_fraction:.0%} of {hourly_budget} "
                       f"(sustained: {last_60} in trailing hour)")
    if last_60 >= hourly_budget * warn_fraction:
        reasons.append(f"sustained {last_60} in trailing hour >= "
                       f"{warn_fraction:.0%} of {hourly_budget}")
    return {"fire": bool(reasons), "reasons": reasons,
            "last_minute": last_min, "projected_hour": projected,
            "last_hour": last_60} if reasons else None


# -- gen 2 (2026-12-28): attribution composition, the approach leg, --
# -- and the readable budget state. The fire evaluator above is     --
# -- untouched; this layer is built AROUND it. Gen 2's two alerts   --
# -- were sums of independent finite commissioned bulk jobs, blind  --
# -- (no budget-state surface), unpaced (no pacing contract), and  --
# -- anonymous (no caller identity in the ledger). DESIGN.md in     --
# -- The tripwire spec is carried in the operator's record.            --

def _path_class(method, path):
    """Path class for composition counts: the repo slug, blob/tree/
    commit SHAs and numeric ids are folded, so a class names the
    SHAPE of the traffic (the peel's analyze_ledger.py classes)."""
    p = str(path).split("?")[0]
    p = re.sub(r"/repos/[^/]+/[^/]+", "/repos/O/R", p)
    p = re.sub(r"/git/blobs/[0-9a-f]+", "/git/blobs/SHA", p)
    p = re.sub(r"/git/trees/[0-9a-f]+", "/git/trees/SHA", p)
    p = re.sub(r"/git/commits/[0-9a-f]+", "/git/commits/SHA", p)
    p = re.sub(r"/commits/[0-9a-f]{7,}", "/commits/SHA", p)
    p = re.sub(r"/pulls/\d+", "/pulls/N", p)
    p = re.sub(r"/issues/\d+", "/issues/N", p)
    return f"{method} {p}"


def _window_composition(records, now):
    """Top callers / path classes over the trailing hour.

    Caller-less rows aggregate under "unattributed" — the honest
    name for the pre-gen-2 ledger, and for any caller that still
    does not volunteer a name. Up to 3 each, count-descending,
    name-ascending on ties (deterministic for identical inputs)."""
    calls = [r for r in records if r.get("kind") == "call"
             and now - 3600 <= r.get("at", 0) <= now]
    by_caller, by_path = {}, {}
    for r in calls:
        c = r.get("caller") or "unattributed"
        by_caller[c] = by_caller.get(c, 0) + 1
        pc = _path_class(r.get("method", "?"), r.get("path", "?"))
        by_path[pc] = by_path.get(pc, 0) + 1
    top_callers = [{"caller": c, "calls": n} for c, n in
                   sorted(by_caller.items(),
                          key=lambda kv: (-kv[1], kv[0]))[:3]]
    top_paths = [{"path_class": p, "calls": n} for p, n in
                 sorted(by_path.items(),
                        key=lambda kv: (-kv[1], kv[0]))[:3]]
    return {"top_callers": top_callers, "top_paths": top_paths}


def evaluate_approach(records, now, hourly_budget=3000,
                      sustain_fraction=0.4, projected_fraction=0.6,
                      floor_fraction=0.15):
    """The pre-limit leg (gen 2): fires BEFORE the fire evaluator,
    on the hour filling, not on the burn. Warning-only for every
    priority — it refuses nothing, and an approach is not a
    repeat-failure failure (only a fire is); it exists so a caller
    or a watcher hears the hour filling while there is still time
    to pace. Thresholds key on the SUMMED house budget via the same
    ``hourly_budget`` parameter the fire evaluator takes (mesh
    constraint, DESIGN.md SS7): never re-derive them from a
    per-node allocation. First calibrations (40% / 60%+15%),
    chosen against the two gen-2 windows; the proof replay reports
    the measured lead times."""
    calls = [r["at"] for r in records if r.get("kind") == "call"]
    last_min = sum(1 for t in calls if now - 60 <= t <= now)
    last_10 = sum(1 for t in calls if now - 600 <= t <= now)
    last_60 = sum(1 for t in calls if now - 3600 <= t <= now)
    projected = last_10 * 6
    reasons = []
    if last_60 >= hourly_budget * sustain_fraction:
        reasons.append(f"approach: {last_60} in trailing hour >= "
                       f"{sustain_fraction:.0%} of {hourly_budget}")
    if projected >= hourly_budget * projected_fraction \
            and last_60 >= hourly_budget * floor_fraction:
        reasons.append(f"approach: projected {projected}/hr >= "
                       f"{projected_fraction:.0%} of {hourly_budget} "
                       f"(filling: {last_60} in trailing hour)")
    if not reasons:
        return None
    return {"approach": True, "reasons": reasons,
            "last_minute": last_min, "projected_hour": projected,
            "last_hour": last_60,
            **_window_composition(records, now)}


def budget_state(records, now, hourly_budget=3000, reserves=None):
    """The readable budget state (gen 2): the same pre-call records
    the tripwire evaluates, at the same moment, reduced to one
    JSON-able dict — trailing counts, the projection, headroom per
    priority (budget less that priority's reserve less the trailing
    hour), both evaluators' current verdicts, and the hour's
    composition. Pure: no I/O, no clock of its own, no GitHub
    calls. ``reserves`` defaults mirror Broker's."""
    reserves = reserves or {"merge": 0, "ci": 200, "watcher": 800}
    calls = [r["at"] for r in records if r.get("kind") == "call"]
    last_10 = sum(1 for t in calls if now - 600 <= t <= now)
    last_60 = sum(1 for t in calls if now - 3600 <= t <= now)
    w = evaluate_tripwire(records, now, hourly_budget)
    a = evaluate_approach(records, now, hourly_budget)
    return {"kind": "budget-state", "at": now,
            "hourly_budget": hourly_budget,
            "trailing_60": last_60, "trailing_10": last_10,
            "projected_hour": last_10 * 6,
            "headroom": {p: hourly_budget - reserves[p] - last_60
                         for p in PRIORITIES},
            "tripwire": {"fire": bool(w),
                         "reasons": w["reasons"] if w else []},
            "approach": {"approach": bool(a),
                         "reasons": a["reasons"] if a else []},
            "installations": installation_budgets(records, now),
            **_window_composition(records, now)}


def write_budget_state(root, state):
    """Atomic write of budget-state.json (the quota-windows
    pattern: tmp + fsync + replace). Raises on failure; the
    Broker's evaluation point converts that to IntegrityError
    BEFORE transport, exactly as _quota_windows does — the house
    does not spend quota its state tracking cannot record."""
    path = Path(root) / "budget-state.json"
    tmp = path.with_name(
        f".budget-state.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w") as f:
            f.write(json.dumps(state, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


def read_budget_state(root, now=None, max_age=3600.0):
    """The reader surface for budget-state.json: any process may
    read the file without spending a call. Staleness is
    self-describing and fail-closed — a state older than the
    trailing window (``max_age``, default one hour), a missing
    file, or an unparseable one reads as UNKNOWN, never as zero:
    {"known": False, "stale": True, "state": None}. Consumers
    (github_guard.bulk_gate) treat unknown as *pace*, not
    *proceed*."""
    path = Path(root) / "budget-state.json"
    if now is None:
        now = time.time()
    try:
        state = json.loads(path.read_text())
        at = state["at"]
        if (not isinstance(at, (int, float)) or isinstance(at, bool)
                or not isinstance(state, dict)):
            raise ValueError("state carries no sane stamp")
    except (OSError, ValueError, KeyError, TypeError):
        return {"known": False, "stale": True, "state": None,
                "path": str(path)}
    age = now - at
    stale = age > max_age or age < -5   # -5: trivial clock skew only
    return {"known": not stale, "stale": stale, "age": age,
            "state": state, "path": str(path)}


# -- service-shape M2 (2026-12-28): per-installation budgets and --
# -- scoped pauses. The governor's discipline (SERVICE-DESIGN.md --
# -- SS6) with GitHub's meter changed: budgets are per            --
# -- installation, and the pause gains scope. On the PAT route    --
# -- the house is the single pseudo-installation HOUSE_INSTALLATION --
# -- and the global marker remains its pause, so day-one          --
# -- behaviour is the standing behaviour; the scoped machinery    --
# -- is what M3's real installations will spend.                  --

HOUSE_INSTALLATION = "house-pat"
DEFAULT_INSTALLATION_BUDGET = 3000
PAUSE_SCOPES = ("global", "tenant", "installation")
SCOPED_PAUSES_FILE = "scoped-pauses.json"


def installation_of(rec):
    """The installation a ledger record is attributed to. Rows
    without the field are the pre-M2 ledger and the PAT route's
    present: they belong to the house pseudo-installation — the
    bucket is named here, never written onto old rows."""
    inst = rec.get("installation")
    return inst if isinstance(inst, str) and inst else HOUSE_INSTALLATION


def installation_budgets(records, now, budgets=None):
    """Per-installation budget accounting: the gen-2 evaluators
    (tripwire, approach) run per installation over that
    installation's own trailing windows, against its own budget
    — ``budgets`` overrides by name, default
    DEFAULT_INSTALLATION_BUDGET (the design's starting default,
    so the house tenant's numbers are today's global numbers).
    Unattributed rows aggregate under HOUSE_INSTALLATION, named,
    never dropped. Pure: no I/O, no clock of its own."""
    budgets = budgets or {}
    groups = {}
    for r in records:
        if r.get("kind") == "call":
            groups.setdefault(installation_of(r), []).append(r)
    out = {}
    for name in sorted(set(groups) | set(budgets)):
        grecs = groups.get(name, [])
        budget = budgets.get(name, DEFAULT_INSTALLATION_BUDGET)
        calls = [r["at"] for r in grecs]
        last_10 = sum(1 for t in calls if now - 600 <= t <= now)
        last_60 = sum(1 for t in calls if now - 3600 <= t <= now)
        w = evaluate_tripwire(grecs, now, budget)
        a = evaluate_approach(grecs, now, budget)
        out[name] = {
            "hourly_budget": budget,
            "trailing_60": last_60, "trailing_10": last_10,
            "projected_hour": last_10 * 6,
            "headroom": budget - last_60,
            "tripwire": {"fire": bool(w),
                         "reasons": w["reasons"] if w else []},
            "approach": {"approach": bool(a),
                         "reasons": a["reasons"] if a else []}}
    return out


def read_scoped_pauses(root):
    """The scoped-pause record: <root>/scoped-pauses.json, a JSON
    list of entries {scope, target, paused, reason, set_by,
    set_at, release}. An absent file is an empty list. A present
    but unparseable file, or a top level that is not a list,
    returns None — the fail-closed sentinel: every scoped check
    reads standing, mirroring pause_state's malformed rule."""
    path = Path(root) / SCOPED_PAUSES_FILE
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def _scoped_entry_covers(entry, installation, tenant):
    """One scoped-pause entry against one call; returns a
    description of the cover, or None. Any-form semantics at
    every scope (the mesh store's pause rule, BUILD-1 SS8.10,
    applied per scope): an entry reads standing unless it
    positively parses as {"paused": false}. A malformed entry —
    not a record, an unknown scope, a targeted scope whose
    target is unreadable — reads standing AT ITS SCOPE; where
    the scope itself is unreadable, it reads standing, period."""
    if not isinstance(entry, dict):
        return "a malformed scoped-pause entry (fail closed)"
    if entry.get("paused") is False:
        return None
    scope = entry.get("scope")
    if scope == "global":
        return "global scope (scoped-pause record)"
    if scope in ("installation", "tenant"):
        target = entry.get("target")
        if not isinstance(target, str) or not target:
            return (f"{scope} scope (target unreadable; "
                    f"standing at its scope)")
        mine = installation if scope == "installation" else tenant
        if mine is not None and target == mine:
            return f"{scope} {target!r}"
        return None
    return "a scoped-pause entry of unknown scope (fail closed)"


def scoped_pause_cover(root, installation=None, tenant=None):
    """The scoped pause covering a call, or None. A pure
    conjunction with the global marker, and the M2 guard made
    code: this surface can only ADD refusal — no scoped record,
    of any form, clears the marker or another scope's pause; a
    tenant-scoped act can refuse its own scope's calls and no
    others. The call's installation defaults to the house
    pseudo-installation (an unattributed call IS a house call
    on the PAT route)."""
    entries = read_scoped_pauses(root)
    if entries is None:
        return "the scoped-pause record itself (malformed; fail closed)"
    inst = installation or HOUSE_INSTALLATION
    for entry in entries:
        hit = _scoped_entry_covers(entry, inst, tenant)
        if hit:
            return hit
    return None


def _write_scoped_pauses(root, entries):
    path = Path(root) / SCOPED_PAUSES_FILE
    tmp = path.with_name(
        f".scoped-pauses.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w") as f:
            f.write(json.dumps(entries, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return path


def _scoped_pause_rewrite(root, scope, target, entry):
    if scope not in PAUSE_SCOPES:
        raise ValueError(f"scope must be one of {PAUSE_SCOPES}")
    if scope != "global" and not (isinstance(target, str) and target):
        raise ValueError("a targeted scope needs a target name")
    entries = read_scoped_pauses(root)
    if entries is None:
        raise IntegrityError(
            "scoped-pause record malformed; refusing to rewrite "
            "it blind — repair it by hand first")
    entries = [e for e in entries
               if not (isinstance(e, dict) and e.get("scope") == scope
                       and e.get("target") == target)]
    entries.append(entry)
    _write_scoped_pauses(root, entries)
    return entries


def set_scoped_pause(root, scope, target=None, *, reason, set_by,
                     now=None):
    """Record a scoped pause: an operator or governor act. The
    global scope here is the scoped record's own row; the
    PAUSED.json marker remains the canonical global pause and is
    not touched by this surface."""
    now = time.time() if now is None else now
    return _scoped_pause_rewrite(root, scope, target, {
        "scope": scope, "target": target, "paused": True,
        "reason": reason, "set_by": set_by, "set_at": now,
        "release": None})


def lift_scoped_pause(root, scope, target=None, *, set_by, now=None):
    """Lifting is an explicit recorded act, never automatic: the
    entry is rewritten as positively {"paused": false} with the
    lifter named — the store pause's lift shape, per scope."""
    now = time.time() if now is None else now
    return _scoped_pause_rewrite(root, scope, target, {
        "scope": scope, "target": target, "paused": False,
        "reason": None, "set_by": set_by, "set_at": now,
        "release": "lifted"})



# -- observed quota windows (review bucket cure, 2026-12-14) ---------------
# The ledger records method on every http call and rate_limit when rate
# headers were present. Two accounting windows were observed behind the
# surrogate (not method-pure; credential identity not inspected), so an
# aggregate tripwire or a single /rate_limit sample can miss one window
# exhausting. Identical function text to the staged bucket_tracking.py.
# — Systems Ops desk · Harbor (Muse)

def _quota_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def evaluate_buckets(records, now, warn_remaining=750):
    """Current observed quota windows from ledger records; local only.

    Precondition: ``records`` must come from the broker's
    ``parse_ledger`` (strict, fail-closed; a parse error is named
    locally, never caught into "no warnings"). Malformed entries are
    still counted here, never trusted, never raise -- defence in
    depth, since parse_ledger does not range-check inner rate_limit
    values. The floor test is the MINIMUM remaining per current
    (resource, reset, limit) window; core warns <750, other resources
    <15% of their limit; unheadered http/legacy calls are counted.
    ``current``/``warnings`` are current windows only; ``expired``,
    ``malformed``, ``unheadered`` and ``unknown`` count ALL records
    supplied (ledger-lifetime on a full ledger, so reporters compare
    against their prior counts). Observed windows, not credentials. ``now`` / ``warn_remaining``
    are caller inputs and an invalid one raises ValueError rather
    than guessing a clock. Sane bounds (review recheck): limit <=
    1,000,000; at/reset within epoch 0..4,102,444,800 (2100-01-01Z)
    -- range-compared before arithmetic, so huge ints count
    malformed, never OverflowError.
    """
    max_epoch, max_limit = 4_102_444_800, 1_000_000
    if (not isinstance(now, (int, float)) or isinstance(now, bool)
            or not 0 < now <= max_epoch):
        raise ValueError(f"now is not a sane epoch: {now!r}")
    if (not isinstance(warn_remaining, (int, float))
            or isinstance(warn_remaining, bool)
            or not 0 < warn_remaining <= max_limit):
        raise ValueError(f"warn_remaining is not sane: {warn_remaining!r}")
    windows, malformed, unheadered, unknown = {}, 0, 0, 0
    for r in records:
        if not isinstance(r, dict) or "kind" not in r:
            malformed += 1
            continue
        if r["kind"] != "call":
            continue
        outcome = r.get("outcome", "legacy")   # absent = pre-cure legacy
        if outcome == "unknown":
            unknown += 1       # may have reached GitHub; no headers exist
            continue
        at, method = r.get("at"), r.get("method")
        if (outcome not in ("http", "legacy")
                or not isinstance(at, (int, float))
                or isinstance(at, bool) or not 0 <= at <= max_epoch
                or not isinstance(method, str) or not method):
            malformed += 1
            continue
        rl = r.get("rate_limit")
        if rl is None:
            unheadered += 1    # http/legacy call, no rate headers present
            continue
        if not isinstance(rl, dict) or "malformed" in rl:
            malformed += 1
            continue
        limit, remaining = rl.get("limit"), rl.get("remaining")
        reset, resource, used = rl.get("reset"), rl.get("resource"), rl.get("used")
        if (not _quota_int(limit) or not 0 < limit <= max_limit
                or not _quota_int(remaining) or not 0 <= remaining <= limit
                or not _quota_int(reset) or not 0 < reset <= max_epoch
                or not isinstance(resource, str) or not resource.strip()
                or ("used" in rl and (not _quota_int(used)
                                      or not 0 <= used <= limit))):
            malformed += 1
            continue
        key = (resource, reset, limit)
        w = windows.setdefault(key, {
            "resource": resource, "reset": reset, "limit": limit,
            "threshold": (warn_remaining if resource == "core"
                          else limit * 15 / 100),
            "methods": {}, "reads": 0, "writes": 0, "_samples": []})
        w["_samples"].append((at, remaining, used))
        w["methods"][method] = w["methods"].get(method, 0) + 1
        w["reads" if method.upper() in ("GET", "HEAD") else "writes"] += 1
    current, expired = [], 0
    for w in windows.values():
        samples = sorted(w.pop("_samples"), key=lambda s: (s[0], s[1]))
        w["samples"] = len(samples)
        w["min_remaining"] = min(s[1] for s in samples)
        w["remaining"] = w["min_remaining"]   # the warning value, always
        # Latest for naming only; a same-timestamp tie names the lowest.
        latest = max(samples, key=lambda s: (s[0], -s[1]))
        w["at"], w["latest_remaining"], w["used"] = latest
        anomalies = []
        floor, seen_at = None, {}
        for at, remaining, _ in samples:
            if at in seen_at and seen_at[at] != remaining:
                anomalies.append("same-timestamp samples disagree")
            seen_at.setdefault(at, remaining)
            if floor is not None and remaining > floor[1] and at > floor[0]:
                anomalies.append("remaining rose inside one reset window")
            if floor is None or remaining < floor[1]:
                floor = (at, remaining)
        if any(at > now for at, _, _ in samples):
            anomalies.append("future-dated sample")
        w["anomalies"] = sorted(set(anomalies))
        if w["reset"] > now:
            current.append(w)
        else:
            expired += 1
    current.sort(key=lambda w: (w["reset"], w["resource"], w["limit"]))
    warnings = [
        f"quota window {w['resource']} reset {w['reset']}: minimum "
        f"{w['min_remaining']}/{w['limit']} remaining (floor "
        f"{w['threshold']:g}, latest {w['latest_remaining']}, reads "
        f"{w['reads']}, writes {w['writes']}"
        + (f"; anomalies: {'; '.join(w['anomalies'])}" if w["anomalies"] else "")
        + ")"
        for w in current if w["min_remaining"] < w["threshold"]]
    return {"current": current, "expired": expired,
            "malformed": malformed, "unheadered": unheadered,
            "unknown": unknown,
            "anomalies": [f"{w['resource']} reset {w['reset']}: {a}"
                          for w in current for a in w["anomalies"]],
            "warnings": warnings, "warn": bool(warnings)}

def pause_state(marker=DEFAULT_PAUSE_MARKER):
    """None when unpaused; the marker record when paused. A malformed
    or unreadable marker is STILL a pause (fail closed) — presence is
    the signal, parsing only enriches the reason. Every house GitHub
    caller checks this before any call: a watch once went green at
    2026-12-13T21:29:03Z under a standing marker because neither
    the watch, its scheduler, nor a sibling caller ever looked."""
    marker = Path(marker)
    if not os.path.lexists(marker):
        return None   # broken symlink is present, hence paused
    try:
        data = json.loads(marker.read_text())
        return data if isinstance(data, dict) else {"malformed": True}
    except (OSError, ValueError):
        return {"malformed": True}


def pause_marker_fingerprint(marker=DEFAULT_PAUSE_MARKER):
    """The identity a scoped clearance binds to, or None.

    One read of the exact marker bytes: SHA-256 of those bytes plus
    the stated identity fields ``by`` / ``paused_at`` / ``status`` /
    ``reason`` (None when absent). Missing, unreadable, malformed,
    non-dict, or identity fields of unusable type all return None,
    so no clearance can bind to them (fail closed). Any byte change
    — a new valid 403 marker included — is a different pause and
    needs a new clearance (review cure 5 fault).
    """
    try:
        raw = Path(marker).read_bytes()
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    identity = {f: data.get(f)
                for f in ("by", "paused_at", "status", "reason")}
    paused_at = identity["paused_at"]
    if (any(v is not None and not isinstance(v, str)
            for v in (identity["by"], identity["reason"]))
            or not (identity["status"] is None or (
                isinstance(identity["status"], int)
                and not isinstance(identity["status"], bool)))
            or not (paused_at is None or isinstance(paused_at, str) or (
                isinstance(paused_at, (int, float))
                and not isinstance(paused_at, bool)
                and math.isfinite(paused_at)))):
        return None
    return {"sha256": hashlib.sha256(raw).hexdigest(), **identity}


def require_unpaused(marker=DEFAULT_PAUSE_MARKER):
    state = pause_state(marker)
    if state is not None:
        raise RateLimitStop(
            "pause marker standing"
            + (" (malformed, fail closed)" if state.get("malformed") else "")
            + "; no GitHub calls")
    return None


def github_leg_or_paused(fn, marker=DEFAULT_PAUSE_MARKER):
    """Watch-leg shape: paused legs stand down at WATCH labeled
    paused — never green, never a wire call. Returns
    ("paused", ("watch", [note])) or ("ran", fn())."""
    state = pause_state(marker)
    if state is not None:
        note = ("GitHub leg paused: pause marker standing"
                + (" (malformed, fail closed)" if state.get("malformed")
                   else f" ({state.get('reason', 'no reason recorded')})")
                + " — not read, not green")
        return "paused", ("watch", [note])
    return "ran", fn()


def liveness_or_paused(facts_fn, judge_fn, marker=DEFAULT_PAUSE_MARKER,
                       prior_verdict=None, run_stamp=None):
    """Liveness shape: pause obedience for the facts + judge legs.

    The scheduled liveness run of 2026-12-13T21:34:29-21:36:34Z
    apparently called GitHub (facts data-backup leg, then the judge
    contents-API leg) while PAUSED.json stood, because no layer
    looked. This guard looks twice, reusing ``pause_state``:

    - Marker present or malformed (fail closed) before the facts
      leg: NEITHER leg runs — zero GitHub transport calls, no judge
      fetch — and the result is an explicit ``paused/unchecked``
      state: ``checked``/``fresh``/``green`` all False,
      ``verdict`` None. A prior verdict is never carried into the
      result, so a stale green cannot be read as fresh; only
      ``stale_verdict_suppressed`` records that one existed.
    - Marker appearing between facts and judge: the judge leg never
      runs (no judge fetch), the facts are discarded rather than
      judged, and the same paused/unchecked state returns. The
      facts calls in that race happened while no marker stood;
      per-call obedience inside a leg is still the broker's
      ``require_unpaused`` (or a check before every non-adopted
      request) — this leg gate does not replace it.
    - A broker stop-dead inside a leg (marker landing mid-leg, or a
      403/429 writing one) returns the same paused/unchecked state,
      never a bare exception a caller might misread or a verdict.
    - No marker: ``judge_fn(facts_fn())`` runs and its verdict
      returns ``checked`` and ``fresh``. Only a checked/fresh
      result may ever display green, and only if the judge said so.

    Local non-GitHub legs a caller runs beside this can never
    upgrade a paused/unchecked result to green or fresh.
    """
    def paused(state, stage):
        malformed = bool(state.get("malformed"))
        reason = ("malformed pause marker (fail closed)" if malformed
                  else str(state.get("reason", "no reason recorded")))
        judge = ("judge leg stopped dead, no verdict"
                 if stage == "during-judge" else "no judge fetch")
        return {"status": "paused", "state": "paused/unchecked",
                "checked": False, "fresh": False, "green": False,
                "verdict": None, "judge_fetched": False,
                "malformed_marker": malformed, "reason": reason,
                "stage": stage, "run_stamp": run_stamp,
                "stale_verdict_suppressed": prior_verdict is not None,
                "note": (f"Liveness paused/unchecked: pause marker "
                         f"standing ({reason}) — verdict not read, "
                         f"not green, {judge}; any prior verdict "
                         "is stale and suppressed, never fresh")}

    def stopped(exc, stage):
        return paused(pause_state(marker) or {"reason": str(exc)}, stage)

    state = pause_state(marker)
    if state is not None:
        return paused(state, "before-facts")
    try:
        facts = facts_fn()
    except RateLimitStop as e:
        return stopped(e, "during-facts")
    state = pause_state(marker)   # a pause landing mid-run stops the judge
    if state is not None:
        return paused(state, "before-judge")
    try:
        verdict = judge_fn(facts)
    except RateLimitStop as e:
        return stopped(e, "during-judge")
    return {"status": "checked", "state": "checked", "checked": True,
            "fresh": True, "verdict": verdict,
            "judge_fetched": True, "run_stamp": run_stamp}


PR_PICKUP_CALLER = "pr-pickup-sweep"
_CLEARANCE_ACTIONS = ("read", "write", "merge", "status")
_CLEARANCE_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def _exact_json(value):
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_exact_json(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _exact_json(v)
                   for k, v in value.items())
    return False


def canonical_payload_sha256(payload):
    """SHA-256 of exact canonical JSON, or None for non-JSON payloads.

    Keys sort, separators and encoding are fixed, NaN/infinity and
    non-string object keys refuse rather than hash ambiguously.
    """
    if not _exact_json(payload):
        return None
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, UnicodeEncodeError):
        return None
    return hashlib.sha256(raw).hexdigest()


def _validated_clearance_scope(record, caller, run_id=None, now=None,
                               marker=None):
    """The exact scope of a scoped clearance record, or None.

    Strict and fail closed (review cure 2-4 and cure 5 faults): exactly
    kind ``scoped-github-clearance``, clearance_id, caller, one
    run_id, a finite ``expires_at`` still in the future at the
    injected ``now``, ``pause_marker`` equal to the fingerprint of
    the marker standing right now (exact bytes hash plus identity
    fields; missing/malformed/unreadable never matches), and a
    non-empty scope. Read/status operations are exact
    GET {action, method, path}. Write/merge operations additionally
    carry ``payload_sha256`` (canonical JSON, see above) and
    ``head_sha``: a 40-hex SHA where a head applies, else None;
    merges always carry one and are PUT only. No wildcards,
    duplicates, extra keys, or inference from approvals, elapsed
    time, a doctrine lift, or any other record.
    """
    now = time.time() if now is None else now
    fingerprint = (pause_marker_fingerprint(marker)
                   if marker is not None else None)
    if (fingerprint is None
            or not isinstance(record, dict)
            or set(record) != {"kind", "clearance_id", "caller",
                               "run_id", "expires_at", "pause_marker",
                               "scope"}
            or record.get("pause_marker") != fingerprint
            or record.get("kind") != "scoped-github-clearance"
            or record.get("caller") != caller
            or not isinstance(run_id, str) or not run_id.strip()
            or record.get("run_id") != run_id
            or not isinstance(record.get("clearance_id"), str)
            or not record["clearance_id"].strip()
            or isinstance(record.get("expires_at"), bool)
            or not isinstance(record.get("expires_at"), (int, float))
            or not math.isfinite(record["expires_at"])
            or isinstance(now, bool)
            or not isinstance(now, (int, float))
            or not math.isfinite(now)
            or now >= record["expires_at"]
            or not isinstance(record.get("scope"), list)
            or not record["scope"]):
        return None
    scope, seen = [], set()
    for op in record["scope"]:
        if not isinstance(op, dict):
            return None
        action = op.get("action")
        writes = action in ("write", "merge")
        if (set(op) != ({"action", "method", "path", "payload_sha256",
                         "head_sha"} if writes else
                        {"action", "method", "path"})
                or action not in _CLEARANCE_ACTIONS
                or op.get("method") not in _CLEARANCE_METHODS
                or not isinstance(op.get("path"), str)
                or not op["path"].startswith("/")
                or "*" in op["path"] or "://" in op["path"]
                or any(c.isspace() for c in op["path"])
                or (op["method"], op["path"]) in seen):
            return None
        if writes:
            if (op["method"] == "GET"
                    or (action == "merge" and op["method"] != "PUT")
                    or not isinstance(op["payload_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}",
                                        op["payload_sha256"])
                    or not (op["head_sha"] is None or (
                        isinstance(op["head_sha"], str)
                        and re.fullmatch(r"[0-9a-f]{40}", op["head_sha"])))
                    or (action == "merge" and op["head_sha"] is None)):
                return None
        elif op["method"] != "GET":
            return None
        seen.add((op["method"], op["path"]))
        scope.append(dict(op))
    return scope


def scoped_clearance_permits(record, method, path, payload=None,
                             main_explicit_go=False,
                             caller=PR_PICKUP_CALLER,
                             run_id=None, now=None, marker=None):
    """The named operation clearing this exact call, or None.

    All required: a valid unexpired record for this single run,
    bound to the pause marker standing right now (``marker`` is
    re-read on every check; no marker argument clears nothing),
    main's explicit go (boolean True, never a truthy string), exact
    method/path, no payload on reads, and for writes/merges the
    exact canonical payload hash plus, where a head applies,
    ``payload["sha"]`` equal to the bound head SHA. This check does
    not consume; the broker consumes atomically before the wire.
    """
    if main_explicit_go is not True:
        return None
    for op in _validated_clearance_scope(record, caller, run_id, now,
                                         marker=marker) or ():
        if op["method"] != method or op["path"] != path:
            continue
        if op["action"] in ("read", "status"):
            return op if payload is None else None
        if canonical_payload_sha256(payload) != op["payload_sha256"]:
            return None
        if op["head_sha"] is not None and not (
                isinstance(payload, dict)
                and payload.get("sha") == op["head_sha"]):
            return None
        return op
    return None


def _clearance_operation_id(record, op):
    return canonical_payload_sha256(
        {"clearance_id": record["clearance_id"],
         "run_id": record["run_id"],
         "pause_marker": record["pause_marker"], "operation": op})

def pr_pickup_or_paused(sweep_fn, marker=DEFAULT_PAUSE_MARKER,
                        clearance=None, main_explicit_go=False,
                        run_stamp=None, run_id=None, clock=time.time):
    """PR pickup sweep shape: pause obedience for reads AND merges.

    The sweep reportedly read/merged nine PRs on
    2026-12-13T21:45-21:51Z while PAUSED.json stood, before any
    doctrine lift, because no layer looked. This guard reuses
    ``pause_state``:

    - Marker present, no valid scoped clearance with main's
      explicit go: ``sweep_fn`` never runs — **zero GitHub reads,
      writes, merges, or status calls** — and the result is an
      explicit ``paused/unchecked`` state, queue untouched and
      unverified, ``clearance_inferred`` False. Approvals on the
      record, elapsed time, or a lift elsewhere clear nothing.
    - Marker malformed (fail closed): the same, and no clearance
      record overrides a malformed marker.
    - Marker present with a valid scoped clearance record AND
      main's explicit go (boolean True; currently HELD BY MAIN, so
      no go is supplied and the sweep stays paused): the sweep runs
      with ``context["broker_kwargs"]`` carrying the record, and
      the broker enforces it per call — only an exact named,
      payload/head-bound operation in this unexpired run reaches
      the wire, consumed one-use before transport and ledgered as
      scoped clearance; anything else stops dead pre-wire.
      A scoped result verifies only its named scope; the rest of
      the queue stays unverified.
    - A broker stop-dead during the sweep (marker landing mid-run,
      an unnamed call, or a 403/429) returns paused/unchecked with
      the queue unverified and ``queue_untouched`` None — partial
      work is possible and never claimed away.
    - No marker: the sweep runs normally, no clearance needed or
      applied. Per-call obedience inside the sweep is still the
      broker's pause check before every wire call; every GitHub
      leg goes through the broker with the context kwargs, no
      direct unguarded calls.
    """
    def paused(state, stage, applied=False):
        malformed = bool(state.get("malformed"))
        reason = ("malformed pause marker (fail closed)" if malformed
                  else str(state.get("reason", "no reason recorded")))
        before = stage == "before-sweep"
        queue = ("queue untouched and unverified" if before else
                 "queue unverified, partial work possible")
        calls = ("zero GitHub reads, writes, merges, or status calls"
                 if before else
                 "stopped dead, no further GitHub reads, writes, "
                 "merges, or status calls")
        return {"status": "paused", "state": "paused/unchecked",
                "checked": False, "fresh": False, "result": None,
                "queue_verified": False,
                "queue_untouched": True if before else None,
                "clearance_inferred": False,
                "clearance_applied": applied,
                "malformed_marker": malformed, "reason": reason,
                "stage": stage, "run_stamp": run_stamp,
                "note": (f"PR pickup paused/unchecked: pause marker "
                         f"standing ({reason}) — {calls}, {queue}, "
                         "no clearance inferred; a scoped clearance "
                         "record permits only its named scope and "
                         "only with main explicit go")}

    state = pause_state(marker)
    scope = None
    if state is not None:
        if not state.get("malformed") and main_explicit_go is True:
            scope = _validated_clearance_scope(
                clearance, PR_PICKUP_CALLER, run_id, clock(),
                marker=marker)
        if scope is None:
            return paused(state, "before-sweep")
    applied = scope is not None
    context = {
        "allowed_scope": scope,
        "broker_kwargs": {
            "scoped_clearance": clearance if applied else None,
            "main_explicit_go": True if applied else False,
            "clearance_caller": PR_PICKUP_CALLER,
            "clearance_run_id": run_id if applied else None}}
    try:
        result = sweep_fn(context)
    except RateLimitStop as e:
        return paused(pause_state(marker) or {"reason": str(e)},
                      "during-sweep", applied=applied)
    return {"status": "checked", "state": "checked", "checked": True,
            "fresh": True, "result": result,
            "clearance_inferred": False, "clearance_applied": applied,
            "allowed_scope": scope, "run_stamp": run_stamp}


_RATE_INT_HEADERS = {
    "x-ratelimit-limit": "limit",
    "x-ratelimit-remaining": "remaining",
    "x-ratelimit-used": "used",
    "x-ratelimit-reset": "reset",
}
_RATE_HEADERS = set(_RATE_INT_HEADERS) | {"retry-after",
                                           "x-ratelimit-resource"}


def capture_rate_limit_headers(headers, at):
    """Capture Retry-After / x-ratelimit-* headers, never raising.

    Header names match case-insensitively. Retry-After accepts both
    HTTP forms: non-negative delay-seconds and an HTTP-date with a
    timezone; both record ``retry_after`` (raw) and the absolute
    ``retry_not_before`` epoch (plus ``retry_after_seconds`` for the
    seconds form). Limit/remaining/used/reset record as ints when
    present, resource as its string. A present-but-unparseable,
    negative, or conflicting-duplicate header lands in ``malformed``
    and contributes no value — parsing can never lose the 403/429
    stop-dead, and clearance treats malformed timing as untrusted.
    Returns None only when no rate header was present at all.
    """
    if headers is None:
        return None
    if not isinstance(headers, dict):
        return {"malformed": ["headers"]}
    seen, malformed = {}, []
    for key, value in headers.items():
        name = str(key).strip().lower()
        if name not in _RATE_HEADERS:
            continue
        raw = "" if isinstance(value, bool) else str(value).strip()
        if name in seen and seen[name] != raw:
            if name not in malformed:
                malformed.append(name)
            seen.pop(name, None)
        elif name not in malformed:
            seen[name] = raw
    if not seen and not malformed:
        return None
    out = {}
    raw = seen.pop("retry-after", None)
    if raw is not None:
        try:
            if re.fullmatch(r"[0-9]+", raw):
                seconds = int(raw)
                out["retry_after_seconds"] = seconds
                out["retry_not_before"] = at + seconds
            else:
                when = email.utils.parsedate_to_datetime(raw)
                if when.tzinfo is None:
                    raise ValueError("HTTP-date without timezone")
                out["retry_not_before"] = when.timestamp()
            if not math.isfinite(out["retry_not_before"]):
                raise ValueError("Retry-After out of range")
            out["retry_after"] = raw
        except (ValueError, TypeError, OverflowError, OSError):
            out.pop("retry_after_seconds", None)
            out.pop("retry_not_before", None)
            malformed.append("retry-after")
    for name, field in _RATE_INT_HEADERS.items():
        raw = seen.pop(name, None)
        if raw is None:
            continue
        try:
            value = int(raw) if re.fullmatch(r"[0-9]+", raw) else None
            if value is None or not math.isfinite(value) or (
                    field == "reset" and value <= 0):
                raise ValueError(name)
            out[field] = value
        except (ValueError, OverflowError):
            malformed.append(name)
    resource = seen.pop("x-ratelimit-resource", None)
    if resource is not None:
        if resource and len(resource) <= 100 and resource.isprintable():
            out["resource"] = resource
        else:
            malformed.append("x-ratelimit-resource")
    if malformed:
        out["malformed"] = sorted(set(malformed))
    return out


def pause_clearance(marker=DEFAULT_PAUSE_MARKER, now=None):
    """Local, synthetic-safe clearance gate for a pause marker.

    Makes no call and never lifts anything: ``eligible`` means only
    that the recorded header time has elapsed, and the standing
    quota/reset machinery plus an explicit operator lift are
    still required. When Retry-After and/or x-ratelimit-reset were
    recorded, ``not_before`` is the LATER of them. A malformed
    marker, absent rate headers, malformed headers, or headers with
    no timing value are never header-eligible (fail closed) — that
    path is the standing machinery and explicit lift, not a probe.
    """
    now = time.time() if now is None else now
    state = pause_state(marker)
    if state is None:
        return {"paused": False, "eligible": True, "not_before": None,
                "status": None, "reasons": ["no pause marker"]}
    status = state.get("status")
    result = {"paused": True, "eligible": False, "not_before": None,
              "status": status if isinstance(status, int)
              and not isinstance(status, bool) else None, "reasons": []}
    if state.get("malformed"):
        result["reasons"] = ["malformed pause marker; fail closed"]
        return result
    rate = state.get("rate_limit")
    if not isinstance(rate, dict) or not rate:
        result["reasons"] = ["no recorded Retry-After/reset; standing "
                             "quota/reset machinery + explicit lift only"]
        return result
    if rate.get("malformed"):
        result["reasons"] = [f"malformed rate headers "
                             f"{rate['malformed']}; timing untrusted"]
        return result
    times = []
    for field in ("retry_not_before", "reset"):
        value = rate.get(field)
        if value is None:
            continue
        try:
            usable = (not isinstance(value, bool)
                      and isinstance(value, (int, float))
                      and math.isfinite(value))
        except OverflowError:
            usable = False
        if not usable:
            result["reasons"] = [f"recorded {field} unusable; fail closed"]
            return result
        times.append(value)
    if not times:
        result["reasons"] = ["rate headers carry no Retry-After/reset time"]
        return result
    result["not_before"] = max(times)
    result["eligible"] = now >= result["not_before"]
    result["reasons"] = [
        "recorded Retry-After/reset time elapsed; explicit lift still "
        "required" if result["eligible"] else
        f"recorded Retry-After/reset not_before {result['not_before']} "
        f"is after now {now}"]
    return result


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _normalize_headers(headers):
    if not headers:
        return {}
    try:
        return {str(k): str(v) for k, v in headers.items()}
    except (AttributeError, TypeError):
        return {}


def _normalize_body(raw):
    if raw is None or raw == b"":
        return None
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode(errors="replace")
    else:
        text = str(raw)
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        # Deep JSON is text, never an escape from the triple: a
        # definitely-sent 403 must still reach marker+ledger, and
        # the >=400 projection drops the text named.
        return text


def urlopen_transport(make_request, opener=urllib.request.urlopen,
                      timeout=120):
    """Adapt urllib to the broker transport triple.

    ``make_request(method, path, payload, headers)`` returns the
    prepared request (existing surrogate auth at swap time; it must
    include ``headers``). urllib raises HTTPError for 304 and every
    4xx/5xx instead of returning them; both shapes normalize to
    ``(status, headers_dict, body)`` so stop-dead and ETag handling
    in the broker actually run on the live seam. Non-HTTP errors
    (URLError, timeouts) still propagate: they are not statuses.
    """
    def transport(method, path, payload, headers):
        req = make_request(method, path, payload, headers)
        try:
            with opener(req, timeout=timeout) as r:
                status = getattr(r, "status", None) or r.getcode()
                raw = b"" if status == 204 else r.read()
                return status, _normalize_headers(getattr(r, "headers", {})), \
                    _normalize_body(raw)
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            except Exception:
                raw = b""
            return e.code, _normalize_headers(e.headers), \
                _normalize_body(raw)
    return transport


class Broker:
    def __init__(self, transport, root, pause_marker,
                 min_interval=0.35, hourly_budget=3000,
                 reserves=None, clock=time.time, sleep=time.sleep,
                 failure_recorder=None, installation_budgets=None):
        self.transport = transport
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        self.pause_marker = Path(pause_marker)
        self.min_interval = min_interval      # serialized, throttled
        self.hourly_budget = hourly_budget    # local, below core 5000
        # Calls that must remain for higher priorities:
        self.reserves = reserves or {"merge": 0, "ci": 200, "watcher": 800}
        # M2: per-installation budget overrides by installation
        # name; an unlisted installation rides
        # DEFAULT_INSTALLATION_BUDGET. The house pseudo-installation
        # is governed by the global budget above unless an operator
        # explicitly overrides it here (see call()).
        self.installation_budgets = dict(installation_budgets or {})
        self.clock, self.sleep = clock, sleep
        self._lock = threading.RLock()        # threads in this process
        self._depth = 0                       # reentrant door depth
        self._lock_fd = None                  # flock fd while held
        self._last = 0.0
        self.ledger_path = self.root / "call-ledger.jsonl"
        self.etag_path = self.root / "etags.json"
        self.lock_path = self.root / "broker.lock"
        self.budget_state_path = self.root / "budget-state.json"
        self.approach_alert_path = self.root / "tripwire-approach.json"
        self.proof_session_path = self.root / "proof-session.json"
        # Optional repeat-failure recording site (wiring section 3):
        # callable(failure_class, detail, at=, event_id=), e.g.
        # RepeatFailure(canonical_repair_root).record. Injected, not
        # imported: repeat_failure imports this module, and a default
        # live root would let synthetic tests write real repair state.
        # Adopters MUST pass it (holoci does); None records nothing.
        self.failure_recorder = failure_recorder

    # -- interprocess door -------------------------------------------------
    @contextlib.contextmanager
    def door(self):
        """One request at a time across threads AND processes.

        Reentrant for the holding thread (blob cache holds the door
        across its broker call). flock is released by the kernel if a
        holder dies, so a crashed desk cannot wedge the house.
        """
        with self._lock:
            if self._depth == 0:
                self._lock_fd = os.open(self.lock_path,
                                        os.O_CREAT | os.O_RDWR, 0o644)
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                    os.close(self._lock_fd)
                    self._lock_fd = None

    # -- ledger / budget / etags (call only under the door) ----------------
    def _ledger(self, rec):
        prefix = ""
        if self.ledger_path.exists() and self.ledger_path.stat().st_size:
            with self.ledger_path.open("rb") as f:
                f.seek(-1, 2)
                prefix = "" if f.read() == b"\n" else "\n"
        with self.ledger_path.open("a") as f:
            f.write(prefix + json.dumps(rec, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _records(self):
        if not self.ledger_path.exists():
            return []
        return parse_ledger(self.ledger_path.read_text())  # fail closed

    def _write_pause_marker(self, marker, preserve_existing=False):
        """Best-effort marker write; return the OSError, if any.

        ``preserve_existing`` keeps a marker that already stands
        (notably the exact marker a scoped clearance bound to): the
        house is paused either way, and overwriting it would only
        destroy identity. A full disk or unwritable path can defeat
        the write itself — that residual is returned, never hidden.
        """
        if preserve_existing and os.path.lexists(self.pause_marker):
            return None
        try:
            self.pause_marker.write_text(json.dumps(marker))
        except OSError as e:
            return e
        return None

    def _tripwire(self, records):
        """Wired into every call: alert file + ledger on fire (deduped
        per minute), watcher priority refused while firing. CI/merge
        stay budget+throttle governed — the tripwire warns before the
        limit, the budget is the hard local ceiling."""
        w = evaluate_tripwire(records, self.clock(), self.hourly_budget)
        if not w:
            return None
        alert = self.root / "tripwire-alert.json"
        prior = {}
        if alert.exists():
            try:
                prior = json.loads(alert.read_text())
            except ValueError:
                prior = {}
        if self.clock() - prior.get("at", 0) >= 60:
            rec = {"kind": "tripwire", "at": self.clock(), **w}
            # Gen 2: the alert names the hour's composition, not
            # only its counts (PEEL absence #6). The verdict fields
            # are the evaluator's, unchanged.
            rec.update(_window_composition(records, self.clock()))
            alert.write_text(json.dumps(rec, sort_keys=True))
            self._ledger(rec)
        return w

    def _budget_state(self, records):
        """Gen 2 evaluation point, beside _tripwire and pre-call
        like _quota_windows: the approach leg and the readable
        budget state, from the same pre-call records under the
        same flock, with zero added GitHub calls. On approach:
        tripwire-approach.json + a kind "approach" ledger record,
        deduped to one write per >=60s like the fire alert — and
        NOTHING is refused: the approach leg warns every priority,
        and an approach is not a repeat-failure failure. On every
        evaluation: budget-state.json is (re)written. Failure
        behaviour follows _quota_windows exactly: an evaluation or
        state-write failure raises IntegrityError BEFORE transport
        (zero wire) — the house does not spend quota its budget
        tracking cannot record. Returns the approach verdict."""
        now = self.clock()
        try:
            a = evaluate_approach(records, now, self.hourly_budget)
            state = budget_state(records, now, self.hourly_budget,
                                 self.reserves)
            if a:
                prior = {}
                if self.approach_alert_path.exists():
                    try:
                        prior = json.loads(
                            self.approach_alert_path.read_text())
                    except ValueError:
                        prior = {}
                if now - prior.get("at", 0) >= 60:
                    rec = {"kind": "approach", "at": now, **a}
                    self.approach_alert_path.write_text(
                        json.dumps(rec, sort_keys=True))
                    self._ledger(rec)
            write_budget_state(self.root, state)
        except IntegrityError:
            raise
        except Exception as e:
            raise IntegrityError(
                f"budget state could not be written "
                f"({type(e).__name__}: {e}); no GitHub call") from e
        return a

    def _quota_windows(self, records):
        """Evaluate observed quota windows on every call that reaches
        the tripwire, under the same flock, from the PRE-CALL
        parse_ledger records -- so hourly windows are seen at call
        cadence, not only by the ~6h quota-watch cron, with zero added
        GitHub calls. Deliberately pre-call, not post-ledger: nothing
        here sits between a wire call's ledger row and its 403/429
        pause marker, failure recording, or return, so those paths are
        byte-unchanged. Cost, named: the call that follows is not in
        this state; its headers are seen by the next call or by the
        cron (which samples /rate_limit first, then re-reads the
        ledger). A call refused earlier (pause standing, malformed
        ledger, consumed clearance) writes no state, exactly as it
        reaches no tripwire. Failure behaviour: any evaluation or
        state-write failure raises IntegrityError BEFORE transport
        (zero wire) -- the house does not spend quota its window
        tracking cannot record, and never reports a silent clean
        state. State (windows + warnings/alert) is one atomic
        tmp+fsync+replace file; no ledger row is added."""
        now = self.clock()
        path = self.root / "quota-windows.json"
        tmp = None
        try:
            state = {"kind": "quota-windows", "evaluated_at": now,
                     "basis": "pre-call parse_ledger records under the "
                              "broker flock; the following call is seen "
                              "by the next call or the quota-watch cron; "
                              "observed windows, not credentials",
                     **evaluate_buckets(records, now)}
            tmp = path.with_name(
                f".quota-windows.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            with tmp.open("w") as f:
                f.write(json.dumps(state, sort_keys=True))
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
        except Exception as e:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise IntegrityError(
                f"quota window state could not be written "
                f"({type(e).__name__}: {e}); no GitHub call") from e
        return state

    def calls_last_hour(self):
        cutoff = self.clock() - 3600
        return sum(1 for r in self._records()
                   if r.get("kind") == "call" and r.get("at", 0) >= cutoff)

    def _etags(self):
        if not self.etag_path.exists():
            return {}
        try:
            data = json.loads(self.etag_path.read_text())
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save_etags(self, etags):
        tmp = self.etag_path.with_name(
            f".etags.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(etags, sort_keys=True))
        tmp.replace(self.etag_path)

    # -- proof session: cap prevention, not accounting -------------------
    # One armed session per broker root (proof-session.json), checked
    # and RESERVED under the same interprocess flock as every call,
    # after pause/clearance/budget/throttle rechecks and BEFORE
    # scoped-clearance consumption or transport. The reservation is
    # the count: HTTP (304 included), unknown outcome, a wire call
    # whose ledger row fails, a request-factory refusal after
    # reservation, and raw-transport/BaseException seams all keep
    # their slot, so no no-row seam can mint a 21st call. Cache hits
    # never reach call() and take no slot. With no session file the
    # gate is one lexists check and behavior is unchanged.
    #
    # Bound, plainly: this prevents calls through THIS broker code
    # sharing THIS root. Hard-gated unledgered routes, inline/direct
    # transport, other roots, old broker code already loaded, and
    # service routes are not covered. A foreign broker caller whose
    # call is outside the proof shape is refused zero-wire; a
    # same-shape foreign call is indistinguishable from the proof's
    # own (the broker has no caller identity), takes a reservation
    # visible in the audit (pid/at/method/path), and the cap still
    # holds the total.

    @staticmethod
    def _validated_proof_session(s):
        def bad(why):
            raise ProofSessionRefused(
                f"proof session malformed ({why}); fail closed, "
                "no GitHub call")
        def num(v):
            return (isinstance(v, (int, float))
                    and not isinstance(v, bool) and math.isfinite(v))
        def count(v, hi=None):
            return (isinstance(v, int) and not isinstance(v, bool)
                    and v >= 0 and (hi is None or v <= hi))
        if not isinstance(s, dict) or set(s) != {
                "kind", "version", "run_id", "slug", "sha", "cap",
                "armed_at", "expires_at", "baseline", "reservations"}:
            bad("fields")
        if (s["kind"] != "broker-proof-session" or s["version"] != 1
                or not isinstance(s["run_id"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", s["run_id"])
                or not isinstance(s["slug"], str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",
                                    s["slug"])
                or any(p in (".", "..") for p in s["slug"].split("/"))
                or not isinstance(s["sha"], str)
                or not re.fullmatch(r"[0-9a-f]{40}", s["sha"])
                or not count(s["cap"], 20) or s["cap"] < 1
                or not num(s["armed_at"]) or not num(s["expires_at"])
                or not 0 < s["expires_at"] - s["armed_at"] <= 12 * 3600):
            bad("identity/cap/timing")
        b = s["baseline"]
        if (not isinstance(b, dict)
                or set(b) != {"ledger_offset", "ledger_sha256",
                              "record_count"}
                or not count(b["ledger_offset"])
                or not count(b["record_count"])
                or not isinstance(b["ledger_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", b["ledger_sha256"])):
            bad("baseline")
        if (not isinstance(s["reservations"], list)
                or len(s["reservations"]) > s["cap"]):
            bad("reservations")
        for i, r in enumerate(s["reservations"], 1):
            if (not isinstance(r, dict)
                    or set(r) != {"n", "at", "method", "path", "pid"}
                    or r["n"] != i or not num(r["at"])
                    or not isinstance(r["method"], str) or not r["method"]
                    or not isinstance(r["path"], str) or not r["path"]
                    or not count(r["pid"]) or r["pid"] < 1):
                bad(f"reservation {i}")
        return s

    def _read_proof_session(self):
        if not os.path.lexists(self.proof_session_path):
            return None   # no session: existing behavior, exactly
        try:
            data = json.loads(self.proof_session_path.read_text())
        except (OSError, ValueError) as e:
            raise ProofSessionRefused(
                f"proof session unreadable/malformed ({e}); fail "
                "closed, no GitHub call")
        return self._validated_proof_session(data)

    def _write_proof_session(self, s):
        tmp = self.root / (f".proof-session.{os.getpid()}."
                           f"{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w") as f:
                f.write(json.dumps(s, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self.proof_session_path)
        finally:
            tmp.unlink(missing_ok=True)

    def arm_proof_session(self, run_id, slug, sha, cap=20,
                          ttl_seconds=6 * 3600):
        """Arm before the first proof call; capture the ledger baseline.

        Baseline = exact ledger byte offset + SHA-256 of that prefix
        + record count, under the door, so pre-existing rows never
        count and a truncated/rewritten ledger fails closed later.
        A malformed existing ledger or an already-present session
        file (valid or not) refuses; disarm is the explicit way out.
        Arming makes no GitHub call and needs no pause state: the
        scoped /rate_limit leg runs under the standing marker."""
        with self.door():
            if os.path.lexists(self.proof_session_path):
                raise ProofSessionRefused(
                    "proof session already present; disarm it "
                    "explicitly before arming another")
            if (not isinstance(ttl_seconds, (int, float))
                    or isinstance(ttl_seconds, bool)
                    or not math.isfinite(ttl_seconds)
                    or not 0 < ttl_seconds <= 12 * 3600):
                raise ProofSessionRefused("proof session ttl unusable")
            raw = (self.ledger_path.read_bytes()
                   if self.ledger_path.exists() else b"")
            records = parse_ledger(raw.decode())  # malformed: no arm
            now = self.clock()
            s = self._validated_proof_session({
                "kind": "broker-proof-session", "version": 1,
                "run_id": run_id, "slug": slug, "sha": sha, "cap": cap,
                "armed_at": now, "expires_at": now + ttl_seconds,
                "baseline": {
                    "ledger_offset": len(raw),
                    "ledger_sha256": hashlib.sha256(raw).hexdigest(),
                    "record_count": len(records)},
                "reservations": []})
            self._write_proof_session(s)
            return dict(s)

    @staticmethod
    def _proof_leg(s, method, path):
        """(leg, ceiling) for the proof's exact wire shape, or None.

        Derived from slug+sha only: scoped /rate_limit once, main
        ref twice (exact-main assertion + registry), the exact-SHA
        recursive tree twice (checkout + registry; a moved main's
        tree is outside), SHA-keyed blobs (total cap only), exactly
        one HoloCI status POST, one combined-status read. Nothing
        else, and no leg past its ceiling, wires while armed."""
        slug, sha = s["slug"], s["sha"]
        legs = {
            ("GET", "/rate_limit"): ("rate_limit", 1),
            ("GET", f"/repos/{slug}/git/ref/heads/main"): ("main_ref", 2),
            ("GET", f"/repos/{slug}/git/trees/{sha}?recursive=1"):
                ("tree", 2),
            ("POST", f"/repos/{slug}/statuses/{sha}"): ("status_post", 1),
            ("GET", f"/repos/{slug}/commits/{sha}/status"):
                ("combined_status", 1)}
        if (method, path) in legs:
            return legs[(method, path)]
        if method == "GET" and re.fullmatch(
                rf"/repos/{re.escape(slug)}/git/blobs/[0-9a-f]{{40}}", path):
            return "blob", None
        return None

    def _proof_ledger_rows(self, s):
        b = s["baseline"]
        try:
            raw = (self.ledger_path.read_bytes()
                   if self.ledger_path.exists() else b"")
        except OSError as e:
            raise ProofSessionRefused(
                f"proof ledger unreadable ({e}); fail closed")
        if (len(raw) < b["ledger_offset"]
                or hashlib.sha256(raw[:b["ledger_offset"]]).hexdigest()
                != b["ledger_sha256"]):
            raise ProofSessionRefused(
                "ledger baseline prefix changed/truncated since arm; "
                "fail closed, no GitHub call")
        try:
            return parse_ledger(raw[b["ledger_offset"]:].decode())
        except (IntegrityError, UnicodeDecodeError) as e:
            raise ProofSessionRefused(
                f"ledger rows since baseline malformed ({e}); "
                "fail closed, no GitHub call")

    @staticmethod
    def _proof_row_counts(rows):
        """Wire rows since baseline: every kind-call row (http incl.
        304, unknown, legacy) plus scoped-clearance consumption rows
        with no matching call row (consumed-without-row seams).
        Tripwire/refused-budget/checkout/cache-corruption and other
        non-call rows are not wire and never count."""
        calls = [r for r in rows if r.get("kind") == "call"]
        call_ids = [(r.get("scoped_clearance") or {}).get("operation_id")
                    for r in calls
                    if isinstance(r.get("scoped_clearance"), dict)]
        unmatched = 0
        for r in rows:
            if r.get("kind") != "scoped-clearance-consumed":
                continue
            if r.get("operation_id") in call_ids:
                call_ids.remove(r.get("operation_id"))
            else:
                unmatched += 1
        return len(calls), unmatched

    def _proof_audit(self, s):
        rows = self._proof_ledger_rows(s)
        calls, unmatched = self._proof_row_counts(rows)
        kinds = {}
        for r in rows:
            kinds[r.get("kind")] = kinds.get(r.get("kind"), 0) + 1
        return {"run_id": s["run_id"], "cap": s["cap"],
                "reservations": list(s["reservations"]),
                "reserved": len(s["reservations"]),
                "ledger_calls": calls,
                "unmatched_consumptions": unmatched,
                "row_kinds": kinds, "ledger_rows": rows,
                "baseline": dict(s["baseline"]),
                "armed_at": s["armed_at"], "expires_at": s["expires_at"]}

    def proof_session_audit(self):
        """Local audit under the door, or None with no session."""
        with self.door():
            s = self._read_proof_session()
            return None if s is None else self._proof_audit(s)

    def disarm_proof_session(self, run_id):
        """Explicit disarm: archive, never delete, return the audit.

        Only the armed run_id disarms. A ledger the audit cannot
        account for is reported in ``audit_error``, not hidden, and
        still disarms — recovery is an explicit executor act, and a
        wedged house helps no one. A malformed session file refuses
        here too; its rollback is a named manual archive of the
        file by the executor, in the report, never automatic."""
        with self.door():
            s = self._read_proof_session()
            if s is None:
                raise ProofSessionRefused("no proof session to disarm")
            if s["run_id"] != run_id:
                raise ProofSessionRefused(
                    f"armed proof run is {s['run_id']!r}, not {run_id!r}")
            try:
                audit = self._proof_audit(s)
            except ProofSessionRefused as e:
                audit = {"run_id": run_id, "cap": s["cap"],
                         "reservations": list(s["reservations"]),
                         "reserved": len(s["reservations"]),
                         "audit_error": str(e)}
            archive = self.root / f"proof-session.{run_id}.disarmed.json"
            if archive.exists():
                archive = self.root / (
                    f"proof-session.{run_id}.disarmed."
                    f"{uuid.uuid4().hex[:8]}.json")
            self.proof_session_path.replace(archive)
            return {**audit, "archive": str(archive)}

    def _proof_session_gate(self, method, path):
        """Refuse or reserve, under the call's door, before transport.

        Expired is fail closed, never auto-disarm: an overrunning
        proof stops and reports instead of wiring uncapped."""
        s = self._read_proof_session()
        if s is None:
            return
        now = self.clock()
        if (not isinstance(now, (int, float))
                or isinstance(now, bool) or not math.isfinite(now)
                or now >= s["expires_at"]):
            raise ProofSessionRefused(
                f"proof session {s['run_id']} expired/unusable clock; "
                "fail closed, no GitHub call, explicit disarm required")
        leg = self._proof_leg(s, method, path)
        if leg is None:
            raise ProofSessionRefused(
                f"{method} {path} is outside armed proof session "
                f"{s['run_id']} shape; refused before transport, "
                "zero wire")
        name, ceiling = leg
        if ceiling is not None and sum(
                1 for r in s["reservations"]
                if (self._proof_leg(s, r["method"], r["path"])
                    or (None,))[0] == name) >= ceiling:
            raise ProofSessionRefused(
                f"proof leg {name} ceiling {ceiling} reached; "
                f"{method} {path} refused before transport, zero wire")
        calls, unmatched = self._proof_row_counts(
            self._proof_ledger_rows(s))
        if calls + unmatched > len(s["reservations"]):
            raise ProofSessionRefused(
                f"ledger shows {calls} calls + {unmatched} unmatched "
                f"consumptions since baseline but only "
                f"{len(s['reservations'])} reservations; an unreserved "
                "broker call wired, fail closed, no GitHub call")
        if len(s["reservations"]) >= s["cap"]:
            raise ProofSessionRefused(
                f"proof session {s['run_id']} cap {s['cap']} reached; "
                f"{method} {path} refused before transport, zero wire")
        s["reservations"].append({
            "n": len(s["reservations"]) + 1, "at": now,
            "method": method, "path": path, "pid": os.getpid()})
        try:
            self._write_proof_session(s)
        except OSError as e:
            raise ProofSessionRefused(
                f"proof reservation could not be written ({e}); "
                "fail closed, no GitHub call")

    # -- the one door ----------------------------------------------------
    def call(self, method, path, payload=None, priority="ci",
             conditional=False, scoped_clearance=None,
             main_explicit_go=False, clearance_caller=PR_PICKUP_CALLER,
             clearance_run_id=None, caller=None,
             installation=None, tenant=None):
        if priority not in PRIORITIES:
            raise BudgetRefused(f"unknown priority {priority!r}")
        # Gen 2 attribution: the free-form house name the caller
        # volunteers (the guard has accepted one all along and
        # discarded it). Recorded on the call row when supplied;
        # None omits the field — presence marks an identified
        # caller. Evidence, not authentication: pid still rides
        # every row as the forensic cross-check.
        if caller is not None and (not isinstance(caller, str)
                                   or not caller):
            raise ValueError("caller must be a non-empty string "
                             "or None")
        # M2 attribution, same shape as caller: the installation
        # (and its tenant) this call spends for. None omits the
        # fields — the row is then the house pseudo-installation's
        # by accounting (installation_of), never by a written
        # default.
        for _name, _val in (("installation", installation),
                            ("tenant", tenant)):
            if _val is not None and (not isinstance(_val, str)
                                     or not _val):
                raise ValueError(f"{_name} must be a non-empty "
                                 "string or None")
        with self.door():
            # Pause first, before the wire. The one exception is an
            # exact payload/head-bound operation named by a valid,
            # unexpired scoped clearance for this run WITH main's
            # explicit go; a malformed marker is never clearable,
            # and anything unnamed stops dead here.
            state = pause_state(self.pause_marker)
            clearance_op = None
            if state is not None:
                if not state.get("malformed"):
                    clearance_op = scoped_clearance_permits(
                        scoped_clearance, method, path, payload,
                        main_explicit_go=main_explicit_go,
                        caller=clearance_caller,
                        run_id=clearance_run_id, now=self.clock(),
                        marker=self.pause_marker)
                if clearance_op is None:
                    # The marker stood at entry; even if it vanished in
                    # a race since, this call was never cleared.
                    raise PauseRefused(
                        "pause marker standing"
                        + (" (malformed, fail closed)"
                           if state.get("malformed") else "")
                        + "; no GitHub calls")
            # M2 scoped pauses, at entry: a pure conjunction with
            # the marker check above — a scoped pause covering this
            # call's tenant/installation refuses it whatever the
            # marker says, and no scoped record can excuse the
            # marker (a clearance excuses only the marker it bound
            # to, never a scoped pause). Zero wire either way.
            covered = scoped_pause_cover(self.root,
                                         installation=installation,
                                         tenant=tenant)
            if covered is not None:
                raise PauseRefused(
                    f"scoped pause standing ({covered}); "
                    "no GitHub calls")
            records = self._records()   # malformed ledger: no call
            operation_id = (_clearance_operation_id(scoped_clearance,
                                                    clearance_op)
                            if clearance_op is not None else None)
            if operation_id is not None and any(
                    r.get("kind") == "scoped-clearance-consumed"
                    and r.get("operation_id") == operation_id
                    for r in records):
                raise RateLimitStop(
                    "scoped clearance operation already consumed; "
                    "one-use, no GitHub call")
            w = self._tripwire(records)
            self._budget_state(records)   # gen 2: approach + state
            self._quota_windows(records)   # beside the tripwire, pre-call
            if w and priority == "watcher":
                # Gen 2: the refusal itself is ledgered (PEEL
                # absence #5 — a budget refusal always left a row;
                # a tripwire refusal left none, so refusals were
                # invisible in the ledger the tripwire reads).
                refusal = {"kind": "refused-tripwire",
                           "at": self.clock(), "method": method,
                           "path": path, "priority": priority,
                           "reasons": w["reasons"]}
                if caller is not None:
                    refusal["caller"] = caller
                if installation is not None:
                    refusal["installation"] = installation
                if tenant is not None:
                    refusal["tenant"] = tenant
                self._ledger(refusal)
                raise TripwireRefused(
                    f"tripwire firing ({'; '.join(w['reasons'])}); "
                    "watcher calls stopped, alert written")
            cutoff = self.clock() - 3600
            used = sum(1 for r in records if r.get("kind") == "call"
                       and r.get("at", 0) >= cutoff)
            if used + self.reserves[priority] >= self.hourly_budget:
                self._ledger({"kind": "refused-budget", "at": self.clock(),
                              "path": path, "priority": priority,
                              "used": used})
                raise BudgetRefused(
                    f"{priority} refused: {used} used, reserve "
                    f"{self.reserves[priority]}, budget {self.hourly_budget}")
            # M2 per-installation budget: the same trailing-hour
            # shape, counted over this call's installation only,
            # against its own budget. It binds a non-house
            # installation, or the house pseudo-installation when
            # an operator explicitly overrode its budget at
            # construction; otherwise the global check above IS
            # the house installation's check, with identical
            # numbers — day-one behaviour is the standing
            # behaviour by construction, not by approximation.
            inst = installation or HOUSE_INSTALLATION
            if inst != HOUSE_INSTALLATION or \
                    inst in self.installation_budgets:
                budget_inst = self.installation_budgets.get(
                    inst, DEFAULT_INSTALLATION_BUDGET)
                used_inst = sum(
                    1 for r in records if r.get("kind") == "call"
                    and r.get("at", 0) >= cutoff
                    and installation_of(r) == inst)
                if used_inst + self.reserves[priority] >= budget_inst:
                    self._ledger({
                        "kind": "refused-budget", "at": self.clock(),
                        "path": path, "priority": priority,
                        "used": used_inst, "installation": inst})
                    raise BudgetRefused(
                        f"{priority} refused for installation "
                        f"{inst!r}: {used_inst} used, reserve "
                        f"{self.reserves[priority]}, budget "
                        f"{budget_inst}")
            etags = self._etags() if conditional and method == "GET" else {}
            headers = {}
            if path in etags:
                headers["If-None-Match"] = etags[path][0]
            # Throttle against the last call by ANY process, not just
            # this one: the ledger under the flock is the shared clock.
            last = max([self._last] + [r.get("at", 0) for r in records
                                       if r.get("kind") == "call"])
            wait = last + self.min_interval - self.clock()
            if wait > 0:
                self.sleep(wait)
            if clearance_op is not None:
                # Expiry AND the marker fingerprint are rechecked at
                # the wire under the door, not merely at entry: a
                # changed valid, malformed, missing/removed, or
                # unreadable marker refuses here, zero wire, and does
                # NOT consume the operation — a new pause needs a new
                # clearance (review cure 5 fault). Then consume under the
                # interprocess door and fsync the ledger BEFORE
                # transport: concurrent/replayed calls see it, and
                # 403, errors, or unknown outcomes are never reusable.
                if scoped_clearance_permits(
                        scoped_clearance, method, path, payload,
                        main_explicit_go=main_explicit_go,
                        caller=clearance_caller,
                        run_id=clearance_run_id, now=self.clock(),
                        marker=self.pause_marker) != clearance_op:
                    raise RateLimitStop(
                        "scoped clearance expired, or the pause marker "
                        "changed/vanished at the wire; no GitHub call, "
                        "operation not consumed")
                # M2: a scoped pause landing during processing
                # stops even a clearance call — the clearance
                # excuses only the marker it bound to.
                covered = scoped_pause_cover(
                    self.root, installation=installation, tenant=tenant)
                if covered is not None:
                    raise PauseRefused(
                        f"scoped pause standing at the wire "
                        f"({covered}); no GitHub call, operation "
                        "not consumed")
                # Proof cap before consumption: a cap/shape refusal
                # neither wires nor consumes the one-use operation.
                self._proof_session_gate(method, path)
                self._ledger({
                    "kind": "scoped-clearance-consumed",
                    "at": self.clock(), "operation_id": operation_id,
                    "clearance_id": scoped_clearance["clearance_id"],
                    "run_id": clearance_run_id,
                    "caller": clearance_caller,
                    "action": clearance_op["action"],
                    "method": method, "path": path,
                    "payload_sha256": clearance_op.get("payload_sha256"),
                    "head_sha": clearance_op.get("head_sha"),
                    "pause_marker_sha256":
                        scoped_clearance["pause_marker"]["sha256"],
                    "pid": os.getpid()})
            else:
                # Broker-level wire recheck for EVERY non-clearance
                # call (review adoption fault 1): HoloCI's transport has
                # no recheck of its own, so a marker landing during
                # ledger/budget processing or throttle — valid,
                # malformed, unreadable, broken symlink — must stop
                # here, zero transport, not rely on the caller. A
                # clearance supplied while no marker stood is not
                # applied late to a marker it never bound to.
                wire_state = pause_state(self.pause_marker)
                if wire_state is not None:
                    raise PauseRefused(
                        "pause marker standing at the wire"
                        + (" (malformed, fail closed)"
                           if wire_state.get("malformed") else "")
                        + "; no GitHub calls")
                covered = scoped_pause_cover(
                    self.root, installation=installation, tenant=tenant)
                if covered is not None:
                    raise PauseRefused(
                        f"scoped pause standing at the wire "
                        f"({covered}); no GitHub calls")
                self._proof_session_gate(method, path)
            clearance_rec = None
            if clearance_op is not None:
                clearance_rec = {
                    "clearance_id": scoped_clearance["clearance_id"],
                    "caller": clearance_caller,
                    "run_id": clearance_run_id,
                    "operation_id": operation_id,
                    "action": clearance_op["action"],
                    "payload_sha256": clearance_op.get("payload_sha256"),
                    "head_sha": clearance_op.get("head_sha"),
                    "pause_marker_sha256":
                        scoped_clearance["pause_marker"]["sha256"]}
            try:
                status, rheaders, body = self.transport(
                    method, path, payload, headers)
            except urllib.error.HTTPError:
                # An HTTP status, never unknown: live adapters
                # (urlopen_transport, gh_call) normalize it to the
                # triple so 403/429 stop-dead runs; a raw transport
                # breaking the triple contract propagates unmasked
                # rather than being miscounted as unknown.
                raise
            except (OSError, http.client.HTTPException) as e:
                # Unknown outcome (review adoption fault 2): URLError,
                # timeout, reset/refused, IncompleteRead and kin may
                # have reached GitHub. Ledger ONE kind-call row with
                # outcome unknown and no status BEFORE propagating
                # the original exception, no retry, no pause marker
                # (unknown is not 403); budget/tripwire/throttle/
                # proof accounting count it. Pre-wire runtime
                # refusals (e.g. GithubPaused in a request factory)
                # are not OSError/HTTPException and stay uncounted.
                self._last = self.clock()
                rec = {"kind": "call", "at": self._last,
                       "method": method, "path": path,
                       "priority": priority, "pid": os.getpid(),
                       "outcome": "unknown",
                       "error_type": type(e).__name__,
                       "error": str(e)[:500]}
                if caller is not None:
                    rec["caller"] = caller
                if installation is not None:
                    rec["installation"] = installation
                if tenant is not None:
                    rec["tenant"] = tenant
                if clearance_rec is not None:
                    rec["scoped_clearance"] = clearance_rec
                try:
                    self._ledger(rec)
                except Exception as ledger_error:
                    # An unaccounted possibly-sent call fails closed:
                    # pause the house rather than keep spending on a
                    # ledger that cannot count, and say so.
                    marker_error = self._write_pause_marker({
                        "reason": "unknown-outcome GitHub call could "
                                  "not be ledgered; paused fail-closed",
                        "paused_at": self._last,
                        "release": "Only after the ledger is repaired "
                                   "and explicit operator lift; "
                                   "never automatically",
                        "by": "gh_broker - Systems Ops desk - "
                              "Harbor (Muse)"},
                        preserve_existing=True)
                    raise LedgerIntegrityError(
                        f"unknown-outcome call {method} {path} "
                        f"({type(e).__name__}: {e}) could not be "
                        f"ledgered ({ledger_error}); "
                        + (f"pause marker write also failed "
                           f"({marker_error})" if marker_error else
                           "paused fail-closed")
                        + ", no retry") from e
                raise
            self._last = self.clock()
            # Header capture never raises: malformed timing is recorded
            # as malformed, and the stop-dead below stands regardless.
            rate_limit = capture_rate_limit_headers(rheaders, self._last)
            rec = {"kind": "call", "at": self._last,
                   "method": method, "path": path,
                   "priority": priority, "status": status,
                   "pid": os.getpid(), "outcome": "http"}
            if caller is not None:
                rec["caller"] = caller
            if installation is not None:
                rec["installation"] = installation
            if tenant is not None:
                rec["tenant"] = tenant
            if rate_limit is not None:
                rec["rate_limit"] = rate_limit
            if clearance_rec is not None:
                rec["scoped_clearance"] = clearance_rec
            ledger_error = None
            try:
                self._ledger(rec)
            except Exception as e:
                # Review adoption-recheck fault 2: a definitely-sent HTTP
                # call whose row cannot be written must not fail open.
                # No second ledger attempt (a partial write may exist);
                # the pause marker below is attempted regardless.
                ledger_error = e
            if status in (403, 429):
                marker = {
                    "reason": f"GitHub HTTP {status} on {method} {path}; "
                              "stop-dead, broker paused to end retries",
                    "status": status,
                    "paused_at": self._last,
                    "release": "Only after standing quota/reset machinery "
                               "establishes calls may resume and explicit "
                               "operator lift; never automatically",
                    "by": "gh_broker - Systems Ops desk - Harbor (Muse)"}
                if rate_limit is not None:
                    marker["rate_limit"] = rate_limit
                if ledger_error is not None:
                    marker["ledger_error"] = (
                        f"{type(ledger_error).__name__}: {ledger_error}")
                # 403/429 marker regardless of the ledger, including a
                # new marker over a clearance's original pause.
                marker_error = self._write_pause_marker(marker)
                if self.failure_recorder is not None:
                    # One recording site for every adopted caller;
                    # stable event_id so the same stop counts once.
                    # A recording failure never loses the stop-dead:
                    # with a working ledger the error is ledgered; with
                    # a failed one the marker/IntegrityError still win.
                    try:
                        self.failure_recorder(
                            "github-403", f"{method} {path} -> {status}",
                            at=self._last,
                            event_id=f"broker:{status}:{method}:{path}:{self._last}")
                    except Exception as e:
                        if ledger_error is None:
                            try:
                                self._ledger({
                                    "kind": "failure-record-error",
                                    "at": self.clock(), "status": status,
                                    "method": method, "path": path,
                                    "error": f"{type(e).__name__}: {e}"})
                            except Exception:
                                pass   # marker below still decides
                if ledger_error is not None or marker_error is not None:
                    raise _ledger_integrity_error(
                        f"HTTP {status} call {method} {path} could not be "
                        "fully accounted for"
                        + (f"; ledger failed ({ledger_error})"
                           if ledger_error is not None else "")
                        + (f"; pause marker write failed ({marker_error})"
                           if marker_error is not None else
                           "; paused fail-closed")
                        + ", no retry", status, body,
                        rheaders) from (ledger_error or marker_error)
                raise _http_error(RateLimitStop, status, method, path,
                                  body, rheaders)
            if ledger_error is not None:
                marker_error = self._write_pause_marker({
                    "reason": f"GitHub HTTP {status} call {method} {path} "
                              "could not be ledgered; paused fail-closed",
                    "status": status,
                    "paused_at": self._last,
                    "ledger_error": (f"{type(ledger_error).__name__}: "
                                     f"{ledger_error}"),
                    "release": "Only after the ledger is repaired and "
                               "explicit operator lift; never "
                               "automatically",
                    "by": "gh_broker - Systems Ops desk - Harbor (Muse)"},
                    preserve_existing=True)
                raise _ledger_integrity_error(
                    f"HTTP {status} call {method} {path} could not be "
                    f"ledgered ({ledger_error}); "
                    + (f"pause marker write also failed ({marker_error})"
                       if marker_error is not None else "paused fail-closed")
                    + ", no retry", status, body,
                    rheaders) from ledger_error
            if status == 304:
                if path in etags:
                    return etags[path][1]
                raise IntegrityError(
                    f"304 for {path} with no cached ETag body")
            if status >= 400:
                raise _http_error(RuntimeError, status, method, path,
                                  body, rheaders)
            rheaders = rheaders if isinstance(rheaders, dict) else {}
            etag = rheaders.get("ETag") or rheaders.get("etag")
            if conditional and method == "GET" and etag and body is not None:
                etags[path] = [etag, body]
                self._save_etags(etags)
            return body


class BlobCache:
    """Persistent, SHA-keyed, hash-verified on every read.

    Every read/fetch/write runs under the broker door, so two
    processes wanting the same blob make one wire call, and tmp files
    are per-process unique besides.
    """

    def __init__(self, broker, root):
        self.broker = broker
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, sha):
        return self.root / sha[:2] / sha

    def get(self, slug, sha, priority="ci", caller=None):
        with self.broker.door():
            p = self._path(sha)
            if p.exists():
                data = p.read_bytes()
                if git_blob_sha(data) == sha:
                    return data, True
                p.unlink()  # corruption caught, never served
                self.broker._ledger({"kind": "cache-corruption",
                                     "at": self.broker.clock(), "sha": sha})
            b = self.broker.call("GET", f"/repos/{slug}/git/blobs/{sha}",
                                 priority=priority, caller=caller)
            data = base64.b64decode(b["content"])
            if git_blob_sha(data) != sha:
                raise IntegrityError(f"blob {sha} bytes do not hash to sha")
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{sha}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(data); tmp.replace(p)
            return data, False


def _safe_relpath(raw):
    """A tree path that cannot leave the destination, or refusal."""
    if (not isinstance(raw, str) or not raw or "\x00" in raw
            or "\\" in raw or raw.startswith("/")):
        raise IntegrityError(f"unsafe tree path {raw!r}")
    parts = PurePosixPath(raw).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise IntegrityError(f"unsafe tree path {raw!r}")
    return parts


def _validate_tree(blobs):
    seen = {}
    for e in blobs:
        parts = _safe_relpath(e.get("path"))
        mode = str(e.get("mode") or "100644")
        if mode not in BLOB_MODES:
            raise IntegrityError(f"unknown blob mode {mode!r} at {e['path']}")
        if parts in seen:
            raise IntegrityError(f"duplicate tree path {e['path']}")
        seen[parts] = e
    for parts in seen:  # a file cannot also be another file's parent
        for i in range(1, len(parts)):
            if parts[:i] in seen:
                raise IntegrityError(
                    f"tree path {'/'.join(parts)} is under a file")
    return seen


def _safe_symlink_target(dest, parts, data):
    target = data.decode(errors="strict")
    if not target or "\x00" in target or target.startswith("/"):
        raise IntegrityError(f"unsafe symlink target {target!r}")
    # Lexical resolution only: the link, followed from its own
    # directory, must stay inside the destination.
    stack = list(parts[:-1])
    for p in PurePosixPath(target).parts:
        if p == "..":
            if not stack:
                raise IntegrityError(
                    f"symlink {'/'.join(parts)} escapes destination")
            stack.pop()
        elif p not in ("", "."):
            stack.append(p)
    return target


def checkout_cached(broker, cache, slug, sha, dest, priority="ci",
                    caller=None):
    """Exact-SHA tree, serial, unchanged blobs never refetched.

    Refuses a non-empty (or non-directory) destination before any
    call, validates every path/mode before fetching blobs, writes
    regular files first and in-tree symlinks last.
    Returns (files, skipped, stats); ``make_checkout`` adapts to the
    live 2-tuple.
    """
    dest = Path(dest)
    if dest.exists() and not dest.is_dir():
        raise IntegrityError(f"checkout dest {dest} is not a directory")
    if dest.is_dir() and any(dest.iterdir()):
        raise IntegrityError(f"checkout dest {dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    tree = broker.call("GET", f"/repos/{slug}/git/trees/{sha}?recursive=1",
                       priority=priority, caller=caller)
    if tree.get("truncated"):
        raise IntegrityError("truncated tree; refuse partial checkout")
    blobs = [e for e in tree["tree"] if e["type"] == "blob"]
    by_parts = _validate_tree(blobs)   # before a single blob fetch
    skipped, fetched, hits, done, wanted = [], 0, 0, {}, []
    for parts, e in by_parts.items():   # serial: no 8-worker burst
        if e.get("size", 0) > MAX_BLOB:
            skipped.append(e["path"]); continue
        if e["sha"] not in done:        # dedupe identical blobs
            data, hit = cache.get(slug, e["sha"], priority=priority,
                                  caller=caller)
            done[e["sha"]] = data
            hits += hit; fetched += (not hit)
        wanted.append((parts, e))
    links = []
    for parts, e in wanted:             # validate links before writing
        if str(e.get("mode") or "100644") == "120000":
            links.append((parts, _safe_symlink_target(
                dest, parts, done[e["sha"]])))
    for parts, e in wanted:
        mode = str(e.get("mode") or "100644")
        if mode == "120000":
            continue
        p = dest.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(done[e["sha"]])
        p.chmod(0o755 if mode == "100755" else 0o644)
    for parts, target in links:         # links last, never written through
        p = dest.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target)
    return (len(blobs) - len(skipped), skipped,
            {"tree_calls": 1, "blob_fetches": fetched, "cache_hits": hits,
             "unique_blobs": len(done)})


def make_checkout(broker, cache, priority="ci"):
    """Live wiring shape: holoci.checkout(slug, sha, dest) returns
    exactly (files, skipped). Stats go to the ledger, not the tuple."""
    def checkout(slug, sha, dest):
        files, skipped, stats = checkout_cached(
            broker, cache, slug, sha, dest, priority=priority)
        with broker.door():
            broker._ledger({"kind": "checkout", "at": broker.clock(),
                            "slug": slug, "sha": sha, "files": files,
                            "skipped": len(skipped), **stats})
        return files, skipped
    return checkout


def audit_due(state_repo, main_sha):
    """Closed-merge audit only when main moved since the last COMPLETE
    audit, or a partial audit left a retry owed. Old code listed
    closed PRs every 300s poll, forever."""
    return bool(state_repo.get("audit_retry_owed")) or \
        state_repo.get("last_audited_main") != main_sha


def mark_audited(state_repo, main_sha):
    """Complete audits only — run_incremental_audit is the caller."""
    state_repo["last_audited_main"] = main_sha
    state_repo.pop("audit_retry_owed", None)


def run_incremental_audit(state_repo, main_sha, audit_fn):
    """Mark-only-on-complete audit (review fault 3).

    ``audit_fn()`` returns a mapping: ``complete`` (bool, required),
    ``retry_owed`` (items left unaudited: unreadable inputs, failed
    writes), plus anything the caller wants back. A partial outcome
    or an exception NEVER advances ``last_audited_main``; it records
    ``audit_retry_owed`` so the same main is due again next poll, and
    exceptions (including RateLimitStop) re-raise after recording.
    The caller persists state either way. Returns the outcome, or
    None when no audit was due.
    """
    if not audit_due(state_repo, main_sha):
        return None
    try:
        outcome = audit_fn()
    except Exception as e:
        state_repo["audit_retry_owed"] = {
            "main_sha": main_sha, "items": "unknown",
            "reason": f"{type(e).__name__}: {e}"}
        raise
    if not isinstance(outcome, dict) or "complete" not in outcome:
        state_repo["audit_retry_owed"] = {
            "main_sha": main_sha, "items": "unknown",
            "reason": "audit outcome carries no complete flag"}
        raise IntegrityError("audit outcome carries no complete flag")
    retry = outcome.get("retry_owed") or []
    if outcome["complete"] and not retry:
        mark_audited(state_repo, main_sha)
    else:
        state_repo["audit_retry_owed"] = {
            "main_sha": main_sha, "items": list(retry),
            "reason": outcome.get("reason", "partial audit")}
    return outcome
