-- Phase 2.3 core schema. PostgreSQL 13+ (gen_random_uuid is built in).
--
-- Tenancy: every tenant-owned table carries org_id NOT NULL and UNIQUE (org_id, id);
-- child tables reference (org_id, parent_id), so a row can never point at another
-- organization's row. Row-level security is added in 0002.
--
-- Separation: organizations hold organization data only. Candidate personal data
-- lives in candidate_profiles (and resume metadata in resumes), owned by an org.
-- Resume contents are never stored in the database: resumes hold metadata and an
-- opaque storage key only.

CREATE TABLE users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL,
    display_name  text,
    status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_email_key ON users (lower(email));

CREATE TABLE organizations (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                    text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    status                  text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    monthly_ai_budget_usd   numeric(12, 6) NOT NULL DEFAULT 10 CHECK (monthly_ai_budget_usd >= 0),
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE organization_members (
    org_id      uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    user_id     uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    role        text NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, user_id)
);
CREATE INDEX organization_members_user_idx ON organization_members (user_id);

CREATE TABLE candidate_profiles (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id        uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    display_name  text NOT NULL CHECK (length(display_name) BETWEEN 1 AND 200),
    -- The profile fields evaluate_fit reads. `json`, not `jsonb`, so the document is
    -- returned exactly as submitted (key order included): the AI request fingerprint
    -- depends on it.
    data          json NOT NULL,
    is_synthetic  boolean NOT NULL DEFAULT false,
    created_by    uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id)
);
CREATE INDEX candidate_profiles_org_idx ON candidate_profiles (org_id, created_at DESC);

CREATE TABLE resumes (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id        uuid NOT NULL,
    profile_id    uuid NOT NULL,
    filename      text NOT NULL CHECK (length(filename) BETWEEN 1 AND 255),
    media_type    text NOT NULL CHECK (media_type IN ('application/pdf', 'text/plain', 'text/markdown',
                    'application/x-tex', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')),
    byte_size     bigint NOT NULL CHECK (byte_size > 0 AND byte_size <= 10485760),
    sha256        text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    storage_key   text NOT NULL,  -- opaque object-storage key; contents are never in the database
    status        text NOT NULL DEFAULT 'uploaded' CHECK (status IN ('uploaded', 'processing', 'processed', 'failed')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    UNIQUE (org_id, profile_id, sha256),
    FOREIGN KEY (org_id, profile_id) REFERENCES candidate_profiles (org_id, id) ON DELETE CASCADE
);

CREATE TABLE job_sources (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    kind        text NOT NULL CHECK (kind IN ('manual', 'portal', 'feed', 'email')),
    name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    base_url    text CHECK (base_url IS NULL OR base_url ~ '^https?://'),
    enabled     boolean NOT NULL DEFAULT true,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    UNIQUE (org_id, kind, name)
);

CREATE TABLE job_postings (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id              uuid NOT NULL,
    source_id           uuid,
    title               text NOT NULL CHECK (length(title) BETWEEN 1 AND 300),
    company             text NOT NULL CHECK (length(company) BETWEEN 1 AND 300),
    location            text,
    url                 text CHECK (url IS NULL OR url ~ '^https?://'),
    cleaned_text        text NOT NULL,   -- posting_guard output; untrusted third-party data
    content_sha256      text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    guard_verdict       text NOT NULL,
    guard_needs_review  boolean NOT NULL,
    guard_findings      jsonb NOT NULL DEFAULT '{}'::jsonb,
    status              text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'archived')),
    created_by          uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    UNIQUE (org_id, content_sha256),
    FOREIGN KEY (org_id, source_id) REFERENCES job_sources (org_id, id)
);
CREATE INDEX job_postings_org_idx ON job_postings (org_id, created_at DESC);

CREATE TABLE background_jobs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id           uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    kind             text NOT NULL CHECK (kind IN ('evaluate_fit', 'ingest_posting', 'process_resume',
                                                   'update_application_status')),
    status           text NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'dead', 'cancelled')),
    payload          jsonb NOT NULL DEFAULT '{}'::jsonb,
    idempotency_key  text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 200),
    attempts         integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts     integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    run_after        timestamptz NOT NULL DEFAULT now(),
    locked_until     timestamptz,
    locked_by        text,
    last_error       jsonb,
    result           jsonb,
    created_by       uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz,
    UNIQUE (org_id, id),
    UNIQUE (org_id, kind, idempotency_key)
);
CREATE INDEX background_jobs_ready_idx ON background_jobs (run_after) WHERE status = 'queued';
CREATE INDEX background_jobs_lease_idx ON background_jobs (locked_until) WHERE status = 'running';

CREATE TABLE job_evaluations (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id            uuid NOT NULL,
    profile_id        uuid NOT NULL,
    posting_id        uuid NOT NULL,
    job_id            uuid,
    status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'completed', 'failed', 'held')),
    prompt_version    text,
    requested_model   text,
    served_by         text,
    fallback_used     boolean,
    scored            boolean,
    overall           integer CHECK (overall IS NULL OR overall BETWEEN 0 AND 100),
    band              text,
    gates             jsonb,
    scores            jsonb,
    result            jsonb,          -- FitEvaluation.to_dict(): model output, no request content
    request_sha256    text,
    request_id        text,
    error             jsonb,          -- redacted diagnostics only
    allow_flagged     boolean NOT NULL DEFAULT false,
    created_by        uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    completed_at      timestamptz,
    UNIQUE (org_id, id),
    FOREIGN KEY (org_id, profile_id) REFERENCES candidate_profiles (org_id, id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, posting_id) REFERENCES job_postings (org_id, id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, job_id) REFERENCES background_jobs (org_id, id)
);
CREATE INDEX job_evaluations_posting_idx ON job_evaluations (org_id, posting_id, created_at DESC);

CREATE TABLE applications (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      uuid NOT NULL,
    profile_id  uuid NOT NULL,
    posting_id  uuid NOT NULL,
    -- The tracker vocabulary from /outcome. Recording a status never submits anything.
    status      text NOT NULL DEFAULT 'drafted' CHECK (status IN ('drafted', 'applied', 'interview', 'offer',
                    'hired', 'rejected', 'no_response', 'offer_declined', 'withdrawn')),
    created_by  uuid REFERENCES users (id) ON DELETE SET NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    UNIQUE (org_id, profile_id, posting_id),
    FOREIGN KEY (org_id, profile_id) REFERENCES candidate_profiles (org_id, id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, posting_id) REFERENCES job_postings (org_id, id) ON DELETE CASCADE
);
CREATE INDEX applications_org_idx ON applications (org_id, updated_at DESC);

CREATE TABLE application_events (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id          uuid NOT NULL,
    application_id  uuid NOT NULL,
    event_type      text NOT NULL CHECK (event_type IN ('created', 'status_change', 'note')),
    from_status     text,
    to_status       text,
    note            text CHECK (note IS NULL OR length(note) <= 2000),
    actor_user_id   uuid REFERENCES users (id) ON DELETE SET NULL,
    occurred_at     timestamptz NOT NULL DEFAULT now(),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, id),
    FOREIGN KEY (org_id, application_id) REFERENCES applications (org_id, id) ON DELETE CASCADE
);
CREATE INDEX application_events_app_idx ON application_events (org_id, application_id, occurred_at);

CREATE TABLE audit_events (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id         uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    seq            bigint NOT NULL CHECK (seq > 0),
    action         text NOT NULL CHECK (action ~ '^[a-z_]+\.[a-z_]+$'),
    actor_user_id  uuid,
    actor_kind     text NOT NULL CHECK (actor_kind IN ('user', 'worker', 'system')),
    target_type    text,
    target_id      uuid,
    details        jsonb NOT NULL DEFAULT '{}'::jsonb,  -- ids, counts, verdicts only
    prev_hash      text NOT NULL CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
    hash           text NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$'),
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (org_id, seq)
);

-- The audit log is append-only for everyone: no update, no delete.
CREATE FUNCTION audit_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only (% refused)', TG_OP;
END $$;
CREATE TRIGGER audit_events_no_update BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_append_only();

CREATE TABLE usage_records (
    id                     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                 uuid NOT NULL,
    evaluation_id          uuid,
    job_id                 uuid,
    kind                   text NOT NULL DEFAULT 'ai_call' CHECK (kind IN ('ai_call')),
    -- confirmed: the API reported the cost. reserved: billing unknown, worst case held
    -- until reconciled against the Anthropic Console. reconciled: was reserved, now
    -- confirmed_usd holds the figure the user confirmed.
    status                 text NOT NULL CHECK (status IN ('confirmed', 'reserved', 'reconciled')),
    model                  text,
    input_tokens           integer NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens          integer NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_creation_tokens  integer NOT NULL DEFAULT 0 CHECK (cache_creation_tokens >= 0),
    cache_read_tokens      integer NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    confirmed_usd          numeric(12, 6) NOT NULL DEFAULT 0 CHECK (confirmed_usd >= 0),
    reserved_usd           numeric(12, 6) NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0),
    reason                 text,
    request_id             text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    reconciled_at          timestamptz,
    UNIQUE (org_id, id),
    CHECK (status <> 'reserved' OR confirmed_usd = 0),
    CHECK (status = 'reserved' OR reserved_usd = 0),
    FOREIGN KEY (org_id, evaluation_id) REFERENCES job_evaluations (org_id, id),
    FOREIGN KEY (org_id, job_id) REFERENCES background_jobs (org_id, id)
);
CREATE INDEX usage_records_month_idx ON usage_records (org_id, created_at);
