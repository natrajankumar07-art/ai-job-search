-- Runtime-login hardening found in the third adversarial review. Forward-only.
--
-- N-1  psycopg2 interpolates parameters into the SQL text, and pg_stat_activity.query
--      is visible to every backend of the same login. All API and worker tenant
--      transactions share jobsearch_app_login, so any one of its connections could read
--      the personal data other tenants were writing. track_activities is switched off
--      for every runtime login. It is a superuser-only setting, so a login can neither
--      switch it back on in its session nor reset its own role default. pg_stat_activity
--      still lists the backend, its login and its database, which is all the tenant
--      capability issuer checks.
-- N-2  A login may ALTER ROLE its own role-level defaults (default_transaction_read_only,
--      statement_timeout, search_path, ...): a persistent outage that survives restarts.
--      PostgreSQL cannot forbid that, so it is detected: this migration refuses to run
--      while such defaults exist, and backend/app/db.py fails closed on every connection
--      whose login has any role-level default except track_activities=off, or whose
--      session was started under one. A login changing its own password cannot be
--      prevented in SQL either: production must authenticate runtime logins by
--      certificate or IAM (backend/README.md).
-- N-3  Advisory locks are database-wide and unauthenticated: any login could take another
--      tenant's audit-chain, budget or idempotency key and stall that tenant's writes and
--      every worker behind it. EXECUTE on every pg_catalog advisory-lock function is
--      revoked from PUBLIC. Tenant code takes its locks through app_tenant_lock(), which
--      locks only keys of the caller's current tenant and gives up after lock_timeout.
--
-- Stop the API and the worker before applying it: code from before this migration still
-- calls pg_advisory_xact_lock directly and is refused afterwards. Requires a superuser.

DO $$
BEGIN
    IF current_setting('is_superuser') <> 'on' THEN
        RAISE EXCEPTION 'migration 0008 must run as a superuser (track_activities is superuser-only)';
    END IF;
END $$;

-- N-2: refuse to run over role-level defaults that a runtime login may have set itself.
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT g.rolname, s.setconfig
               FROM pg_catalog.pg_db_role_setting s
               JOIN pg_catalog.pg_roles g ON g.oid = s.setrole
              WHERE g.rolname IN ('jobsearch_app_login', 'jobsearch_auth_login', 'jobsearch_worker_login')
                AND s.setdatabase IN (0, (SELECT d.oid FROM pg_catalog.pg_database d
                                           WHERE d.datname = current_database()))
    LOOP
        IF r.setconfig <> ARRAY['track_activities=off'] THEN
            RAISE EXCEPTION 'role % has unexpected role settings %: review them, then ALTER ROLE % RESET ...',
                r.rolname, r.setconfig, r.rolname;
        END IF;
    END LOOP;
END $$;

-- N-1: no runtime login exposes its SQL text, and with it tenant data, to the others.
ALTER ROLE jobsearch_app_login SET track_activities = off;
ALTER ROLE jobsearch_auth_login SET track_activities = off;
ALTER ROLE jobsearch_worker_login SET track_activities = off;

-- N-3: no runtime role may take an advisory lock directly.
DO $$
DECLARE f regprocedure;
BEGIN
    FOR f IN SELECT p.oid::regprocedure FROM pg_catalog.pg_proc p
              WHERE p.pronamespace = 'pg_catalog'::regnamespace
                AND p.proname LIKE 'pg\_%advisory\_%' ESCAPE '\'
    LOOP
        EXECUTE format('REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC', f);
    END LOOP;
END $$;
-- auth_rate_limit (0004) and app_tenant_lock run as jobsearch_auth_owner.
GRANT EXECUTE ON FUNCTION pg_catalog.pg_advisory_xact_lock(bigint) TO jobsearch_auth_owner;

CREATE FUNCTION app_tenant_lock(p_scope text, p_key text DEFAULT NULL) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET lock_timeout = '5s'
AS $$
DECLARE org uuid := app_current_org();
BEGIN
    IF org IS NULL THEN
        RAISE EXCEPTION 'tenant context required' USING ERRCODE = '42501';
    END IF;
    IF p_scope NOT IN ('audit', 'budget', 'evaluate') OR (p_scope = 'evaluate') <> (p_key IS NOT NULL) THEN
        RAISE EXCEPTION 'unknown tenant lock %', p_scope USING ERRCODE = '22023';
    END IF;
    -- The same key strings the application used before 0008.
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(p_scope || ':' || org::text || coalesce(':' || p_key, ''), 0));
END $$;
ALTER FUNCTION app_tenant_lock(text, text) OWNER TO jobsearch_auth_owner;
REVOKE ALL ON FUNCTION app_tenant_lock(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_tenant_lock(text, text) TO jobsearch_app;

-- Fail the migration unless the result is exactly as intended.
DO $$
DECLARE
    login text;
    bad text;
BEGIN
    FOREACH login IN ARRAY ARRAY['jobsearch_app_login', 'jobsearch_auth_login', 'jobsearch_worker_login'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_db_role_setting s
                        WHERE s.setrole = login::regrole AND s.setdatabase = 0
                          AND s.setconfig = ARRAY['track_activities=off']) THEN
            RAISE EXCEPTION 'role % must have exactly track_activities=off', login;
        END IF;
    END LOOP;
    SELECT string_agg(format('%s:%s', r.rolname, p.oid::regprocedure), ', ') INTO bad
      FROM pg_catalog.pg_proc p
     CROSS JOIN pg_catalog.pg_roles r
     WHERE p.pronamespace = 'pg_catalog'::regnamespace
       AND p.proname LIKE 'pg\_%advisory\_%' ESCAPE '\'
       AND r.rolname IN ('jobsearch_app', 'jobsearch_app_login', 'jobsearch_auth_login', 'jobsearch_worker_login')
       AND has_function_privilege(r.oid, p.oid, 'EXECUTE');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'runtime roles can still take advisory locks: %', bad;
    END IF;
    SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
      FROM pg_catalog.pg_proc p, aclexplode(p.proacl) a
     WHERE p.oid = 'app_tenant_lock(text,text)'::regprocedure
       AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner
       AND a.grantee <> 'jobsearch_app'::regrole;
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'app_tenant_lock has unexpected grantees: %', bad;
    END IF;
END $$;
