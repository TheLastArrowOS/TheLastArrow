-- TheLastArrow OS: Postgres schema (contracts v1.0.0)
-- Target: PostgreSQL 15+ (Supabase). Requires the pgvector extension.
-- NOTE: enum values and the transition seed below are checked against
-- thelastarrow/enums.py and thelastarrow/state_machine.py by tests/test_foundation.py.

CREATE EXTENSION IF NOT EXISTS vector;

-- ───────────────────────── Enums ─────────────────────────

CREATE TYPE run_status AS ENUM (
  'CREATED', 'RESEARCH', 'DEEP_RESEARCH', 'PRODUCTION', 'GROWTH', 'GUARDIAN',
  'AWAITING_HUMAN', 'REVISION_REQUESTED', 'APPROVED', 'PUBLISHED', 'ANALYZED',
  'REJECTED', 'FAILED', 'ESCALATED'
);
CREATE TYPE step_status AS ENUM ('RUNNING', 'SUCCEEDED', 'INVALID_OUTPUT', 'ERROR');
CREATE TYPE claim_status AS ENUM ('verified', 'single_source', 'disputed', 'unverified');
CREATE TYPE guardian_status AS ENUM ('pass', 'fail');
CREATE TYPE approval_decision AS ENUM ('approve', 'request_revision', 'reject');
CREATE TYPE level AS ENUM ('low', 'medium', 'high');
CREATE TYPE asset_kind AS ENUM ('stock_footage', 'music', 'image', 'font', 'sfx', 'other');
CREATE TYPE memory_kind AS ENUM (
  'published_topic', 'title_pattern', 'thumbnail_winner',
  'audience_interest', 'competitor_upload', 'seasonal_trend'
);

-- ───────────────────────── Helpers ─────────────────────────

CREATE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END $$;

-- ───────────────────────── Prompt registry ─────────────────────────

CREATE TABLE prompt_versions (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  agent          text NOT NULL CHECK (agent IN ('ceo', 'research', 'production', 'growth', 'guardian')),
  version        text NOT NULL,
  content        text NOT NULL,
  content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
  git_commit     text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (agent, version)
);

-- ───────────────────────── Topics ─────────────────────────

CREATE TABLE topics (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  scan_id            uuid NOT NULL,                  -- groups the ideas from one scan
  rank               integer NOT NULL CHECK (rank >= 1),
  title              text NOT NULL,
  summary            text NOT NULL,
  recommended_angle  text NOT NULL,
  virality_heuristic smallint NOT NULL CHECK (virality_heuristic BETWEEN 0 AND 100),
  evergreen_score    smallint NOT NULL CHECK (evergreen_score BETWEEN 0 AND 100),
  search_demand      level NOT NULL,
  competition        level NOT NULL,
  risk_level         level NOT NULL,
  lead_urls          text[] NOT NULL,
  status             text NOT NULL DEFAULT 'candidate'
                     CHECK (status IN ('candidate', 'selected', 'rejected', 'published')),
  payload            jsonb NOT NULL,
  schema_version     text NOT NULL,
  created_at         timestamptz NOT NULL DEFAULT now(),
  selected_at        timestamptz,
  UNIQUE (scan_id, rank)
);
CREATE INDEX topics_status_idx ON topics (status, created_at DESC);

-- ───────────────────────── Runs ─────────────────────────

CREATE TABLE runs (
  id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  idempotency_key     text NOT NULL UNIQUE,          -- e.g. 'scan:2026-12-13T06' so a retried cron can't double-create
  topic_id            uuid REFERENCES topics (id),
  status              run_status NOT NULL DEFAULT 'CREATED',
  version             integer NOT NULL DEFAULT 1,    -- optimistic lock; bump on every transition
  guardian_loops      smallint NOT NULL DEFAULT 0 CHECK (guardian_loops BETWEEN 0 AND 2),  -- = MAX_GUARDIAN_LOOPS
  schema_version      text NOT NULL,
  brand_guide_version text NOT NULL,
  budget_usd          numeric(10, 4) NOT NULL,       -- per-run ceiling; set explicitly for every run
  cost_usd            numeric(10, 4) NOT NULL DEFAULT 0,  -- maintained from run_steps
  last_error          text,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX runs_status_idx ON runs (status);
CREATE TRIGGER runs_touch BEFORE UPDATE ON runs FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- ───────────────────────── Audit trail: one row per agent call ─────────────────────────

CREATE TABLE run_steps (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id            uuid NOT NULL REFERENCES runs (id),
  step              run_status NOT NULL
                    CHECK (step IN ('RESEARCH', 'DEEP_RESEARCH', 'PRODUCTION', 'GROWTH', 'GUARDIAN')),
  -- attempt = (existing rows for this run+step) + 1, so it keeps increasing across Guardian loops.
  attempt           smallint NOT NULL CHECK (attempt >= 1),
  status            step_status NOT NULL DEFAULT 'RUNNING',
  model             text NOT NULL,
  prompt_version_id uuid REFERENCES prompt_versions (id),
  schema_version    text NOT NULL,
  input             jsonb NOT NULL,
  output            jsonb,
  error             text,
  tokens_in         integer,
  tokens_out        integer,
  cost_usd          numeric(10, 6) NOT NULL DEFAULT 0,
  latency_ms        integer,
  started_at        timestamptz NOT NULL DEFAULT now(),
  finished_at       timestamptz,
  UNIQUE (run_id, step, attempt)
);
CREATE INDEX run_steps_run_idx ON run_steps (run_id, started_at);

-- Keep runs.cost_usd equal to the sum of all attempts (failed attempts cost money too).
CREATE FUNCTION roll_up_run_cost() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE runs
     SET cost_usd = (SELECT COALESCE(SUM(cost_usd), 0) FROM run_steps WHERE run_id = NEW.run_id)
   WHERE id = NEW.run_id;
  RETURN NULL;
END $$;
CREATE TRIGGER run_steps_cost AFTER INSERT OR UPDATE OF cost_usd ON run_steps
  FOR EACH ROW EXECUTE FUNCTION roll_up_run_cost();

-- ───────────────────────── Claim ledger ─────────────────────────

CREATE TABLE claim_ledger (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id           uuid NOT NULL REFERENCES runs (id),
  step_id          uuid REFERENCES run_steps (id),
  claim_id         text NOT NULL CHECK (claim_id ~ '^C[0-9]{3,}$'),
  statement        text NOT NULL,
  value            double precision,
  unit             text,
  as_of            text,
  contested        boolean NOT NULL DEFAULT false,
  sources_disagree boolean NOT NULL DEFAULT false,
  status           claim_status NOT NULL,            -- derived in code, never taken from the LLM
  schema_version   text NOT NULL,
  superseded_at    timestamptz,                      -- set when a re-run of DEEP_RESEARCH replaces it
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, claim_id),
  CHECK (value IS NULL OR unit IS NOT NULL)
);

CREATE TABLE claim_sources (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  claim_pk     uuid NOT NULL REFERENCES claim_ledger (id),
  url          text NOT NULL,
  domain       text NOT NULL,
  tier         smallint NOT NULL CHECK (tier BETWEEN 1 AND 3),
  retrieved_at timestamptz NOT NULL,
  snippet      text NOT NULL CHECK (char_length(snippet) <= 600),
  content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),  -- sha256 of the page text used
  UNIQUE (claim_pk, url)
);
CREATE INDEX claim_sources_domain_idx ON claim_sources (domain);

-- ───────────────────────── Script + package ─────────────────────────

CREATE TABLE scripts (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id         uuid NOT NULL REFERENCES runs (id),
  step_id        uuid REFERENCES run_steps (id),
  revision       integer NOT NULL CHECK (revision >= 1),
  payload        jsonb NOT NULL,
  claim_ids      text[] NOT NULL,                    -- denormalised from payload for lookups
  schema_version text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, revision)
);
CREATE INDEX scripts_claims_idx ON scripts USING gin (claim_ids);

CREATE TABLE publish_packages (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id           uuid NOT NULL REFERENCES runs (id),
  step_id          uuid REFERENCES run_steps (id),
  script_id        uuid NOT NULL REFERENCES scripts (id),
  revision         integer NOT NULL CHECK (revision >= 1),
  payload          jsonb NOT NULL,
  schema_version   text NOT NULL,
  youtube_video_id text UNIQUE,
  published_at     timestamptz,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, revision)
);

-- ───────────────────────── Brand Guardian + approvals ─────────────────────────

CREATE TABLE brand_reviews (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id         uuid NOT NULL REFERENCES runs (id),
  step_id        uuid REFERENCES run_steps (id),
  script_id      uuid NOT NULL REFERENCES scripts (id),
  package_id     uuid NOT NULL REFERENCES publish_packages (id),
  loop_number    smallint NOT NULL CHECK (loop_number >= 0),
  status         guardian_status NOT NULL,           -- derived in code from blocking issues
  reviewer_model text NOT NULL,
  report         jsonb NOT NULL,                     -- full GuardianReport
  schema_version text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX brand_reviews_package_idx ON brand_reviews (package_id, status);

CREATE TABLE approvals (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id      uuid NOT NULL REFERENCES runs (id),
  package_id  uuid NOT NULL REFERENCES publish_packages (id),
  decision    approval_decision NOT NULL,
  decided_by  text NOT NULL,
  notes       text NOT NULL DEFAULT '',
  revise_from text CHECK (revise_from IN ('DEEP_RESEARCH', 'PRODUCTION', 'GROWTH')),
  created_at  timestamptz NOT NULL DEFAULT now(),
  CHECK ((decision = 'request_revision') = (revise_from IS NOT NULL))
);

-- An approval is only valid for a package that has a passing Guardian review.
CREATE FUNCTION require_passing_review() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.decision = 'approve' AND NOT EXISTS (
    SELECT 1 FROM brand_reviews WHERE package_id = NEW.package_id AND status = 'pass'
  ) THEN
    RAISE EXCEPTION 'package % has no passing Guardian review; cannot approve', NEW.package_id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER approvals_require_review BEFORE INSERT ON approvals
  FOR EACH ROW EXECUTE FUNCTION require_passing_review();

-- ───────────────────────── Assets / licences ─────────────────────────

CREATE TABLE assets (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id               uuid REFERENCES runs (id),
  kind                 asset_kind NOT NULL,
  source               text NOT NULL,                -- vendor / site
  url                  text,
  license_type         text,                         -- NULL = unlicensed; Guardian flags it
  license_url          text,
  license_evidence     text,                         -- receipt id, screenshot path, etc.
  attribution_required boolean NOT NULL DEFAULT false,
  attribution_text     text,
  expires_at           timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now()
);

-- ───────────────────────── Analytics + memory ─────────────────────────

CREATE TABLE analytics (
  id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  youtube_video_id      text NOT NULL,
  snapshot_date         date NOT NULL,
  impressions           bigint NOT NULL CHECK (impressions >= 0),
  ctr                   double precision NOT NULL CHECK (ctr BETWEEN 0 AND 1),
  views                 bigint NOT NULL CHECK (views >= 0),
  watch_time_minutes    double precision NOT NULL CHECK (watch_time_minutes >= 0),
  avg_view_duration_sec double precision NOT NULL CHECK (avg_view_duration_sec >= 0),
  avg_view_pct          double precision NOT NULL CHECK (avg_view_pct BETWEEN 0 AND 100),
  rpm                   double precision,
  subs_gained           integer NOT NULL DEFAULT 0,
  returning_viewers     bigint,
  retention_curve       jsonb,
  created_at            timestamptz NOT NULL DEFAULT now(),
  UNIQUE (youtube_video_id, snapshot_date)
);

-- Medians over the last 20 videos at least 7 days old (younger videos have immature CTR).
-- The approval card shows these as context. It never shows invented predictions.
CREATE VIEW channel_baseline AS
WITH latest AS (
  SELECT DISTINCT ON (a.youtube_video_id) a.*, p.published_at
    FROM analytics a
    JOIN publish_packages p ON p.youtube_video_id = a.youtube_video_id
   WHERE p.published_at < now() - interval '7 days'
   ORDER BY a.youtube_video_id, a.snapshot_date DESC
), recent AS (
  SELECT * FROM latest ORDER BY published_at DESC LIMIT 20
)
SELECT count(*)                                                       AS n_videos,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY ctr)               AS median_ctr,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY avg_view_duration_sec) AS median_avd_sec
  FROM recent;

CREATE TABLE memory_items (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind           memory_kind NOT NULL,
  run_id         uuid REFERENCES runs (id),
  text           text NOT NULL,
  metadata       jsonb NOT NULL DEFAULT '{}'::jsonb,
  embedding      vector(1536),                       -- set to your embedding model's dimension
  schema_version text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX memory_kind_idx ON memory_items (kind, created_at DESC);
CREATE INDEX memory_embedding_idx ON memory_items USING hnsw (embedding vector_cosine_ops);

-- ───────────────────────── State machine, enforced in the database ─────────────────────────
-- Explicit edges only. Any non-terminal state -> FAILED / ESCALATED is handled in the trigger.

CREATE TABLE run_transitions (
  from_status run_status NOT NULL,
  to_status   run_status NOT NULL,
  PRIMARY KEY (from_status, to_status)
);

-- BEGIN run_transitions seed
INSERT INTO run_transitions (from_status, to_status) VALUES
  ('CREATED', 'RESEARCH'),
  ('RESEARCH', 'DEEP_RESEARCH'),
  ('DEEP_RESEARCH', 'PRODUCTION'),
  ('PRODUCTION', 'GROWTH'),
  ('GROWTH', 'GUARDIAN'),
  ('GUARDIAN', 'AWAITING_HUMAN'),
  ('GUARDIAN', 'DEEP_RESEARCH'),
  ('GUARDIAN', 'PRODUCTION'),
  ('GUARDIAN', 'GROWTH'),
  ('AWAITING_HUMAN', 'APPROVED'),
  ('AWAITING_HUMAN', 'REVISION_REQUESTED'),
  ('AWAITING_HUMAN', 'REJECTED'),
  ('REVISION_REQUESTED', 'DEEP_RESEARCH'),
  ('REVISION_REQUESTED', 'PRODUCTION'),
  ('REVISION_REQUESTED', 'GROWTH'),
  ('APPROVED', 'PUBLISHED'),
  ('PUBLISHED', 'ANALYZED'),
  ('ESCALATED', 'RESEARCH'),
  ('ESCALATED', 'DEEP_RESEARCH'),
  ('ESCALATED', 'PRODUCTION'),
  ('ESCALATED', 'GROWTH'),
  ('ESCALATED', 'GUARDIAN');
-- END run_transitions seed

CREATE FUNCTION enforce_run_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = OLD.status THEN
    RETURN NEW;
  END IF;
  IF OLD.status IN ('ANALYZED', 'REJECTED', 'FAILED') THEN
    RAISE EXCEPTION 'run % is terminal (%)', OLD.id, OLD.status;
  END IF;
  IF NEW.status IN ('FAILED', 'ESCALATED') THEN
    RETURN NEW;
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM run_transitions WHERE from_status = OLD.status AND to_status = NEW.status
  ) THEN
    RAISE EXCEPTION 'illegal run transition % -> %', OLD.status, NEW.status;
  END IF;
  -- The human gate: nothing is APPROVED without an approval of the LATEST package revision
  -- (so a stale approval can't carry over after a re-run). approvals_require_review already
  -- guarantees that package has a passing Guardian review.
  IF NEW.status = 'APPROVED' AND NOT EXISTS (
    SELECT 1 FROM approvals a
     WHERE a.run_id = NEW.id
       AND a.decision = 'approve'
       AND a.package_id = (
         SELECT id FROM publish_packages WHERE run_id = NEW.id ORDER BY revision DESC LIMIT 1
       )
  ) THEN
    RAISE EXCEPTION 'run % has no approval for its latest package', NEW.id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER runs_enforce_transition BEFORE UPDATE OF status ON runs
  FOR EACH ROW EXECUTE FUNCTION enforce_run_transition();

-- The one way application code moves a run. Mirrors state_machine.apply_transition():
--   * optimistic lock on version (SQLSTATE 40001 on a stale read, so callers can reload + retry)
--   * leaving ESCALATED resets guardian_loops (a human intervened)
--   * Guardian -> DEEP_RESEARCH / PRODUCTION / GROWTH consumes one loop (the CHECK caps it at 2)
CREATE FUNCTION transition_run(
  p_run_id uuid, p_expected_version integer, p_to run_status, p_error text DEFAULT NULL
) RETURNS runs LANGUAGE plpgsql AS $$
DECLARE r runs;
BEGIN
  UPDATE runs
     SET status         = p_to,
         version        = version + 1,
         last_error     = p_error,
         guardian_loops = CASE
           WHEN status = 'ESCALATED' THEN 0
           WHEN status = 'GUARDIAN' AND p_to IN ('DEEP_RESEARCH', 'PRODUCTION', 'GROWTH')
             THEN guardian_loops + 1
           ELSE guardian_loops
         END
   WHERE id = p_run_id AND version = p_expected_version
   RETURNING * INTO r;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'run % missing or version changed (expected %)', p_run_id, p_expected_version
      USING ERRCODE = '40001';
  END IF;
  RETURN r;
END $$;

-- ───────────────────────── Row-level security ─────────────────────────
-- Supabase exposes `public` through PostgREST. Lock everything down; the backend
-- uses the service role, which bypasses RLS. Add explicit policies only if the
-- Next.js dashboard reads tables directly with a user JWT.
DO $$
DECLARE t text;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
  END LOOP;
END $$;
