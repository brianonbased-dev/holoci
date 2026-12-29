-- HoloCI mesh queue store — schema (MESH-DESIGN.md §2).
-- Shapes are the design's contract; types are the builder's.
-- Idempotent: safe to re-apply.

BEGIN;

CREATE TABLE IF NOT EXISTS work (
    repo               text NOT NULL,
    sha                text NOT NULL,
    ref_label          text NOT NULL,
    kind               text NOT NULL CHECK (kind IN ('main','pr','docs-skip')),
    state              text NOT NULL DEFAULT 'queued'
                       CHECK (state IN ('queued','claimed','done','posting','posted','failed')),
    attempts           int  NOT NULL DEFAULT 0,
    suite_profile_hash text NOT NULL,
    enqueued_by        text NOT NULL,
    enqueued_at        timestamptz NOT NULL DEFAULT now(),
    current_epoch      int  NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, sha)
);

CREATE TABLE IF NOT EXISTS claims (
    repo            text NOT NULL,
    sha             text NOT NULL,
    node_id         text NOT NULL,
    claim_epoch     int  NOT NULL,
    claimed_at      timestamptz NOT NULL DEFAULT now(),
    lease_expires_at timestamptz NOT NULL,
    last_heartbeat  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repo, sha),
    FOREIGN KEY (repo, sha) REFERENCES work(repo, sha)
);

CREATE TABLE IF NOT EXISTS results (
    id          bigserial PRIMARY KEY,
    repo        text NOT NULL,
    sha         text NOT NULL,
    ref_label   text,
    node_id     text,
    claim_epoch int,
    verdict     text,
    failure_set jsonb NOT NULL DEFAULT '[]'::jsonb,  -- sorted test IDs, full set
    counts      jsonb NOT NULL DEFAULT '{}'::jsonb,  -- per-suite counts
    report_md   text,
    kind        text NOT NULL CHECK (kind IN ('run','docs-skip','verification','shadow','historical')),
    finished_at timestamptz NOT NULL DEFAULT now(),
    posted_at   timestamptz,
    posted_by   text
);
CREATE INDEX IF NOT EXISTS results_work_idx ON results(repo, sha);

CREATE TABLE IF NOT EXISTS nodes (
    node_id         text PRIMARY KEY,
    class           text NOT NULL CHECK (class IN ('house','outside')),
    arch            text,
    os              text,
    cpus            int,
    memory_mb       int,
    suite_profile   jsonb NOT NULL DEFAULT '{}'::jsonb,
    budget_calls_hr int  NOT NULL DEFAULT 0,
    enrolled_at     timestamptz NOT NULL DEFAULT now(),
    enrolled_by     text NOT NULL,
    status          text NOT NULL DEFAULT 'enrolled'
                    CHECK (status IN ('enrolled','advisory','trusted','suspended','retired')),
    capability      jsonb,
    last_seen       timestamptz,
    trust           jsonb NOT NULL DEFAULT '{}'::jsonb,
    key_pointer     text,  -- HoloKey entry name; NEVER a value. NULL until mint.
    store_role      text   -- per-node Postgres role name; issued at mint. NULL until then.
);

CREATE TABLE IF NOT EXISTS agreements (
    id            bigserial PRIMARY KEY,
    repo          text NOT NULL,
    sha           text NOT NULL,
    ref_label     text,
    node_a        text NOT NULL,
    node_b        text NOT NULL,
    failure_set_a jsonb NOT NULL DEFAULT '[]'::jsonb,
    failure_set_b jsonb NOT NULL DEFAULT '[]'::jsonb,
    verdict_a     text,
    verdict_b     text,
    agree         boolean NOT NULL,
    kind          text NOT NULL CHECK (kind IN ('promotion-pair','plant','shadow-pair')),
    at            timestamptz NOT NULL DEFAULT now()
);

-- Singleton leases + the pause row (design §1, §4). Pause is the row
-- name='pause' whose payload is {paused, reason, release, set_by, set_at};
-- ANY payload that does not parse as paused=false reads as STANDING.
CREATE TABLE IF NOT EXISTS roles (
    name             text PRIMARY KEY,
    holder           text,
    claim_epoch      int NOT NULL DEFAULT 0,
    lease_expires_at timestamptz,
    payload          jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id      bigserial PRIMARY KEY,
    at      timestamptz NOT NULL DEFAULT now(),
    kind    text NOT NULL,
    node_id text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb
);

-- Baseline custody (design §12.4, as ruled by the operator): the
-- store's copy is
-- what nodes grade against; a change takes TWO recorded acts in events
-- (operator + non-author confirmation) carrying old and new hashes.
CREATE TABLE IF NOT EXISTS baselines (
    repo         text PRIMARY KEY,
    content      jsonb NOT NULL,
    content_hash text NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    updated_by   text NOT NULL
);

COMMIT;
