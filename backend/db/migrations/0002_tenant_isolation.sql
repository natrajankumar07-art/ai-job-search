-- Tenant isolation below the application (docs/SAAS_ARCHITECTURE.md section 5).
--
-- The application and workers run as jobsearch_app: it owns no table, cannot bypass
-- row-level security, and sees only the rows of the organization set for the current
-- transaction (SET LOCAL app.org_id). With no organization set it sees nothing.
-- Every tenant table uses FORCE ROW LEVEL SECURITY, so the policies apply even to the
-- table owner (migrations and provisioning still run as the owner, which is how
-- organizations and memberships are created: the application role cannot).

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'jobsearch_app') THEN
        CREATE ROLE jobsearch_app NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    END IF;
END $$;

CREATE FUNCTION app_current_org() RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT NULLIF(current_setting('app.org_id', true), '')::uuid
$$;

GRANT USAGE ON SCHEMA public TO jobsearch_app;
GRANT EXECUTE ON FUNCTION app_current_org() TO jobsearch_app;

GRANT SELECT ON organizations, organization_members TO jobsearch_app;
GRANT SELECT, INSERT, UPDATE ON candidate_profiles, resumes, job_sources, job_postings,
    job_evaluations, applications, background_jobs TO jobsearch_app;
GRANT DELETE ON candidate_profiles, resumes TO jobsearch_app;
GRANT SELECT, INSERT ON application_events, audit_events TO jobsearch_app;
GRANT SELECT, INSERT, UPDATE ON usage_records TO jobsearch_app;
-- users: no direct access. Identity is resolved through app_membership().

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['organization_members', 'candidate_profiles', 'resumes', 'job_sources',
                             'job_postings', 'background_jobs', 'job_evaluations', 'applications',
                             'application_events', 'audit_events', 'usage_records']
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (org_id = app_current_org()) '
                       'WITH CHECK (org_id = app_current_org())', t);
    END LOOP;
END $$;

ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE organizations FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON organizations USING (id = app_current_org());

-- The owner (migrations, provisioning) works across organizations: it is exempt from
-- FORCE only through these explicit policies, never the application role.
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['organizations', 'organization_members', 'candidate_profiles', 'resumes',
                             'job_sources', 'job_postings', 'background_jobs', 'job_evaluations',
                             'applications', 'application_events', 'audit_events', 'usage_records']
    LOOP
        EXECUTE format('CREATE POLICY owner_all ON %I TO %I USING (true) WITH CHECK (true)', t, current_user);
    END LOOP;
END $$;

-- Membership check before a tenant is chosen: the role of an active user in an active
-- organization, or NULL. Reveals nothing else about either table.
CREATE FUNCTION app_membership(p_user uuid, p_org uuid) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT m.role
      FROM organization_members m
      JOIN users u ON u.id = m.user_id AND u.status = 'active'
      JOIN organizations o ON o.id = m.org_id AND o.status = 'active'
     WHERE m.user_id = p_user AND m.org_id = p_org
$$;
REVOKE ALL ON FUNCTION app_membership(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_membership(uuid, uuid) TO jobsearch_app;

-- Workers claim the next runnable job across organizations, then process it inside
-- that job's tenant. A job is runnable when queued and due, or running with an expired
-- lease (its worker died). A job whose lease expired on its last attempt goes to 'dead'
-- instead of running again. Returns only the job's id, organization and kind.
CREATE FUNCTION app_claim_job(p_worker text, p_lease_seconds integer, p_kinds text[])
    RETURNS TABLE (job_id uuid, org_id uuid, kind text, attempt integer, max_attempts integer)
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    j background_jobs%ROWTYPE;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease must be 1 to 3600 seconds';
    END IF;
    LOOP
        SELECT * INTO j FROM background_jobs b
         WHERE b.kind = ANY (p_kinds)
           AND ((b.status = 'queued' AND b.run_after <= now())
                OR (b.status = 'running' AND b.locked_until < now()))
         ORDER BY b.run_after, b.created_at
         FOR UPDATE SKIP LOCKED
         LIMIT 1;
        IF NOT FOUND THEN
            RETURN;
        END IF;
        IF j.attempts >= j.max_attempts THEN
            UPDATE background_jobs SET status = 'dead', locked_until = NULL, locked_by = NULL,
                   finished_at = now(), updated_at = now(),
                   last_error = jsonb_build_object('kind', 'lease_expired',
                                                   'message', 'worker lease expired on the last attempt')
             WHERE id = j.id;
            CONTINUE;
        END IF;
        UPDATE background_jobs SET status = 'running', attempts = j.attempts + 1,
               locked_until = now() + make_interval(secs => p_lease_seconds),
               locked_by = left(p_worker, 100), updated_at = now()
         WHERE id = j.id;
        job_id := j.id; org_id := j.org_id; kind := j.kind;
        attempt := j.attempts + 1; max_attempts := j.max_attempts;
        RETURN NEXT;
        RETURN;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION app_claim_job(text, integer, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_claim_job(text, integer, text[]) TO jobsearch_app;
