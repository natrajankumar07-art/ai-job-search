-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).
-- Applied instead of the original only by `migrate.py --profile neon`, by a migration
-- role without superuser (Neon's neondb_owner). It keeps the three findings of the
-- original, by other means where a superuser was required:
--
-- N-1  track_activities=off cannot be set: it is superuser-only, and Neon refuses it
--      (has_parameter_privilege('track_activities','SET') is false for neondb_owner).
--      Replaced in the application: backend/app/db.py uses psycopg 3 with server-side
--      parameter binding, so pg_stat_activity.query holds `$1` placeholders and never a
--      parameter value. The SQL text itself carries no tenant data. On this profile
--      backend/app/db.py expects no role-level default at all on a runtime login.
-- N-2  Kept: refuse to run while a runtime login has any role-level default, and fail
--      closed in backend/app/db.py on any connection whose login has one.
-- N-3  EXECUTE on the pg_catalog advisory-lock functions cannot be revoked from PUBLIC
--      without a superuser (the REVOKE is a silent no-op). Instead, nothing the
--      application waits on is an advisory lock any more, so an advisory lock taken by a
--      rogue login blocks no tenant: app_tenant_lock and auth_rate_limit take row locks
--      in tables owned by jobsearch_auth_owner that no runtime role can read or write,
--      and the migration runner locks schema_migrations. The final check refuses any
--      function outside pg_catalog that still calls an advisory-lock function.
--
-- Not reproduced (no equivalent without a superuser): 0009's revoke of
-- pg_cancel_backend/pg_terminate_backend. See README.md, "Known limitation".

-- N-2: refuse to run over role-level defaults that a runtime login may have set itself.
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT g.rolname, s.setconfig
               FROM pg_catalog.pg_db_role_setting s
               JOIN pg_catalog.pg_roles g ON g.oid = s.setrole
              WHERE g.rolname IN ('jobsearch_app_login', 'jobsearch_auth_login', 'jobsearch_worker_login')
    LOOP
        RAISE EXCEPTION 'role % has role-level settings %: review them, then ALTER ROLE % RESET ...',
            r.rolname, r.setconfig, r.rolname;
    END LOOP;
END $$;

-- neon: a migration role without superuser may create objects for, replace objects of and
-- re-own objects to jobsearch_auth_owner only while it is a member of that role. Granted
-- for this migration only and revoked below; the final check refuses to finish while it remains.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;

-- N-3: lock rows instead of advisory locks. One row per tenant lock key; the trusted lock
-- function is the only thing that touches it, always for the caller's current tenant.
CREATE TABLE tenant_locks (
    org_id uuid NOT NULL,
    scope text NOT NULL CHECK (scope IN ('audit', 'budget', 'evaluate')),
    lock_key text NOT NULL DEFAULT '' CHECK (length(lock_key) <= 400),
    locked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org_id, scope, lock_key)
);
ALTER TABLE tenant_locks OWNER TO jobsearch_auth_owner;
REVOKE ALL ON tenant_locks FROM PUBLIC;

-- One row per login rate-limit bucket, locked while the bucket is counted.
CREATE TABLE auth_rate_limit_buckets (
    bucket_key text PRIMARY KEY CHECK (bucket_key ~ '^[0-9a-f]{64}$'),
    last_seen timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE auth_rate_limit_buckets OWNER TO jobsearch_auth_owner;
REVOKE ALL ON auth_rate_limit_buckets FROM PUBLIC;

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
    -- The upsert holds the row lock until the caller's transaction ends, as long as the
    -- transaction-level lock of the standard profile; a concurrent caller for the same key
    -- waits up to lock_timeout.
    INSERT INTO public.tenant_locks AS t (org_id, scope, lock_key)
    VALUES (org, p_scope, coalesce(p_key, ''))
    ON CONFLICT (org_id, scope, lock_key) DO UPDATE SET locked_at = now();
    -- Evaluation keys are one per idempotency key: drop this tenant's old, unlocked ones.
    IF p_scope = 'evaluate' THEN
        DELETE FROM public.tenant_locks
         WHERE ctid IN (SELECT ctid FROM public.tenant_locks
                         WHERE org_id = org AND scope = 'evaluate' AND locked_at < now() - interval '7 days'
                         LIMIT 100 FOR UPDATE SKIP LOCKED);
    END IF;
END $$;
ALTER FUNCTION app_tenant_lock(text, text) OWNER TO jobsearch_auth_owner;
REVOKE ALL ON FUNCTION app_tenant_lock(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_tenant_lock(text, text) TO jobsearch_app;

-- auth_rate_limit (0004), unchanged except that its per-bucket advisory lock becomes a row lock.
CREATE OR REPLACE FUNCTION auth_rate_limit(p_key text, p_limit integer, p_window_seconds integer)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE n integer;
BEGIN
 DELETE FROM auth_login_attempts WHERE attempted_at < now()-interval '24 hours';
 IF p_key !~ '^[0-9a-f]{64}$' OR p_limit < 1 OR p_window_seconds < 1 THEN RETURN false; END IF;
 DELETE FROM auth_rate_limit_buckets
  WHERE ctid IN (SELECT ctid FROM auth_rate_limit_buckets WHERE last_seen < now()-interval '24 hours'
                  LIMIT 100 FOR UPDATE SKIP LOCKED);
 INSERT INTO auth_rate_limit_buckets(bucket_key) VALUES (p_key)
 ON CONFLICT (bucket_key) DO UPDATE SET last_seen = now();
 DELETE FROM auth_login_attempts WHERE bucket_key=p_key
   AND attempted_at < now() - make_interval(secs => p_window_seconds);
 SELECT count(*) INTO n FROM auth_login_attempts WHERE bucket_key=p_key
   AND attempted_at >= now() - make_interval(secs => p_window_seconds);
 IF n >= p_limit THEN RETURN false; END IF;
 INSERT INTO auth_login_attempts(bucket_key) VALUES (p_key);
 RETURN true;
END $$;

REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;

-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;

-- Fail the migration unless the result is exactly as intended.
DO $$
DECLARE
    bad text;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_db_role_setting s
                WHERE s.setrole IN ('jobsearch_app_login'::regrole, 'jobsearch_auth_login'::regrole,
                                    'jobsearch_worker_login'::regrole)) THEN
        RAISE EXCEPTION 'runtime logins must have no role-level settings on the neon profile';
    END IF;
    -- No function the application can reach waits on an advisory lock.
    SELECT string_agg(p.oid::regprocedure::text, ', ') INTO bad
      FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
       AND p.prosrc ~* '\mpg_(try_)?advisory_[a-z_]*\s*\(';
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION 'functions still use advisory locks: %', bad;
    END IF;
    FOREACH bad IN ARRAY ARRAY['app_tenant_lock(text,text)', 'auth_rate_limit(text,integer,integer)'] LOOP
        IF (SELECT proowner FROM pg_proc WHERE oid = bad::regprocedure) <> 'jobsearch_auth_owner'::regrole
           OR NOT (SELECT 'search_path=pg_catalog, public, pg_temp' = ANY (coalesce(proconfig, ARRAY[]::text[]))
                     FROM pg_proc WHERE oid = bad::regprocedure) THEN
            RAISE EXCEPTION 'unsafe owner or search_path on %', bad;
        END IF;
    END LOOP;
    SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
      FROM pg_catalog.pg_proc p, aclexplode(p.proacl) a
     WHERE p.oid = 'app_tenant_lock(text,text)'::regprocedure
       AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner
       AND a.grantee <> 'jobsearch_app'::regrole;
    IF bad IS NOT NULL OR NOT has_function_privilege('jobsearch_app', 'app_tenant_lock(text,text)', 'EXECUTE') THEN
        RAISE EXCEPTION 'app_tenant_lock has unexpected grantees: %', coalesce(bad, 'jobsearch_app is missing');
    END IF;
    SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
      FROM pg_catalog.pg_proc p, aclexplode(p.proacl) a
     WHERE p.oid = 'auth_rate_limit(text,integer,integer)'::regprocedure
       AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner
       AND a.grantee <> 'jobsearch_auth_login'::regrole;
    IF bad IS NOT NULL OR NOT has_function_privilege('jobsearch_auth_login', 'auth_rate_limit(text,integer,integer)', 'EXECUTE') THEN
        RAISE EXCEPTION 'auth_rate_limit has unexpected grantees: %', coalesce(bad, 'jobsearch_auth_login is missing');
    END IF;
    IF EXISTS (SELECT 1 FROM unnest(ARRAY['jobsearch_app', 'jobsearch_app_login', 'jobsearch_auth_login',
                                          'jobsearch_worker_login']) AS r(name),
                             unnest(ARRAY['tenant_locks', 'auth_rate_limit_buckets']) AS t(name)
                WHERE has_table_privilege(r.name, t.name, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')) THEN
        RAISE EXCEPTION 'runtime roles must not access the lock tables directly';
    END IF;
    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
END $$;
