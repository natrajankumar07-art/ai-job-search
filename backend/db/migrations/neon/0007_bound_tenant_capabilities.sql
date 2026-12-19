-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).
-- Applied instead of the original only by `migrate.py --profile neon`, by a migration
-- role without superuser (Neon's neondb_owner). Differences: the membership check also accepts the creator's
-- ADMIN-only membership (as in the neon 0006), a temporary SET/INHERIT membership in
-- jobsearch_auth_owner and CREATE on the schema while objects it owns are dropped, replaced
-- and re-owned, and a check that the membership is gone.
--
-- Backend- and transaction-bound tenant capabilities, a dedicated worker login and a
-- complete SECURITY DEFINER audit. Forward-only: 0006 stays as applied.
--
-- C-1  A capability is bound when it is issued to the exact app backend (pg_backend_pid)
--      and its running top-level transaction (xid8). The issuer verifies, through
--      pg_locks and pg_stat_activity, that the xid is held by that pid and that the
--      backend authenticated as jobsearch_app_login. app_enter_tenant() consumes it once,
--      and app_current_org() re-checks the binding during every RLS evaluation. An xid8
--      is never reused, so a stolen capability id is useless on any other backend, in any
--      other transaction, and after its own transaction ends or rolls back. No
--      caller-controlled setting takes part in authorization any more.
-- H-1  Workers authenticate as jobsearch_worker_login, which may only claim jobs and
--      request a context for a job it holds. Worker identity is a 256-bit key generated
--      inside the worker's own backend (never in SQL text) and stored on the lease as a hash.
-- H-2  The session-less development issuer is removed and a CHECK constraint makes a
--      user context without an authentication session impossible to store.
-- M-1  Worker contexts require a running job, the same lease key, the same worker name,
--      the same organization and an unexpired lease at every evaluation.
-- M-2  app_claim_job is removed; only the worker login can claim jobs.
-- L-1  Every SECURITY DEFINER function is owned by jobsearch_auth_owner with a fixed
--      search_path and an exact grant list, checked at the end of this migration.
--
-- Requires a superuser (or a role that can ALTER ... OWNER TO jobsearch_auth_owner and
-- create roles): see backend/README.md, "Database roles and migrations".

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'jobsearch_worker_login') THEN
        CREATE ROLE jobsearch_worker_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
            NOBYPASSRLS NOREPLICATION;
    END IF;
END $$;

-- Refuse unsafe pre-existing roles and every unexpected membership path.
DO $$
DECLARE r record;
BEGIN
    FOR r IN SELECT * FROM (VALUES
            ('jobsearch_app', false, NULL::boolean),
            ('jobsearch_app_login', true, false),
            ('jobsearch_auth_login', true, false),
            ('jobsearch_worker_login', true, false),
            ('jobsearch_auth_owner', false, false)) AS v(name, login, inherit)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name) THEN
            RAISE EXCEPTION 'database role % is missing; apply migrations 0002, 0005 and 0006 first', r.name;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.name
                   AND (rolcanlogin <> r.login OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls
                        OR rolreplication OR (r.inherit IS NOT NULL AND rolinherit <> r.inherit))) THEN
            RAISE EXCEPTION 'database role % has unsafe attributes (LOGIN %, INHERIT %, never SUPERUSER, CREATEDB, CREATEROLE, BYPASSRLS or REPLICATION)',
                r.name, r.login, coalesce(r.inherit::text, 'any');
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM pg_auth_members m
        WHERE (m.member IN (SELECT oid FROM pg_roles WHERE rolname IN ('jobsearch_app', 'jobsearch_app_login',
                   'jobsearch_auth_login', 'jobsearch_worker_login', 'jobsearch_auth_owner'))
               OR m.roleid IN (SELECT oid FROM pg_roles WHERE rolname IN ('jobsearch_app', 'jobsearch_app_login',
                   'jobsearch_auth_login', 'jobsearch_worker_login', 'jobsearch_auth_owner')))
          AND NOT (m.member = 'jobsearch_app_login'::regrole AND m.roleid = 'jobsearch_app'::regrole)
          -- neon: the creator's irrevocable ADMIN-only membership, and nothing else.
          AND NOT (m.roleid IN (SELECT oid FROM pg_roles WHERE rolname IN ('jobsearch_app', 'jobsearch_app_login',
                       'jobsearch_auth_login', 'jobsearch_worker_login', 'jobsearch_auth_owner'))
                   AND (m.member = CURRENT_USER::regrole AND m.admin_option AND NOT m.inherit_option
                    AND NOT m.set_option AND (SELECT g.rolsuper FROM pg_roles g WHERE g.oid = m.grantor)))
    ) THEN
        RAISE EXCEPTION 'unexpected membership involving a Phase 3 database role';
    END IF;
END $$;

-- neon: a migration role without superuser may change an object's owner to
-- jobsearch_auth_owner, or replace or drop an object that role owns, only while it is a
-- member of that role. Granted here for this migration only and revoked below; the
-- final check refuses to finish while it remains.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;

-- --- retire the bearer-capability functions and the development issuer -----------------
REVOKE ALL ON FUNCTION auth_issue_tenant_context(text, uuid), auth_issue_dev_tenant_context(uuid, uuid),
    auth_issue_worker_context(uuid, text) FROM PUBLIC, jobsearch_auth_login;
DROP FUNCTION auth_issue_tenant_context(text, uuid);
DROP FUNCTION auth_issue_dev_tenant_context(uuid, uuid);
DROP FUNCTION auth_issue_worker_context(uuid, text);
REVOKE ALL ON FUNCTION app_claim_job(text, integer, text[]) FROM PUBLIC, jobsearch_app;
DROP FUNCTION app_claim_job(text, integer, text[]);

-- --- bound capability storage ---------------------------------------------------------------
-- Every existing capability is an unbound bearer token: discard them all.
DELETE FROM auth_tenant_contexts;
ALTER TABLE auth_tenant_contexts DROP CONSTRAINT auth_tenant_contexts_check;
ALTER TABLE auth_tenant_contexts
    ADD COLUMN bound_pid integer NOT NULL,
    ADD COLUMN bound_xid xid8 NOT NULL,
    ADD COLUMN consumed_at timestamptz,
    ADD COLUMN lease_key_hash text CHECK (lease_key_hash IS NULL OR lease_key_hash ~ '^[0-9a-f]{64}$'),
    ADD CONSTRAINT auth_tenant_contexts_kind CHECK (
        (user_id IS NOT NULL AND session_hash IS NOT NULL
         AND job_id IS NULL AND worker_name IS NULL AND lease_key_hash IS NULL)
        OR
        (user_id IS NULL AND session_hash IS NULL
         AND job_id IS NOT NULL AND worker_name IS NOT NULL AND lease_key_hash IS NOT NULL));
COMMENT ON COLUMN auth_tenant_contexts.expires_at IS 'deadline for consumption by app_enter_tenant()';
-- One capability per transaction; a second issuance for the same xid is refused.
CREATE UNIQUE INDEX auth_tenant_contexts_bound_xid_key ON auth_tenant_contexts (bound_xid);

-- --- worker leases ---------------------------------------------------------------------------
ALTER TABLE background_jobs ADD COLUMN lease_key_hash text
    CHECK (lease_key_hash IS NULL OR lease_key_hash ~ '^[0-9a-f]{64}$');

-- The application role keeps exactly the column access the job code uses and can neither
-- read nor write lease identity.
REVOKE SELECT, INSERT, UPDATE ON background_jobs FROM jobsearch_app;
GRANT SELECT (id, org_id, kind, status, payload, idempotency_key, attempts, max_attempts, run_after,
              locked_until, locked_by, last_error, result, created_by, created_at, updated_at, finished_at)
    ON background_jobs TO jobsearch_app;
GRANT INSERT (org_id, kind, payload, idempotency_key, max_attempts, created_by) ON background_jobs TO jobsearch_app;
GRANT UPDATE (status, payload, run_after, locked_until, locked_by, last_error, result, updated_at, finished_at)
    ON background_jobs TO jobsearch_app;
GRANT UPDATE (status, attempts, locked_until, locked_by, updated_at, finished_at, last_error, lease_key_hash)
    ON background_jobs TO jobsearch_auth_owner;
-- A verified OIDC identity may replace a never-activated password registration (L-4).
GRANT DELETE ON users TO jobsearch_auth_owner;

-- --- helpers (owner only) --------------------------------------------------------------------
-- True only when p_xid is the running top-level transaction of backend p_pid, connected
-- to this database as jobsearch_app_login.
CREATE FUNCTION auth_bound_backend_ok(p_pid integer, p_xid xid8) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF p_pid IS NULL OR p_xid IS NULL THEN RETURN false; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l
                    WHERE l.locktype = 'transactionid' AND l.pid = p_pid
                      AND l.transactionid = pg_catalog.xid(p_xid) AND l.mode = 'ExclusiveLock' AND l.granted) THEN
        RETURN false;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_stat_activity a
                    WHERE a.pid = p_pid AND a.usename = 'jobsearch_app_login'
                      AND a.datname = pg_catalog.current_database()) THEN
        RETURN false;
    END IF;
    -- Also rejects an xid of an earlier epoch that shares the 32-bit value.
    RETURN pg_catalog.pg_xact_status(p_xid) = 'in progress';
END $$;

-- The hash of this backend's worker key. The key is generated here, inside the worker's own
-- backend, and kept in a session setting that no other backend can read; it never appears
-- in SQL text. p_create = false never creates one.
CREATE FUNCTION auth_worker_key_hash(p_create boolean) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE k text;
BEGIN
    k := current_setting('jobsearch.worker_lease_key', true);
    IF k IS NULL OR k !~ '^[0-9a-f]{64}$' THEN
        IF NOT p_create THEN RETURN NULL; END IF;
        k := replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', '');
        PERFORM set_config('jobsearch.worker_lease_key', k, false);
    END IF;
    RETURN encode(sha256(convert_to(k, 'UTF8')), 'hex');
END $$;

CREATE FUNCTION auth_prune_tenant_contexts() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    DELETE FROM public.auth_tenant_contexts
     WHERE expires_at < now()
       AND (consumed_at IS NULL OR pg_xact_status(bound_xid) IS DISTINCT FROM 'in progress')
$$;

-- --- validation -------------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION app_current_org() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT c.org_id
      FROM public.auth_tenant_contexts c
     WHERE c.bound_xid = pg_current_xact_id_if_assigned()
       AND c.bound_pid = pg_backend_pid()
       AND c.consumed_at IS NOT NULL
       AND (
            (c.session_hash IS NOT NULL
             AND EXISTS (SELECT 1 FROM public.auth_sessions s
                           JOIN public.users u ON u.id = s.user_id AND u.status = 'active'
                          WHERE s.token_hash = c.session_hash AND s.user_id = c.user_id
                            AND s.revoked_at IS NULL AND s.expires_at > statement_timestamp())
             AND EXISTS (SELECT 1 FROM public.organization_members m
                           JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
                          WHERE m.user_id = c.user_id AND m.org_id = c.org_id))
            OR
            (c.job_id IS NOT NULL
             AND EXISTS (SELECT 1 FROM public.organizations o WHERE o.id = c.org_id AND o.status = 'active')
             AND EXISTS (SELECT 1 FROM public.background_jobs b
                          WHERE b.id = c.job_id AND b.org_id = c.org_id AND b.lease_key_hash = c.lease_key_hash
                            AND ((b.status = 'running' AND b.locked_by = c.worker_name
                                  AND b.locked_until > statement_timestamp())
                                 -- The lease holder's own transaction may finish the job and
                                 -- record that; no later transaction can.
                                 OR b.xmin = pg_catalog.xid(c.bound_xid))))
       )
$$;

-- Atomically consume a capability issued for this backend and this transaction.
CREATE FUNCTION app_enter_tenant(p_context uuid) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE o uuid; x xid8;
BEGIN
    x := pg_current_xact_id_if_assigned();
    IF p_context IS NULL OR x IS NULL THEN RETURN NULL; END IF;
    UPDATE public.auth_tenant_contexts c SET consumed_at = clock_timestamp()
     WHERE c.context_id = p_context AND c.consumed_at IS NULL AND c.expires_at > clock_timestamp()
       AND c.bound_pid = pg_backend_pid() AND c.bound_xid = x
    RETURNING c.org_id INTO o;
    IF o IS NULL THEN RETURN NULL; END IF;
    RETURN public.app_current_org();
END $$;

-- --- issuance -------------------------------------------------------------------------------
CREATE FUNCTION auth_issue_tenant_context(p_session_hash text, p_org uuid, p_pid integer, p_xid xid8)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid; context uuid;
BEGIN
    IF p_session_hash IS NULL OR p_session_hash !~ '^[0-9a-f]{64}$' OR p_org IS NULL THEN RETURN NULL; END IF;
    SELECT s.user_id INTO u FROM public.auth_sessions s
      JOIN public.users usr ON usr.id = s.user_id AND usr.status = 'active'
     WHERE s.token_hash = p_session_hash AND s.revoked_at IS NULL AND s.expires_at > now();
    IF u IS NULL OR NOT EXISTS (
        SELECT 1 FROM public.organization_members m
          JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
         WHERE m.user_id = u AND m.org_id = p_org
    ) THEN RETURN NULL; END IF;
    IF NOT public.auth_bound_backend_ok(p_pid, p_xid) THEN RETURN NULL; END IF;
    PERFORM public.auth_prune_tenant_contexts();
    context := gen_random_uuid();
    INSERT INTO public.auth_tenant_contexts(context_id, org_id, user_id, session_hash, bound_pid, bound_xid, expires_at)
    VALUES (context, p_org, u, p_session_hash, p_pid, p_xid, now() + interval '30 seconds')
    ON CONFLICT (bound_xid) DO NOTHING;
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN context;
END $$;

CREATE FUNCTION worker_claim_job(p_worker text, p_lease_seconds integer, p_kinds text[])
    RETURNS TABLE (job_id uuid, org_id uuid, kind text, attempt integer, max_attempts integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE j public.background_jobs%ROWTYPE; key_hash text; worker text;
BEGIN
    IF p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 3600 THEN
        RAISE EXCEPTION 'lease must be 1 to 3600 seconds';
    END IF;
    worker := left(p_worker, 100);
    IF worker IS NULL OR worker = '' THEN RAISE EXCEPTION 'worker name is required'; END IF;
    key_hash := public.auth_worker_key_hash(true);
    LOOP
        SELECT * INTO j FROM public.background_jobs b
         WHERE b.kind = ANY (p_kinds)
           AND ((b.status = 'queued' AND b.run_after <= now())
                OR (b.status = 'running' AND b.locked_until < now()))
           AND EXISTS (SELECT 1 FROM public.organizations o WHERE o.id = b.org_id AND o.status = 'active')
         ORDER BY b.run_after, b.created_at
         FOR UPDATE SKIP LOCKED
         LIMIT 1;
        IF NOT FOUND THEN RETURN; END IF;
        IF j.attempts >= j.max_attempts THEN
            UPDATE public.background_jobs SET status = 'dead', locked_until = NULL, locked_by = NULL,
                   lease_key_hash = NULL, finished_at = now(), updated_at = now(),
                   last_error = jsonb_build_object('kind', 'lease_expired',
                                                   'message', 'worker lease expired on the last attempt')
             WHERE id = j.id;
            CONTINUE;
        END IF;
        UPDATE public.background_jobs SET status = 'running', attempts = j.attempts + 1,
               locked_until = now() + make_interval(secs => p_lease_seconds),
               locked_by = worker, lease_key_hash = key_hash, updated_at = now()
         WHERE id = j.id;
        job_id := j.id; org_id := j.org_id; kind := j.kind;
        attempt := j.attempts + 1; max_attempts := j.max_attempts;
        RETURN NEXT;
        RETURN;
    END LOOP;
END $$;

-- Called on the worker's own control connection: the lease key is read from that backend.
CREATE FUNCTION worker_issue_tenant_context(p_job uuid, p_pid integer, p_xid xid8) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE o uuid; worker text; key_hash text; context uuid;
BEGIN
    key_hash := public.auth_worker_key_hash(false);
    IF key_hash IS NULL OR p_job IS NULL THEN RETURN NULL; END IF;
    SELECT b.org_id, b.locked_by INTO o, worker FROM public.background_jobs b
     WHERE b.id = p_job AND b.status = 'running' AND b.locked_until > now()
       AND b.lease_key_hash = key_hash AND b.locked_by IS NOT NULL;
    IF o IS NULL OR NOT EXISTS (SELECT 1 FROM public.organizations org WHERE org.id = o AND org.status = 'active') THEN
        RETURN NULL;
    END IF;
    IF NOT public.auth_bound_backend_ok(p_pid, p_xid) THEN RETURN NULL; END IF;
    PERFORM public.auth_prune_tenant_contexts();
    context := gen_random_uuid();
    INSERT INTO public.auth_tenant_contexts(context_id, org_id, job_id, worker_name, lease_key_hash,
                                            bound_pid, bound_xid, expires_at)
    VALUES (context, o, p_job, worker, key_hash, p_pid, p_xid, now() + interval '30 seconds')
    ON CONFLICT (bound_xid) DO NOTHING;
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN context;
END $$;

-- --- L-4: OIDC collisions -------------------------------------------------------------------
-- A collision returns (NULL, false) instead of raising a distinct error. A never-activated
-- password registration (disabled, no activation, no memberships, no linked identity) holds
-- no data and grants nothing, so a verified OIDC identity replaces it; its password hash is
-- discarded, never linked. Every other existing account is left untouched.
CREATE OR REPLACE FUNCTION auth_oidc_identity(p_issuer text, p_subject text, p_email text, p_name text)
RETURNS TABLE(user_id uuid, created boolean) LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid; o uuid; existing uuid;
BEGIN
    SELECT oi.user_id INTO u FROM public.oidc_identities oi WHERE oi.issuer = p_issuer AND oi.subject = p_subject;
    IF u IS NOT NULL THEN RETURN QUERY SELECT u, false; RETURN; END IF;
    SELECT usr.id INTO existing FROM public.users usr WHERE lower(usr.email) = lower(trim(p_email)) FOR UPDATE;
    IF existing IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM public.users usr JOIN public.user_credentials c ON c.user_id = usr.id
                    WHERE usr.id = existing AND usr.status = 'disabled' AND c.activated_at IS NULL)
           AND NOT EXISTS (SELECT 1 FROM public.organization_members m WHERE m.user_id = existing)
           AND NOT EXISTS (SELECT 1 FROM public.oidc_identities oi WHERE oi.user_id = existing) THEN
            DELETE FROM public.users WHERE id = existing;
        ELSE
            RETURN QUERY SELECT NULL::uuid, false;
            RETURN;
        END IF;
    END IF;
    INSERT INTO public.users(email, display_name, status) VALUES (lower(trim(p_email)), p_name, 'active') RETURNING id INTO u;
    INSERT INTO public.user_credentials(user_id, password_hash, activated_at) VALUES (u, '!oidc!', now());
    INSERT INTO public.organizations(name) VALUES (coalesce(nullif(trim(p_name), ''), 'Personal workspace')) RETURNING id INTO o;
    INSERT INTO public.organization_members(org_id, user_id, role, app_role) VALUES (o, u, 'owner', 'candidate');
    INSERT INTO public.oidc_identities(issuer, subject, user_id) VALUES (p_issuer, p_subject, u);
    RETURN QUERY SELECT u, true;
END $$;

-- --- ownership, search_path and grants of every SECURITY DEFINER function (L-1) ---------
ALTER FUNCTION app_membership(uuid, uuid) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION app_org_app_role(uuid, uuid) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION app_is_platform_admin(uuid) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION app_membership(uuid, uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION app_org_app_role(uuid, uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION app_is_platform_admin(uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_bound_backend_ok(integer, xid8) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_worker_key_hash(boolean) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_prune_tenant_contexts() OWNER TO jobsearch_auth_owner;
ALTER FUNCTION app_enter_tenant(uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_issue_tenant_context(text, uuid, integer, xid8) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION worker_claim_job(text, integer, text[]) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION worker_issue_tenant_context(uuid, integer, xid8) OWNER TO jobsearch_auth_owner;
REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;

REVOKE ALL ON FUNCTION app_membership(uuid, uuid), app_org_app_role(uuid, uuid), app_is_platform_admin(uuid),
    auth_bound_backend_ok(integer, xid8), auth_worker_key_hash(boolean), auth_prune_tenant_contexts(),
    app_enter_tenant(uuid), auth_issue_tenant_context(text, uuid, integer, xid8),
    worker_claim_job(text, integer, text[]), worker_issue_tenant_context(uuid, integer, xid8)
    FROM PUBLIC, jobsearch_app, jobsearch_app_login, jobsearch_auth_login, jobsearch_worker_login;
-- Membership and administrator lookups move off the untrusted application role.
GRANT EXECUTE ON FUNCTION app_membership(uuid, uuid), app_org_app_role(uuid, uuid), app_is_platform_admin(uuid),
    auth_issue_tenant_context(text, uuid, integer, xid8) TO jobsearch_auth_login;
GRANT EXECUTE ON FUNCTION app_enter_tenant(uuid) TO jobsearch_app;
GRANT EXECUTE ON FUNCTION worker_claim_job(text, integer, text[]), worker_issue_tenant_context(uuid, integer, xid8)
    TO jobsearch_worker_login;
GRANT USAGE ON SCHEMA public TO jobsearch_worker_login;

-- Evaluate the capability once per statement (an InitPlan) instead of once per row.
-- The predicate is unchanged; FORCE ROW LEVEL SECURITY stays on every table.
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['organization_members', 'candidate_profiles', 'resumes', 'job_sources',
                             'job_postings', 'background_jobs', 'job_evaluations', 'applications',
                             'application_events', 'audit_events', 'usage_records']
    LOOP
        EXECUTE format('ALTER POLICY tenant_isolation ON %I USING (org_id = (SELECT app_current_org())) '
                       'WITH CHECK (org_id = (SELECT app_current_org()))', t);
    END LOOP;
END $$;
ALTER POLICY tenant_isolation ON organizations USING (id = (SELECT app_current_org()));

-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;

-- --- final assertions ----------------------------------------------------------------------
DO $$
DECLARE f record; bad text;
BEGIN
    IF to_regprocedure('auth_issue_dev_tenant_context(uuid,uuid)') IS NOT NULL
       OR to_regprocedure('app_claim_job(text,integer,text[])') IS NOT NULL
       OR to_regprocedure('auth_issue_tenant_context(text,uuid)') IS NOT NULL
       OR to_regprocedure('auth_issue_worker_context(uuid,text)') IS NOT NULL THEN
        RAISE EXCEPTION 'a retired capability or job-claim function still exists';
    END IF;
    -- Every SECURITY DEFINER function in every non-system schema.
    FOR f IN SELECT p.oid, n.nspname, p.proname, p.proowner, p.proconfig, p.proacl
               FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
              WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema')
    LOOP
        IF f.nspname <> 'public' THEN
            RAISE EXCEPTION 'unexpected SECURITY DEFINER function %.%', f.nspname, f.proname;
        END IF;
        IF f.proowner <> 'jobsearch_auth_owner'::regrole
           OR NOT ('search_path=pg_catalog, public, pg_temp' = ANY (coalesce(f.proconfig, ARRAY[]::text[]))) THEN
            RAISE EXCEPTION 'unsafe owner or search_path on SECURITY DEFINER function %', f.proname;
        END IF;
        SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
          FROM aclexplode(coalesce(f.proacl, acldefault('f', f.proowner))) a
         WHERE a.privilege_type = 'EXECUTE'
           AND a.grantee <> f.proowner
           AND (a.grantee = 0 OR pg_get_userbyid(a.grantee) IS DISTINCT FROM CASE
                   WHEN f.proname IN ('app_current_org', 'app_enter_tenant') THEN 'jobsearch_app'
                   WHEN f.proname IN ('worker_claim_job', 'worker_issue_tenant_context') THEN 'jobsearch_worker_login'
                   WHEN f.proname IN ('auth_bound_backend_ok', 'auth_worker_key_hash', 'auth_prune_tenant_contexts',
                                      'auth_invalidate_tenant_contexts') THEN NULL
                   ELSE 'jobsearch_auth_login' END);
        IF bad IS NOT NULL THEN
            RAISE EXCEPTION 'unexpected EXECUTE grant on %: %', f.proname, bad;
        END IF;
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_proc p WHERE p.proowner IN ('jobsearch_app'::regrole, 'jobsearch_app_login'::regrole,
               'jobsearch_auth_login'::regrole, 'jobsearch_worker_login'::regrole)) THEN
        RAISE EXCEPTION 'a runtime role owns a function';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
                 AND (has_table_privilege('jobsearch_worker_login', c.oid,
                          'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                      OR has_any_column_privilege('jobsearch_worker_login', c.oid, 'SELECT, INSERT, UPDATE, REFERENCES'))) THEN
        RAISE EXCEPTION 'jobsearch_worker_login must not have direct table access';
    END IF;
    IF has_column_privilege('jobsearch_app', 'background_jobs', 'lease_key_hash', 'SELECT')
       OR has_column_privilege('jobsearch_app', 'background_jobs', 'lease_key_hash', 'UPDATE')
       OR has_column_privilege('jobsearch_app', 'background_jobs', 'lease_key_hash', 'INSERT') THEN
        RAISE EXCEPTION 'the application role must not access worker lease identity';
    END IF;
    IF has_table_privilege('jobsearch_app', 'auth_tenant_contexts', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('jobsearch_auth_login', 'auth_tenant_contexts', 'SELECT, INSERT, UPDATE, DELETE')
       OR has_table_privilege('jobsearch_worker_login', 'auth_tenant_contexts', 'SELECT, INSERT, UPDATE, DELETE') THEN
        RAISE EXCEPTION 'runtime roles must not access auth_tenant_contexts directly';
    END IF;
    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
END $$;
