-- Remaining low-severity findings of the third adversarial review. Forward-only.
--
-- N-4  Any login may signal other backends of the same login, so one compromised API or
--      worker connection could keep disconnecting the rest. EXECUTE on
--      pg_terminate_backend and pg_cancel_backend is revoked from PUBLIC. The revoke
--      holds in this database only: keep the runtime logins out of every other database
--      of the cluster (pg_hba.conf or REVOKE CONNECT; see backend/README.md).
-- N-5  A user transaction could change the status or lease columns of its own tenant's
--      jobs. Only the transaction of the worker holding a job may now update that job,
--      enforced by a restrictive row-level policy.
--
-- Requires a superuser, like 0008.

DO $$
DECLARE f regprocedure;
BEGIN
    IF current_setting('is_superuser') <> 'on' THEN
        RAISE EXCEPTION 'migration 0009 must run as a superuser (it revokes built-in function grants)';
    END IF;
    FOR f IN SELECT p.oid::regprocedure FROM pg_catalog.pg_proc p
              WHERE p.pronamespace = 'pg_catalog'::regnamespace
                AND p.proname IN ('pg_terminate_backend', 'pg_cancel_backend')
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);
    END LOOP;
END $$;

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

-- Fail the migration unless the result is exactly as intended.
DO $$
DECLARE bad text;
BEGIN
    SELECT string_agg(format('%s:%s', r.rolname, p.oid::regprocedure), ', ') INTO bad
      FROM pg_catalog.pg_proc p
     CROSS JOIN pg_catalog.pg_roles r
     WHERE p.pronamespace = 'pg_catalog'::regnamespace
       AND p.proname IN ('pg_terminate_backend', 'pg_cancel_backend')
       AND r.rolname IN ('jobsearch_app', 'jobsearch_app_login', 'jobsearch_auth_login',
                         'jobsearch_worker_login', 'jobsearch_auth_owner')
       AND has_function_privilege(r.oid, p.oid, 'EXECUTE');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'runtime roles can still signal other backends: %', bad;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_policy
                    WHERE polrelid = 'background_jobs'::regclass AND polname = 'job_update_needs_lease'
                      AND NOT polpermissive AND polcmd = 'w') THEN
        RAISE EXCEPTION 'background_jobs is missing its restrictive update policy';
    END IF;
END $$;
