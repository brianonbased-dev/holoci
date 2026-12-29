#!/usr/bin/env python3
"""Shared pause gate + broker client for house GitHub code callers.

Incident 2026-12-13: PAUSED.json was a watch-level convention, so
every caller that did not personally look called anyway. Code
callers now come through here:

- ``require_unpaused`` reuses ``github_pause_gate.pause_state``
  semantics exactly: marker present in ANY form (valid, malformed,
  unreadable, broken symlink) refuses; only a genuinely absent
  marker clears. A scoped lift that leaves the marker standing
  does NOT clear this guard. No environment override exists.
- ``broker_call`` / ``checkout`` adopt the canonical broker
  (broker/gh_broker.py in this repo, shared blob cache + call
  ledger + tripwire, repeat-failure recorder wired): serialized,
  throttled,
  budgeted, ledgered, 403/429 stop-dead writing the marker. The
  pause is checked before the broker is built, again for writes,
  and again inside the request factory at the wire, so a marker
  landing during throttle still makes zero wire calls. The GitHub
  surrogate (dynamic_credentials) is imported lazily, only after
  the gate clears, never at module import.
- Hard-gated callers (status/body probes whose interface the
  broker cannot preserve) call ``require_unpaused`` before every
  request; they are gated, NOT broker-adopted or ledgered, and
  CODE-CALLERS.md names them as such.

Broker HTTP errors (>=400, except 403/429 stop-dead) are
re-raised as urllib.error.HTTPError so existing 404 handlers keep
working. 403/429 stay RateLimitStop and must never be swallowed
as an ordinary miss.

— Systems Ops desk · Harbor (Muse)
"""
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

# P18: the installation root is this file's own directory, never
# a home-directory layout.
HOLOCI = Path(__file__).resolve().parent
MARKER = HOLOCI / "PAUSED.json"
BROKER_ROOT = HOLOCI / "broker"
REPAIR_ROOT = HOLOCI / "repair"
API = "https://api.github.com"

if str(HOLOCI) not in sys.path:
    sys.path.insert(0, str(HOLOCI))
from github_pause_gate import pause_state  # noqa: E402  (local, no network)


class GithubPaused(RuntimeError):
    """Pause marker standing; zero GitHub calls were made."""


def require_unpaused(caller="unknown", marker=None):
    st = pause_state(MARKER if marker is None else marker)
    if st["paused"]:
        detail = st.get("marker_detail") or {}
        malformed = any(k in detail for k in
                        ("malformed_marker", "unreadable_or_malformed_marker"))
        raise GithubPaused(
            f"{caller}: GitHub pause marker standing"
            + (" (malformed/unreadable, fail closed)" if malformed else "")
            + "; no GitHub calls")
    return None


def require_unpaused_scoped(caller="unknown", installation=None,
                            tenant=None, marker=None):
    """``require_unpaused`` PLUS the M2 scoped pauses (broker
    root's scoped-pauses.json): a standing scoped pause covering
    this call's tenant/installation refuses with zero GitHub
    calls, in any recorded form. A pure conjunction — the scoped
    surface can only ADD refusal to the marker's, never clear it:
    a scoped record that says "not paused" for its scope leaves
    the marker's verdict exactly where it was (the operator's
    guard, service-shape M2). For hard-gated callers whose interface the
    broker cannot preserve, this is the gate they call before
    every request when their calls carry an attribution."""
    require_unpaused(caller, marker=marker)
    gb = _broker_module()
    covered = gb.scoped_pause_cover(
        BROKER_ROOT, installation=installation, tenant=tenant)
    if covered is not None:
        raise GithubPaused(
            f"{caller}: scoped pause standing ({covered}); "
            "no GitHub calls")
    return None


_BROKER = None  # singleton; tests may inject a temp-root Broker


def _broker_module():
    for p in (BROKER_ROOT, REPAIR_ROOT):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    import gh_broker
    return gh_broker


def _make_request(method, path, payload, headers):
    # At the wire, after broker throttle: a marker that landed
    # meanwhile still stops this call with zero transport.
    require_unpaused("broker transport")
    _helper_dir = os.environ.get("HOLOCI_CREDENTIAL_HELPER_DIR")
    if _helper_dir and _helper_dir not in sys.path:
        sys.path.insert(0, _helper_dir)
    import dynamic_credentials as dc
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", **(headers or {})})
    dc.add_surrogate_to_request(req, "custom.github",
                                allowed_hosts=["api.github.com"])
    return req


def broker():
    global _BROKER
    if _BROKER is None:
        gb = _broker_module()
        from repeat_failure import RepeatFailure
        _BROKER = gb.Broker(
            gb.urlopen_transport(_make_request), BROKER_ROOT, MARKER,
            failure_recorder=RepeatFailure(REPAIR_ROOT).record)
    return _BROKER


def _path(path):
    p = str(path)
    if p.startswith(API):
        p = p[len(API):]
    if not p.startswith("/"):
        p = "/" + p
    if p.startswith("//") or "://" in p:
        raise ValueError(f"refusing non-api.github.com path {path!r}")
    return p


def broker_call(method, path, payload=None, priority="ci",
                conditional=False, caller="unknown",
                installation=None, tenant=None):
    require_unpaused(caller)            # before broker/route import use
    if method.upper() != "GET":
        require_unpaused(caller + " (pre-write recheck)")
    path = _path(path)
    try:
        # Gen 2 attribution: the caller name this function has
        # always accepted is finally threaded to the broker's call
        # row. The guard's own default, "unknown", is its sentinel
        # for *unsupplied* and maps to omission — the broker records
        # no default string, so a present field marks an identified
        # caller (DESIGN.md SS1).
        # M2 attribution rides the same road: installation/tenant
        # thread to the broker's call row when supplied, and are
        # omitted (never defaulted) when not.
        return broker().call(method.upper(), path, payload,
                             priority=priority, conditional=conditional,
                             caller=None if caller == "unknown"
                             else caller,
                             installation=installation, tenant=tenant)
    except _broker_module().PauseRefused as e:
        # Broker wire recheck (marker landed during throttle) fires
        # before the transport's own; keep the GithubPaused shape.
        raise GithubPaused(str(e)) from e
    except RuntimeError as e:
        # Plain broker "HTTP <code> ..." (>=400) -> HTTPError for
        # existing 404 handlers. Subclasses (RateLimitStop 403/429,
        # BudgetRefused, GithubPaused) propagate untouched.
        m = re.match(r"HTTP (\d{3}) ", str(e)) if type(e) is RuntimeError else None
        if m:
            # 2026-12-17 (github-pr-500): the broker's bounded,
            # redacted error body rides the HTTPError — readable via
            # e.read() like a wire HTTPError, plus named attributes —
            # instead of a bodiless re-raise.
            body = getattr(e, "response_body", "") or ""
            err = urllib.error.HTTPError(
                API + path, int(m.group(1)), str(e), None,
                io.BytesIO(body.encode("utf-8", "replace")))
            err.response_body = body
            err.request_id = getattr(e, "request_id", None)
            err.body_truncated = getattr(e, "body_truncated", False)
            raise err from e
        raise


def checkout(slug, sha, dest, priority="watcher", caller="checkout"):
    """Shared-cache serial checkout: 1 tree + changed blobs only."""
    require_unpaused(caller)
    gb = _broker_module()
    b = broker()
    cache = gb.BlobCache(b, Path(b.root) / "blob-cache")
    return gb.checkout_cached(b, cache, slug, sha, dest,
                              priority=priority, caller=caller)


# -- gen 2 (2026-12-28): the pacing contract for bulk jobs -----------
# Any job expecting more than ~150 calls (roughly half a checkout
# walk) is "bulk" and declares itself here BEFORE its first call.
# bulk_gate reads the broker's budget-state.json — a file read, so
# it spends no GitHub call and needs no pause-gate check — and
# returns the instruction the job honors by contract, exactly as
# the pause gate is honored today: proceed / pace / defer, with the
# numbers behind it. It advises and paces; it never refuses a call
# (broker-level enforcement of declarations is the named question
# if a fire lands with the contract in place). Thresholds key on
# the SUMMED house budget the state file carries, never a per-node
# fraction.
#
# -- gen 3 (2026-12-28): the rate leg --------------------------------
# Gen 2's gate paced a STOCK (trailing_60 + estimate <= ceiling)
# while the fire's decisive leg is a RATE (trailing_10 x 6 >= 60%
# of budget, with trailing_60 >= 30%). The gen-3 fire was a single
# 1,292-call assembly whose stock peak at declaration was 1,422 —
# proceed, unimpeded — and which then held the projection over
# the fire's leg for 37 minutes on its own. The gate now tests
# the declaration's shape against BOTH legs: a job proceeds
# unimpeded only if its declared shape cannot, by itself, satisfy
# the fire's projected+sustained leg. the design record SS4
# carries the derivation,
# the three-episode table, and the one recorded verdict the
# reconciliation deliberately flips (gen 2's prune example).

BULK_THRESHOLD = 150          # calls; above this a job is bulk
BULK_CEILING_FRACTION = 0.8   # of the summed budget: 2,400 of 3,000
BULK_CHUNK = 100              # calls between state re-checks when pacing

# Rate-leg constants, as fractions of the summed budget the state
# carries (mesh constraint: never a per-node figure). The ceiling
# is the stock margin (0.8) applied to the fire's projected leg
# (0.6): 0.48 of budget, 1,440 at 3,000. The floor is the fire's
# own sustain fraction: 0.3 of budget, 900 at 3,000.
BULK_RATE_CEILING_FRACTION = 0.48
BULK_SUSTAIN_FLOOR_FRACTION = 0.3
RATE_LEG_ENABLED = True       # fault-injection switch (proof SS4)


def _rate_contribution(estimate, duration):
    """The declaration's peak projected contribution, in calls/hr:
    its own calls inside one trailing-10 window, x6. With a
    declared duration, the lesser of the whole estimate and what
    the declared pace puts inside 600s; without one, the
    conservative shape — the whole estimate arriving inside a
    single trailing-10 window."""
    if duration is None:
        return 6 * estimate
    return 6 * min(estimate, estimate * 600.0 / duration)


def bulk_gate(estimate, caller, record_path=None, now=None,
              duration=None):
    """Declare a bulk job's expected call count; get its pacing
    instruction. ``estimate`` is the job's own word (a positive
    int); ``caller`` its house name; ``duration`` (gen 3) its
    expected span in seconds — optional, but a job that omits it
    is read at the conservative shape (its whole estimate inside
    one trailing-10 window). Returns a dict:

      instruction     "proceed" | "pace" | "defer"
      projected_peak  trailing_60 + estimate (the stock peak;
                      None when the state is unknown)
      ceiling         BULK_CEILING_FRACTION of the summed budget
      duration, rate_contribution, rate_ceiling, sustain_floor,
      self_sufficient — the rate leg's numbers (gen 3)
      trailing_60, estimate, hourly_budget, state_at, state_age,
      known — the numbers behind the instruction
      chunk           BULK_CHUNK when pacing, else None

    proceed: BOTH legs pass — the stock peak is within the
             ceiling AND the declared shape cannot by itself
             satisfy the fire's projected+sustained leg (its
             estimate is under the sustain floor, or its peak
             projected contribution is within the rate ceiling).
    pace:    either leg fails but the hour still has room to
             start — work in chunks of ``chunk`` calls,
             re-calling bulk_gate with the REMAINING estimate
             (and remaining duration) at each boundary, and
             pause while the live instruction says the hour is
             over the line: trailing_60 + remaining > ceiling on
             the stock leg; on the rate leg, hold a sustained
             pace of at most rate_ceiling/6 calls per
             trailing-10 window and pause while the budget
             state's projected_hour + your own current
             contribution exceeds the fire's projected leg
             (0.6 of budget). A stale/missing/unparseable
             budget state is UNKNOWN, and unknown reads as pace,
             never as proceed (fail-closed, gen-2 DESIGN.md SS2).
    defer:   the trailing hour alone is already at/over the
             stock ceiling — do not start; re-check as the hour
             drains.

    The declaration (this return value) is the job's record: pass
    ``record_path`` to append it as a JSON line to the job's own
    staging record (never the broker ledger)."""
    import time as _time
    if (not isinstance(estimate, int) or isinstance(estimate, bool)
            or estimate <= 0):
        raise ValueError("estimate must be a positive int")
    if not isinstance(caller, str) or not caller:
        raise ValueError("caller must be a non-empty string")
    if duration is not None and (
            not isinstance(duration, (int, float))
            or isinstance(duration, bool) or duration <= 0):
        raise ValueError("duration must be a positive number of "
                         "seconds or None")
    if now is None:
        now = _time.time()
    gb = _broker_module()
    view = gb.read_budget_state(BROKER_ROOT, now=now)
    state = view["state"]
    budget = (state or {}).get("hourly_budget", 3000)
    ceiling = int(budget * BULK_CEILING_FRACTION)
    rate_ceiling = int(budget * BULK_RATE_CEILING_FRACTION)
    sustain_floor = int(budget * BULK_SUSTAIN_FLOOR_FRACTION)
    contribution = _rate_contribution(estimate, duration)
    self_sufficient = bool(
        RATE_LEG_ENABLED and estimate >= sustain_floor
        and contribution > rate_ceiling)
    out = {"kind": "bulk-declaration", "at": now, "caller": caller,
           "estimate": estimate, "duration": duration,
           "hourly_budget": budget, "ceiling": ceiling,
           "rate_contribution": contribution,
           "rate_ceiling": rate_ceiling,
           "sustain_floor": sustain_floor,
           "self_sufficient": self_sufficient,
           "known": view["known"],
           "state_at": (state or {}).get("at"),
           "state_age": view.get("age"), "chunk": None,
           "trailing_60": None, "projected_peak": None}
    if not view["known"]:
        out["instruction"] = "pace"
        out["chunk"] = BULK_CHUNK
        out["reason"] = ("budget state unknown or stale; pace, "
                         "do not proceed unimpeded")
    else:
        trailing = state["trailing_60"]
        peak = trailing + estimate
        out["trailing_60"] = trailing
        out["projected_peak"] = peak
        if peak <= ceiling and not self_sufficient:
            out["instruction"] = "proceed"
            out["reason"] = (f"projected peak {peak} <= ceiling "
                             f"{ceiling}; declared shape cannot "
                             f"alone reach the fire's legs (rate "
                             f"contribution {contribution:.0f}/hr "
                             f"vs rate ceiling {rate_ceiling}, "
                             f"sustain floor {sustain_floor})")
        elif trailing >= ceiling:
            out["instruction"] = "defer"
            out["reason"] = (f"trailing hour {trailing} already at "
                             f"ceiling {ceiling}; wait for the "
                             "hour to drain")
        else:
            out["instruction"] = "pace"
            out["chunk"] = BULK_CHUNK
            legs = []
            if peak > ceiling:
                legs.append(
                    f"stock: projected peak {peak} > ceiling "
                    f"{ceiling}; pause while trailing_60 + "
                    f"remaining > ceiling")
            if self_sufficient:
                legs.append(
                    f"rate: declared shape can alone satisfy the "
                    f"fire's projected+sustained leg (estimate "
                    f"{estimate} >= sustain floor {sustain_floor}, "
                    f"peak projected contribution "
                    f"{contribution:.0f}/hr > rate ceiling "
                    f"{rate_ceiling}); hold a sustained pace of "
                    f"at most {rate_ceiling // 6} calls per "
                    f"trailing-10 window and pause while the "
                    f"budget state's projected_hour + your own "
                    f"current contribution exceeds "
                    f"{int(budget * 0.6)}/hr")
            out["reason"] = ("; ".join(legs)
                             + f"; work in {BULK_CHUNK}-call "
                             "chunks, re-check at each boundary")
    if record_path is not None:
        with open(record_path, "a") as f:
            f.write(json.dumps(out, sort_keys=True) + "\n")
    return out


def installation_gate(estimate, caller, installation,
                      record_path=None, now=None, duration=None):
    """bulk_gate's pacing contract, per installation (M2): the
    same two legs — the stock ceiling and the gen-3 rate ceiling
    — evaluated against the named installation's own section of
    the budget state (its own trailing hour and its own budget,
    default DEFAULT_INSTALLATION_BUDGET) instead of the global
    section. Reads broker/budget-state.json and appends the
    declaration to ``record_path`` when given; makes zero GitHub
    calls. Unknown state — missing file, missing installations
    section, missing entry for the name, stale stamp — reads as
    pace, never proceed: bulk_gate's fail-closed rule, unchanged.

    ``duration`` is bulk_gate's: the caller's declared wall-clock
    seconds for the WHOLE job; the rate leg uses the same
    six-trailing-10-window convention against the installation's
    own budget. One recorded shape differs from bulk_gate's, and
    it is the point: an installation's ceiling derives from ITS
    budget, so a tenant's bulk is paced by its own budget even
    while the global hour is quiet — and the global gate is
    untouched by anything here (conjunction, never a substitute).
    """
    if not isinstance(estimate, int) or isinstance(estimate, bool) \
            or estimate < 0:
        raise ValueError("estimate must be a non-negative int")
    if not (isinstance(installation, str) and installation):
        raise ValueError("installation must be a non-empty string")
    if duration is not None and (not isinstance(duration, (int, float))
                                 or isinstance(duration, bool)
                                 or duration <= 0):
        raise ValueError("duration must be a positive number of "
                         "seconds, or None when undeclared")
    gb = _broker_module()
    view = gb.read_budget_state(BROKER_ROOT, now=now)
    state = view.get("state")
    entry = None
    if state:
        entry = (state.get("installations") or {}).get(installation)
    out = {"kind": "installation-declaration", "at": now,
           "caller": caller, "installation": installation,
           "estimate": estimate, "duration": duration,
           "instruction": None, "reason": None,
           "known": view["known"], "state_at": (state or {}).get("at"),
           "state_age": view.get("age"), "chunk": None,
           "trailing_60": None, "projected_peak": None}
    if not view["known"] or entry is None:
        out["instruction"] = "pace"
        out["chunk"] = BULK_CHUNK
        out["reason"] = ("per-installation budget state unknown, "
                         "stale, or carries no entry for this "
                         "installation; pace, do not proceed "
                         "unimpeded")
    else:
        budget = entry["hourly_budget"]
        ceiling = int(budget * BULK_CEILING_FRACTION)
        rate_ceiling = int(budget * BULK_RATE_CEILING_FRACTION)
        sustain_floor = int(budget * BULK_SUSTAIN_FLOOR_FRACTION)
        trailing = entry["trailing_60"]
        peak = trailing + estimate
        effective = estimate if duration is None else min(
            estimate, estimate * 600.0 / duration)
        contribution = 6.0 * effective
        self_sufficient = (estimate >= sustain_floor
                           and contribution > rate_ceiling)
        out["trailing_60"] = trailing
        out["projected_peak"] = peak
        if peak <= ceiling and not self_sufficient:
            out["instruction"] = "proceed"
            out["reason"] = (f"projected peak {peak} <= "
                             f"installation ceiling {ceiling} "
                             f"(budget {budget})")
        elif trailing >= ceiling:
            out["instruction"] = "defer"
            out["reason"] = (f"installation trailing hour "
                             f"{trailing} already at ceiling "
                             f"{ceiling}; wait for the hour to "
                             "drain")
        else:
            out["instruction"] = "pace"
            out["chunk"] = BULK_CHUNK
            out["reason"] = (f"installation budget {budget}: "
                             f"projected peak {peak} vs ceiling "
                             f"{ceiling}, rate contribution "
                             f"{contribution:.0f}/hr vs rate "
                             f"ceiling {rate_ceiling}; work in "
                             f"{BULK_CHUNK}-call chunks, re-check "
                             "at each boundary")
    if record_path is not None:
        with open(record_path, "a") as f:
            f.write(json.dumps(out, sort_keys=True) + "\n")
    return out
