-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).
-- Applied instead of the original only by `migrate.py --profile neon`, by a migration
-- role without superuser (Neon's neondb_owner). Differences: the membership check also accepts the creator's
-- ADMIN-only membership that PostgreSQL 16+ leaves on every role a non-superuser creates,
-- and a temporary SET/INHERIT membership in jobsearch_auth_owner around the ownership changes.
--
-- Replace caller-controlled tenant GUCs with database-issued, short-lived
-- capabilities. Keep the existing FORCE RLS policies; app_current_org() now
-- resolves only a random capability stored in an auth-owner-only table.

-- 0005 validates newly-created role attributes incompletely. Reject unsafe
-- pre-existing roles and any unexpected membership path before relying on them.
DO $$
DECLARE app_oid oid; app_login_oid oid; auth_login_oid oid; auth_owner_oid oid;
BEGIN
    SELECT oid INTO app_oid FROM pg_roles WHERE rolname = 'jobsearch_app';
    SELECT oid INTO app_login_oid FROM pg_roles WHERE rolname = 'jobsearch_app_login';
    SELECT oid INTO auth_login_oid FROM pg_roles WHERE rolname = 'jobsearch_auth_login';
    SELECT oid INTO auth_owner_oid FROM pg_roles WHERE rolname = 'jobsearch_auth_owner';
    IF app_oid IS NULL OR app_login_oid IS NULL OR auth_login_oid IS NULL OR auth_owner_oid IS NULL THEN
        RAISE EXCEPTION 'trusted database roles are missing; apply migrations 0002 and 0005 first';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = auth_owner_oid
               AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit)) THEN
        RAISE EXCEPTION 'jobsearch_auth_owner must be NOLOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB, NOCREATEROLE and NOBYPASSRLS';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = auth_login_oid
               AND (NOT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit)) THEN
        RAISE EXCEPTION 'jobsearch_auth_login must be LOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB, NOCREATEROLE and NOBYPASSRLS';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = app_login_oid
               AND (NOT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit)) THEN
        RAISE EXCEPTION 'jobsearch_app_login must be LOGIN, NOINHERIT, NOSUPERUSER, NOCREATEDB, NOCREATEROLE and NOBYPASSRLS';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE oid = app_oid
               AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls)) THEN
        RAISE EXCEPTION 'jobsearch_app must be NOLOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE and NOBYPASSRLS';
    END IF;

    -- The sole expected membership is app_login -> app. In particular, no
    -- principal may reach either trusted auth role or app_login through a chain.
    IF EXISTS (
        SELECT 1 FROM pg_auth_members m
        WHERE (m.member IN (app_oid, app_login_oid, auth_login_oid, auth_owner_oid)
               OR m.roleid IN (app_oid, app_login_oid, auth_login_oid, auth_owner_oid))
          AND NOT (m.member = app_login_oid AND m.roleid = app_oid)
          -- neon: the creator's irrevocable ADMIN-only membership, and nothing else.
          AND NOT (m.roleid IN (app_oid, app_login_oid, auth_login_oid, auth_owner_oid)
                   AND (m.member = CURRENT_USER::regrole AND m.admin_option AND NOT m.inherit_option
                    AND NOT m.set_option AND (SELECT g.rolsuper FROM pg_roles g WHERE g.oid = m.grantor)))
    ) THEN
        RAISE EXCEPTION 'unexpected membership involving a Phase 3 database role';
    END IF;
END $$;

CREATE TABLE auth_tenant_contexts (
    context_id uuid PRIMARY KEY,
    org_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_id uuid REFERENCES users(id) ON DELETE CASCADE,
    session_hash text CHECK (session_hash IS NULL OR session_hash ~ '^[0-9a-f]{64}$'),
    job_id uuid REFERENCES background_jobs(id) ON DELETE CASCADE,
    worker_name text,
    expires_at timestamptz NOT NULL,
    CHECK (
        (user_id IS NOT NULL AND job_id IS NULL AND worker_name IS NULL)
        OR
        (user_id IS NULL AND session_hash IS NULL AND job_id IS NOT NULL AND worker_name IS NOT NULL)
    )
);
CREATE INDEX auth_tenant_contexts_expiry_idx ON auth_tenant_contexts(expires_at);
REVOKE ALL ON auth_tenant_contexts FROM PUBLIC, jobsearch_app, jobsearch_app_login, jobsearch_auth_login;

-- The trusted owner can validate user, membership, session and job lease facts.
-- FORCE RLS stays enabled; the explicit auth-owner job policy is read-only at the
-- SQL grant layer and is not available to either runtime login.
CREATE POLICY trusted_auth_job_context ON background_jobs
    TO jobsearch_auth_owner USING (true) WITH CHECK (true);
GRANT SELECT ON background_jobs TO jobsearch_auth_owner;
GRANT SELECT, INSERT, DELETE ON auth_tenant_contexts TO jobsearch_auth_owner;
-- neon: a migration role without superuser may change an object's owner to
-- jobsearch_auth_owner, or replace or drop an object that role owns, only while it is a
-- member of that role. Granted here for this migration only and revoked below; the
-- final check refuses to finish while it remains.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;
ALTER TABLE auth_tenant_contexts OWNER TO jobsearch_auth_owner;

CREATE OR REPLACE FUNCTION app_current_org() RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT c.org_id
      FROM public.auth_tenant_contexts c
     WHERE c.context_id = NULLIF(current_setting('app.tenant_context', true), '')::uuid
       AND c.expires_at > statement_timestamp()
       AND (
            (c.user_id IS NOT NULL AND c.session_hash IS NULL)
            OR
            (c.user_id IS NOT NULL AND c.session_hash IS NOT NULL AND EXISTS (
                SELECT 1 FROM public.auth_sessions s
                JOIN public.users u ON u.id = s.user_id AND u.status = 'active'
                WHERE s.token_hash = c.session_hash AND s.user_id = c.user_id
                  AND s.revoked_at IS NULL AND s.expires_at > statement_timestamp()
            ))
            OR
            (c.job_id IS NOT NULL AND c.expires_at > statement_timestamp())
       )
$$;
ALTER FUNCTION app_current_org() OWNER TO jobsearch_auth_owner;
REVOKE ALL ON FUNCTION app_current_org() FROM PUBLIC, jobsearch_app_login, jobsearch_auth_login;
GRANT EXECUTE ON FUNCTION app_current_org() TO jobsearch_app;

CREATE FUNCTION auth_issue_tenant_context(p_session_hash text, p_org uuid) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid; context uuid;
BEGIN
    IF p_session_hash !~ '^[0-9a-f]{64}$' THEN RETURN NULL; END IF;
    SELECT s.user_id INTO u FROM public.auth_sessions s
      JOIN public.users usr ON usr.id = s.user_id AND usr.status = 'active'
     WHERE s.token_hash = p_session_hash AND s.revoked_at IS NULL AND s.expires_at > now();
    IF u IS NULL OR NOT EXISTS (
        SELECT 1 FROM public.organization_members m
        JOIN public.organizations o ON o.id = m.org_id AND o.status = 'active'
        WHERE m.user_id = u AND m.org_id = p_org
    ) THEN RETURN NULL; END IF;
    DELETE FROM public.auth_tenant_contexts WHERE expires_at <= now();
    context := gen_random_uuid();
    INSERT INTO public.auth_tenant_contexts(context_id, org_id, user_id, session_hash, expires_at)
    VALUES (context, p_org, u, p_session_hash, now() + interval '60 seconds');
    RETURN context;
END $$;

-- This issuer exists solely for the explicitly development-only header
-- authenticator. It still requires an active user and active membership; production
-- startup refuses that authenticator.
CREATE FUNCTION auth_issue_dev_tenant_context(p_user uuid, p_org uuid) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE context uuid;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.users u
        JOIN public.organization_members m ON m.user_id = u.id
        JOIN public.organizations o ON o.id = m.org_id
        WHERE u.id = p_user AND u.status = 'active' AND m.org_id = p_org AND o.status = 'active'
    ) THEN RETURN NULL; END IF;
    DELETE FROM public.auth_tenant_contexts WHERE expires_at <= now();
    context := gen_random_uuid();
    INSERT INTO public.auth_tenant_contexts(context_id, org_id, user_id, expires_at)
    VALUES (context, p_org, p_user, now() + interval '60 seconds');
    RETURN context;
END $$;

CREATE FUNCTION auth_issue_worker_context(p_job uuid, p_worker text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE o uuid; lease timestamptz; context uuid; worker text;
BEGIN
    worker := left(p_worker, 100);
    SELECT b.org_id, b.locked_until INTO o, lease FROM public.background_jobs b
     WHERE b.id = p_job AND b.status = 'running' AND b.locked_by = worker AND b.locked_until > now();
    IF o IS NULL OR lease IS NULL OR NOT EXISTS (
        SELECT 1 FROM public.organizations org WHERE org.id = o AND org.status = 'active'
    ) THEN RETURN NULL; END IF;
    DELETE FROM public.auth_tenant_contexts WHERE expires_at <= now();
    context := gen_random_uuid();
    INSERT INTO public.auth_tenant_contexts(context_id, org_id, job_id, worker_name, expires_at)
    VALUES (context, o, p_job, worker, lease);
    RETURN context;
END $$;

-- Revoke capabilities when user, organization or membership status changes.
CREATE FUNCTION auth_invalidate_tenant_contexts() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF TG_TABLE_NAME = 'organization_members' THEN
        IF TG_OP = 'DELETE' THEN
            DELETE FROM public.auth_tenant_contexts WHERE user_id = OLD.user_id AND org_id = OLD.org_id;
            RETURN OLD;
        END IF;
        DELETE FROM public.auth_tenant_contexts
         WHERE (user_id = OLD.user_id AND org_id = OLD.org_id)
            OR (user_id = NEW.user_id AND org_id = NEW.org_id);
        RETURN NEW;
    ELSIF TG_TABLE_NAME = 'users' THEN
        DELETE FROM public.auth_tenant_contexts WHERE user_id = OLD.id;
    ELSE
        DELETE FROM public.auth_tenant_contexts WHERE org_id = OLD.id;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER auth_context_membership_change AFTER UPDATE OR DELETE ON organization_members
    FOR EACH ROW EXECUTE FUNCTION auth_invalidate_tenant_contexts();
CREATE TRIGGER auth_context_user_status_change AFTER UPDATE OF status OR DELETE ON users
    FOR EACH ROW EXECUTE FUNCTION auth_invalidate_tenant_contexts();
CREATE TRIGGER auth_context_org_status_change AFTER UPDATE OF status OR DELETE ON organizations
    FOR EACH ROW EXECUTE FUNCTION auth_invalidate_tenant_contexts();

ALTER FUNCTION auth_issue_tenant_context(text,uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_issue_dev_tenant_context(uuid,uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_issue_worker_context(uuid,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_invalidate_tenant_contexts() OWNER TO jobsearch_auth_owner;

REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;
REVOKE ALL ON FUNCTION auth_issue_tenant_context(text,uuid),
    auth_issue_dev_tenant_context(uuid,uuid), auth_issue_worker_context(uuid,text),
    auth_invalidate_tenant_contexts() FROM PUBLIC, jobsearch_app, jobsearch_app_login, jobsearch_auth_login;
GRANT EXECUTE ON FUNCTION auth_issue_tenant_context(text,uuid),
    auth_issue_dev_tenant_context(uuid,uuid), auth_issue_worker_context(uuid,text)
    TO jobsearch_auth_login;

-- Every security-definer authentication function is owned by the isolated NOLOGIN
-- role and carries a fixed trusted search_path. Runtime roles may execute only the
-- public membership helpers and the explicitly assigned auth entry points.
DO $$
DECLARE f record; owner_oid oid; app_oid oid; app_login_oid oid; auth_login_oid oid;
BEGIN
    SELECT oid INTO owner_oid FROM pg_roles WHERE rolname = 'jobsearch_auth_owner';
    SELECT oid INTO app_oid FROM pg_roles WHERE rolname = 'jobsearch_app';
    SELECT oid INTO app_login_oid FROM pg_roles WHERE rolname = 'jobsearch_app_login';
    SELECT oid INTO auth_login_oid FROM pg_roles WHERE rolname = 'jobsearch_auth_login';
    FOR f IN SELECT p.oid, p.proname, p.proowner, p.prosecdef, p.proconfig
               FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
              WHERE n.nspname = 'public' AND (p.proname LIKE 'auth\_%' ESCAPE '\' OR p.proname = 'app_current_org')
    LOOP
        IF f.proowner <> owner_oid OR NOT f.prosecdef
           OR NOT ('search_path=pg_catalog, public, pg_temp' = ANY(coalesce(f.proconfig, ARRAY[]::text[]))) THEN
            RAISE EXCEPTION 'unsafe owner, security mode or search_path on function %', f.proname;
        END IF;
    END LOOP;
    IF has_function_privilege('jobsearch_app', 'auth_create_session(uuid,text,text,timestamptz)', 'EXECUTE')
       OR has_function_privilege('jobsearch_app_login', 'auth_oidc_identity(text,text,text,text)', 'EXECUTE')
       OR has_function_privilege('jobsearch_app', 'auth_issue_tenant_context(text,uuid)', 'EXECUTE')
       OR NOT has_function_privilege('jobsearch_auth_login', 'auth_issue_tenant_context(text,uuid)', 'EXECUTE')
       OR NOT has_function_privilege('jobsearch_app', 'app_current_org()', 'EXECUTE') THEN
        RAISE EXCEPTION 'unexpected execution privileges on authentication or tenant-context functions';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace,
             LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        WHERE n.nspname = 'public' AND (p.proname LIKE 'auth\_%' ESCAPE '\' OR p.proname = 'app_current_org')
          AND a.grantee = 0 AND a.privilege_type = 'EXECUTE'
    ) THEN
        RAISE EXCEPTION 'PUBLIC must not execute trusted authentication or tenant-context functions';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace,
             LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        WHERE n.nspname = 'public' AND (p.proname LIKE 'auth\_%' ESCAPE '\' OR p.proname = 'app_current_org')
          AND a.privilege_type = 'EXECUTE'
          AND a.grantee NOT IN (
              owner_oid,
              CASE WHEN p.proname = 'app_current_org' THEN app_oid ELSE auth_login_oid END
          )
    ) THEN
        RAISE EXCEPTION 'a non-runtime role has an unexpected grant on a trusted authentication function';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname IN ('user_credentials','auth_sessions','oidc_identities',
              'auth_login_attempts','auth_oidc_states','auth_activation_tokens','auth_tenant_contexts')
          AND pg_get_userbyid(c.relowner) IN ('jobsearch_app','jobsearch_app_login','jobsearch_auth_login')
    ) THEN
        RAISE EXCEPTION 'an untrusted runtime role owns an authentication table';
    END IF;
    IF (SELECT relowner FROM pg_class WHERE oid = 'public.auth_tenant_contexts'::regclass) <> owner_oid THEN
        RAISE EXCEPTION 'auth_tenant_contexts must be owned by jobsearch_auth_owner';
    END IF;
END $$;

-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;

DO $$
BEGIN
    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
END $$;
