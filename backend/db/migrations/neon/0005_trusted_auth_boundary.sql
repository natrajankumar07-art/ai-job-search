-- NEON PROFILE VARIANT of the migration of the same name in ../ (see README.md).
-- Applied instead of the original only by `migrate.py --profile neon`, by a migration
-- role without superuser (Neon's neondb_owner). Differences: a temporary SET/INHERIT membership in
-- jobsearch_auth_owner around the ownership changes, and a check that it is gone.
--
-- Split trusted authentication access from the ordinary application role.
-- The API's authentication component connects as jobsearch_auth_login; ordinary
-- data access connects as jobsearch_app_login and may only SET ROLE jobsearch_app.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'jobsearch_auth_owner') THEN
        CREATE ROLE jobsearch_auth_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'jobsearch_auth_login') THEN
        CREATE ROLE jobsearch_auth_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'jobsearch_app_login') THEN
        CREATE ROLE jobsearch_app_login LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
    END IF;
END $$;

-- Refuse a dangerous pre-existing role configuration instead of normalizing it
-- silently. Passwords for the two LOGIN roles are provisioned out of band.
DO $$
BEGIN
    IF (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit
        FROM pg_roles WHERE rolname='jobsearch_auth_owner') THEN
        RAISE EXCEPTION 'jobsearch_auth_owner has unsafe attributes';
    END IF;
    IF (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit
        FROM pg_roles WHERE rolname='jobsearch_auth_login') THEN
        RAISE EXCEPTION 'jobsearch_auth_login has unsafe attributes';
    END IF;
    IF (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolinherit
        FROM pg_roles WHERE rolname='jobsearch_app_login') THEN
        RAISE EXCEPTION 'jobsearch_app_login has unsafe attributes';
    END IF;
END $$;

-- neon: a migration role without superuser may change an object's owner to
-- jobsearch_auth_owner, or replace or drop an object that role owns, only while it is a
-- member of that role. Granted here for this migration only and revoked below; the
-- final check refuses to finish while it remains.
GRANT jobsearch_auth_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;

GRANT jobsearch_app TO jobsearch_app_login;
REVOKE jobsearch_auth_owner, jobsearch_auth_login FROM jobsearch_app, jobsearch_app_login;
REVOKE jobsearch_app, jobsearch_auth_owner FROM jobsearch_auth_login;
REVOKE jobsearch_app_login, jobsearch_auth_login FROM jobsearch_auth_owner;

-- Auth provisioning needs cross-tenant access to only the organization and member
-- rows it creates. FORCE RLS remains enabled; this explicit NOLOGIN role policy
-- is the sole trusted provisioning exception.
CREATE POLICY trusted_auth_provisioning ON organizations
    TO jobsearch_auth_owner USING (true) WITH CHECK (true);
CREATE POLICY trusted_auth_provisioning ON organization_members
    TO jobsearch_auth_owner USING (true) WITH CHECK (true);

GRANT USAGE, CREATE ON SCHEMA public TO jobsearch_auth_owner;
GRANT SELECT, INSERT, UPDATE ON users, user_credentials, auth_sessions,
    auth_activation_tokens TO jobsearch_auth_owner;
GRANT SELECT, INSERT ON oidc_identities, organizations TO jobsearch_auth_owner;
GRANT SELECT, INSERT, UPDATE ON organization_members TO jobsearch_auth_owner;
GRANT SELECT, INSERT, DELETE ON auth_oidc_states, auth_login_attempts TO jobsearch_auth_owner;
GRANT SELECT ON platform_administrators TO jobsearch_auth_owner;
GRANT EXECUTE ON FUNCTION app_org_app_role(uuid,uuid) TO jobsearch_auth_owner;

-- Remove the old application-role boundary and every PUBLIC grant.
REVOKE ALL ON FUNCTION auth_register(text,text,text,text,text,timestamptz), auth_lookup(text),
    auth_create_session(uuid,text,text,timestamptz), auth_session_user(text), auth_revoke_session(text,uuid),
    auth_rate_limit(text,integer,integer), auth_store_oidc_state(text,text,text,text),
    auth_consume_oidc_state(text,text), auth_register_pending(text,text,text,text), auth_activate(text),
    auth_oidc_identity(text,text,text,text), auth_set_account_status(uuid,uuid,text),
    auth_set_org_role(uuid,uuid,uuid,text), auth_session_csrf(text,text), auth_user_orgs(uuid)
    FROM PUBLIC, jobsearch_app, jobsearch_app_login, jobsearch_auth_login;

-- Retire the obsolete active-registration function. It has never been granted to
-- the trusted login since 0004 disabled it.
DROP FUNCTION auth_register(text,text,text,text,text,timestamptz);

ALTER FUNCTION auth_lookup(text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_create_session(uuid,text,text,timestamptz) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_session_user(text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_revoke_session(text,uuid) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_rate_limit(text,integer,integer) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_store_oidc_state(text,text,text,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_consume_oidc_state(text,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_register_pending(text,text,text,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_activate(text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_oidc_identity(text,text,text,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_set_account_status(uuid,uuid,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_set_org_role(uuid,uuid,uuid,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_session_csrf(text,text) OWNER TO jobsearch_auth_owner;
ALTER FUNCTION auth_user_orgs(uuid) OWNER TO jobsearch_auth_owner;

REVOKE CREATE ON SCHEMA public FROM jobsearch_auth_owner;
GRANT EXECUTE ON FUNCTION auth_lookup(text), auth_create_session(uuid,text,text,timestamptz),
    auth_session_user(text), auth_revoke_session(text,uuid), auth_rate_limit(text,integer,integer),
    auth_store_oidc_state(text,text,text,text), auth_consume_oidc_state(text,text),
    auth_register_pending(text,text,text,text), auth_activate(text), auth_oidc_identity(text,text,text,text),
    auth_set_account_status(uuid,uuid,text), auth_set_org_role(uuid,uuid,uuid,text),
    auth_session_csrf(text,text), auth_user_orgs(uuid) TO jobsearch_auth_login;

-- No connection role can assume the trusted login or function owner. The app
-- login has no membership in either role and no direct auth-table privileges.
REVOKE ALL ON user_credentials, auth_sessions, oidc_identities, platform_administrators,
    auth_login_attempts, auth_oidc_states, auth_activation_tokens FROM jobsearch_app,
    jobsearch_app_login, jobsearch_auth_login;
GRANT USAGE ON SCHEMA public TO jobsearch_auth_login, jobsearch_app_login;
GRANT SELECT ON schema_migrations TO jobsearch_app, jobsearch_app_login;

-- neon: end of the temporary membership granted above.
REVOKE jobsearch_auth_owner FROM CURRENT_USER;

DO $$
BEGIN
    IF pg_has_role('jobsearch_app', 'jobsearch_auth_login', 'MEMBER')
       OR pg_has_role('jobsearch_app', 'jobsearch_auth_owner', 'MEMBER')
       OR pg_has_role('jobsearch_app_login', 'jobsearch_auth_login', 'MEMBER')
       OR pg_has_role('jobsearch_app_login', 'jobsearch_auth_owner', 'MEMBER') THEN
        RAISE EXCEPTION 'application roles must not inherit trusted authentication privileges';
    END IF;
    -- neon: the temporary membership must be gone before this migration commits.
    IF EXISTS (SELECT 1 FROM pg_auth_members m
                WHERE m.roleid = 'jobsearch_auth_owner'::regrole AND m.member = CURRENT_USER::regrole
                  AND (m.inherit_option OR m.set_option)) THEN
        RAISE EXCEPTION 'the migration role still holds a usable membership in jobsearch_auth_owner';
    END IF;
END $$;
