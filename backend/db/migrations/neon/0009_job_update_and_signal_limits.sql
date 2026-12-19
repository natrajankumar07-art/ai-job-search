-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).
-- Applied instead of the original only by `migrate.py --profile neon`, by a migration
-- role without superuser (Neon's neondb_owner).
--
-- N-4  NOT REPRODUCED. Revoking EXECUTE on pg_terminate_backend and pg_cancel_backend
--      from PUBLIC needs a superuser; for any other role the REVOKE is a silent no-op.
--      A runtime login can therefore still cancel or end other backends of the same
--      login. Known limitation, documented in README.md: availability only, it exposes
--      no data, and it needs SQL execution as a runtime login in the first place.
-- N-5  Kept, identical: only the transaction of the worker holding a job may update that
--      job, enforced by a restrictive row-level policy.

-- neon: temporary membership and CREATE for the ownership change; revoked below.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;

-- True only inside the transaction whose consumed worker capability is for p_job. The
-- tenant_isolation policy still applies and checks that the capability is live.
CREATE FUNCTION app_holds_job(p_job uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT EXISTS (SELECT 1 FROM public.auth_tenant_contexts c
                    WHERE c.bound_xid = pg_current_xact_id_if_assigned()
                      AND c.bound_pid = pg_backend_pid()
                      AND c.consumed_at IS NOT NULL
                      AND c.job_id = p_job)
$$;
ALTER FUNCTION app_holds_job(uuid) OWNER TO jobsearch_auth_owner;
REVOKE ALL ON FUNCTION app_holds_job(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_holds_job(uuid) TO jobsearch_app;

CREATE POLICY job_update_needs_lease ON background_jobs AS RESTRICTIVE FOR UPDATE TO jobsearch_app
    USING (app_holds_job(id)) WITH CHECK (app_holds_job(id));

REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;

-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;

-- Fail the migration unless the result is exactly as intended.
DO $$
DECLARE bad text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_policy
                    WHERE polrelid = 'background_jobs'::regclass AND polname = 'job_update_needs_lease'
                      AND NOT polpermissive AND polcmd = 'w') THEN
        RAISE EXCEPTION 'background_jobs is missing its restrictive update policy';
    END IF;
    IF (SELECT proowner FROM pg_proc WHERE oid = 'app_holds_job(uuid)'::regprocedure) <> 'jobsearch_auth_owner'::regrole THEN
        RAISE EXCEPTION 'app_holds_job must be owned by jobsearch_auth_owner';
    END IF;
    SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
      FROM pg_catalog.pg_proc p, aclexplode(p.proacl) a
     WHERE p.oid = 'app_holds_job(uuid)'::regprocedure
       AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner
       AND a.grantee <> 'jobsearch_app'::regrole;
    IF bad IS NOT NULL OR NOT has_function_privilege('jobsearch_app', 'app_holds_job(uuid)', 'EXECUTE') THEN
        RAISE EXCEPTION 'app_holds_job has unexpected grantees: %', coalesce(bad, 'jobsearch_app is missing');
    END IF;
    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
END $$;
