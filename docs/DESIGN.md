# HoloCI design summary

This is the public summary of the design record the code was built
against. The code's docstrings carry the detailed rationale and
refer to design sections by mark (§); this document distills what
those sections decide.

## The gate

The daemon polls GitHub for pull-request heads it has not graded.
For each head it checks the repo out, runs the repo's own suites,
and compares the failure set against a recorded **baseline** — the
failure set of a control run. The verdict is comparative, never
absolute:

- no failures beyond the baseline → GREEN;
- failures beyond the baseline → RED, naming the new failures;
- a run that cannot be graded (checkout failed, suite errored, the
  baseline unreadable) → reported as ungradeable, never as green.

Ungradeable posts as RED with the reason first in the status. Exit
code 0 is not enough for GREEN: every suite must finish, at least one
of its tests must pass or fail, and every counted failure must be
listed by name. Setup errors, teardown errors, and failed subtests
count as failures. A fix registry or revert check that could not be
read, or a Python file left out of the checkout for its size, also
makes a run ungradeable. A repo that has no fix registry is graded
without that leg.

**The test-count floor** (`count_floor.py`). Each suite's floor is the
most tests it has run on the main branch. A head that runs fewer is
RED, so deleting or newly skipping a test shows. Skipped and
expected-to-fail tests do not count as run. Only main raises the
floor, and nothing lowers it by itself; main is held to it too. To
accept a smaller suite, run `holoci.py --lower-floor "reason" --repo
NAME`: the floor becomes what main last ran, the act is recorded, and
the heads held back by the old floor are graded again. Until main has
been graded once there is no floor, and no pull request is GREEN. The
mesh node reads the same floor from main's results in the store
(`store.test_floor`, `store.lower_floor`).

**Documents only.** A pull request whose files are all documents is
not run and is NOT JUDGED. Its status is "pending", the only GitHub
state that is neither a pass nor a failure; where the status is a
required check, GitHub keeps the merge button closed. The merge audit
does not report such a merge, after checking again that only documents
were merged.

What this does not catch: a deleted test replaced by another in the
same suite, and code under test that forges pytest's output.

The verdict is posted as a commit status under one context name.
Reports are committed to a reports branch by a writer that can
commit files and open pull requests but never merges.

A suite runs a pull request's own code, so it is kept away from the
gate's credentials (`suite_env.py`): an allowlisted environment, a
gate process whose `/proc` entries are sealed, and an unprivileged
user whenever the gate runs as root. If that cannot be set up the
suite is not run and the head is ungradeable. A head from a fork is
refused outright. Not covered: files readable by the gate's own user
when it is not root, network access, and processes a suite leaves
running.

Two disciplines wrap every GitHub call the daemon makes:

- **The pause gate.** A marker file (`PAUSED.json`) stops all
  GitHub traffic before any transport. The gate is checked by the
  daemon, by the broker, at the wire, and by the service unit
  before start — a pause that only some callers honor is not a
  pause.
- **The broker.** All calls pass one broker process, which keeps a
  shared call budget across priority classes (merge reserve first),
  a ledger of every call, and per-route throttles. A rate-limit
  response (403/429) is a stop, not a retry: the broker halts the
  class and records why.

## The mesh

The mesh lets independent nodes verify the gate's work — and each
other's — without any of them becoming a second gate.

- **The store** is a Postgres database (`mesh/schema.sql`). All
  protocol state lives there: tenants, nodes, work items, results,
  claims, agreements, baselines, and an append-only event log.
  `mesh/store.py` is the whole client protocol in one module; a
  node needs nothing else to speak it.
- **Work and claims.** A head to verify is a work item. A node
  claims it under a lease with a fencing token: the store hands
  each claim a strictly increasing fence, and a result written
  under a stale fence is refused. Two nodes can race; only the
  current claim-holder's verdict lands.
- **Results and agreements.** A node files its verdict as a result.
  When two nodes' results for the same head are compared, the
  comparison is recorded as an agreement (agree or disagree, with
  both verdicts named). Disagreement is a finding, not an error —
  it is how a wrong gate gets caught.
- **Tenancy and roles.** Row-level security separates tenants.
  Each node connects under its own database role and can write
  only its own rows; the operator role stands outside the tenant
  policies. Enrolling a node is a recorded act in the event log,
  not a config edit.
- **The trust ladder.** A node starts *enrolled* (it may observe),
  becomes *advisory* (its verdicts are recorded beside the gate's),
  and is promoted only on evidence: a run of consecutive agreeing
  verdicts on distinct heads — including at least one RED head, a
  passed fault plant per node among the counted pairs, and at
  least one pair straddling a restart of one of the nodes. Until
  promotion, a node's verdict changes nothing; the gate remains
  the single voice that posts.

## Baby nodes

A baby node is a small co-located sense: one service deployed
beside a project, holding no GitHub credential and running no
suites. It heartbeats into the store and files **firsthand
reports** of what its own project serves (health endpoints, asset
freshness, name resolution). A baby's report on its own project is
evidence, never agreement: gate-grade agreement requires an
**outside voice**, so babies cross-check each other in a ring —
each baby's project is checked by a different baby, and the
agreement is computed by the reader of the store, never by the
baby itself.

**Silence is a red.** A baby that stops reporting past its bound
is read as dark by the watch, and the read is disambiguated by the
outside voice: if the outside voice still speaks, the silent baby
is the finding; if everything is silent, the store itself is read
first.

## Self-repair

The gate watches itself with the same suspicion it applies to
code. A failure registry records each failure class with its
evidence; a repeat of the same class inside its window is a
finding that outranks the original failure. The daemon's own
deaths are recorded before they are cured, cures are confirmed
against the daemon's heartbeat rather than assumed, and a stall —
heads waiting with no verdict — trips its own wire. Temporary
space is preflighted before suites run, because a full scratch
disk fails suites in ways that look like code failures.
