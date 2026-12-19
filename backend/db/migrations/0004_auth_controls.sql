-- Application roles are distinct from the established membership roles. The API
-- always enforces both; no legacy membership permission is reinterpreted.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
-- Expired sessions must remain valid historical rows after their expiry time.
ALTER TABLE auth_sessions DROP CONSTRAINT auth_sessions_check;
ALTER TABLE organization_members ADD COLUMN app_role text NOT NULL DEFAULT 'legacy'
    CHECK (app_role IN ('candidate','recruiter','organization_admin','legacy'));
CREATE TABLE platform_administrators (
    user_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    granted_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE auth_login_attempts (
    bucket_key text NOT NULL CHECK (bucket_key ~ '^[0-9a-f]{64}$'),
    attempted_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX auth_login_attempts_window_idx ON auth_login_attempts(bucket_key, attempted_at);
CREATE INDEX auth_login_attempts_cleanup_idx ON auth_login_attempts(attempted_at);
CREATE TABLE auth_oidc_states (
    state_hash text PRIMARY KEY CHECK (state_hash ~ '^[0-9a-f]{64}$'),
    nonce text NOT NULL,
    code_verifier text NOT NULL,
    browser_hash text NOT NULL CHECK (browser_hash ~ '^[0-9a-f]{64}$'),
    expires_at timestamptz NOT NULL
);
CREATE TABLE auth_activation_tokens (
    token_hash text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    used_at timestamptz
);
CREATE INDEX auth_activation_tokens_expiry_idx ON auth_activation_tokens(expires_at);
CREATE INDEX auth_oidc_states_expiry_idx ON auth_oidc_states(expires_at);
REVOKE ALL ON platform_administrators, auth_login_attempts, auth_oidc_states, auth_activation_tokens FROM PUBLIC;

CREATE FUNCTION app_org_app_role(p_user uuid, p_org uuid) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
 SELECT m.app_role FROM organization_members m
 JOIN users u ON u.id=m.user_id AND u.status='active'
 JOIN organizations o ON o.id=m.org_id AND o.status='active'
 WHERE m.user_id=p_user AND m.org_id=p_org
$$;
CREATE FUNCTION app_is_platform_admin(p_user uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
 SELECT EXISTS (SELECT 1 FROM platform_administrators p JOIN users u ON u.id=p.user_id
                WHERE p.user_id=p_user AND u.status='active')
$$;
CREATE FUNCTION auth_rate_limit(p_key text, p_limit integer, p_window_seconds integer)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE n integer;
BEGIN
 DELETE FROM auth_login_attempts WHERE attempted_at < now()-interval '24 hours';
 IF p_key !~ '^[0-9a-f]{64}$' OR p_limit < 1 OR p_window_seconds < 1 THEN RETURN false; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(p_key, 0));
 DELETE FROM auth_login_attempts WHERE bucket_key=p_key
   AND attempted_at < now() - make_interval(secs => p_window_seconds);
 SELECT count(*) INTO n FROM auth_login_attempts WHERE bucket_key=p_key
   AND attempted_at >= now() - make_interval(secs => p_window_seconds);
 IF n >= p_limit THEN RETURN false; END IF;
 INSERT INTO auth_login_attempts(bucket_key) VALUES (p_key);
 RETURN true;
END $$;
CREATE FUNCTION auth_store_oidc_state(p_state text, p_nonce text, p_verifier text, p_browser text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
 DELETE FROM auth_oidc_states WHERE expires_at <= now();
 INSERT INTO auth_oidc_states(state_hash,nonce,code_verifier,browser_hash,expires_at)
 VALUES (p_state,p_nonce,p_verifier,p_browser,now()+interval '10 minutes');
END $$;
CREATE FUNCTION auth_consume_oidc_state(p_state text, p_browser text)
RETURNS TABLE(nonce text,code_verifier text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
 RETURN QUERY DELETE FROM auth_oidc_states s WHERE s.state_hash=p_state AND s.browser_hash=p_browser
   AND s.expires_at>now() RETURNING s.nonce,s.code_verifier;
END $$;
CREATE FUNCTION auth_register_pending(p_email text,p_name text,p_hash text,p_activation_hash text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid;
BEGIN
 INSERT INTO users(email,display_name,status) VALUES(lower(trim(p_email)),p_name,'disabled') RETURNING id INTO u;
 INSERT INTO user_credentials(user_id,password_hash,activated_at) VALUES(u,p_hash,NULL);
 INSERT INTO auth_activation_tokens(token_hash,user_id,expires_at)
 VALUES(p_activation_hash,u,now()+interval '24 hours');
 RETURN u;
END $$;
CREATE FUNCTION auth_activate(p_hash text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid; display text; o uuid;
BEGIN
 UPDATE auth_activation_tokens SET used_at=now() WHERE token_hash=p_hash AND used_at IS NULL
   AND expires_at>now() RETURNING user_id INTO u;
 IF u IS NULL THEN RETURN NULL; END IF;
 SELECT display_name INTO display FROM users WHERE id=u;
 UPDATE user_credentials SET activated_at=now(),updated_at=now() WHERE user_id=u;
 UPDATE users SET status='active',updated_at=now() WHERE id=u AND status='disabled';
 IF NOT FOUND THEN RETURN NULL; END IF;
 INSERT INTO organizations(name) VALUES(coalesce(nullif(trim(display),''),'Personal workspace')) RETURNING id INTO o;
 INSERT INTO organization_members(org_id,user_id,role,app_role) VALUES(o,u,'owner','candidate');
 RETURN o;
END $$;
CREATE FUNCTION auth_oidc_identity(p_issuer text,p_subject text,p_email text,p_name text)
RETURNS TABLE(user_id uuid,created boolean) LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid; o uuid;
BEGIN
 SELECT oi.user_id INTO u FROM oidc_identities oi WHERE oi.issuer=p_issuer AND oi.subject=p_subject;
 IF u IS NOT NULL THEN RETURN QUERY SELECT u,false; RETURN; END IF;
 IF EXISTS(SELECT 1 FROM users WHERE lower(email)=lower(trim(p_email))) THEN
   RAISE EXCEPTION 'identity_conflict' USING ERRCODE='23505';
 END IF;
 INSERT INTO users(email,display_name,status) VALUES(lower(trim(p_email)),p_name,'active') RETURNING id INTO u;
 INSERT INTO user_credentials(user_id,password_hash,activated_at) VALUES(u,'!oidc!',now());
 INSERT INTO organizations(name) VALUES(coalesce(nullif(trim(p_name),''),'Personal workspace')) RETURNING id INTO o;
 INSERT INTO organization_members(org_id,user_id,role,app_role) VALUES(o,u,'owner','candidate');
 INSERT INTO oidc_identities(issuer,subject,user_id) VALUES(p_issuer,p_subject,u);
 RETURN QUERY SELECT u,true;
END $$;
CREATE FUNCTION auth_set_account_status(p_actor uuid,p_user uuid,p_status text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE changed boolean;
BEGIN
 IF NOT EXISTS(SELECT 1 FROM platform_administrators p JOIN users u ON u.id=p.user_id
               WHERE p.user_id=p_actor AND u.status='active') THEN RETURN false; END IF;
 IF p_status NOT IN ('active','disabled') THEN RETURN false; END IF;
 UPDATE users SET status=p_status,updated_at=now() WHERE id=p_user;
 changed := FOUND;
 IF NOT changed THEN RETURN false; END IF;
 IF p_status='disabled' THEN UPDATE auth_sessions SET revoked_at=now() WHERE user_id=p_user AND revoked_at IS NULL; END IF;
 RETURN changed;
END $$;
CREATE FUNCTION auth_set_org_role(p_actor uuid,p_org uuid,p_user uuid,p_app_role text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE member_role text;
BEGIN
 IF p_app_role NOT IN ('candidate','recruiter','organization_admin') THEN RETURN false; END IF;
 SELECT role INTO member_role FROM organization_members WHERE org_id=p_org AND user_id=p_actor;
 IF member_role NOT IN ('owner','admin') OR app_org_app_role(p_actor,p_org) IS DISTINCT FROM 'organization_admin' THEN RETURN false; END IF;
 UPDATE organization_members SET app_role=p_app_role WHERE org_id=p_org AND user_id=p_user;
 RETURN FOUND;
END $$;
CREATE FUNCTION auth_session_csrf(p_session text,p_csrf text) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
 SELECT EXISTS(SELECT 1 FROM auth_sessions WHERE token_hash=p_session AND csrf_hash=p_csrf
   AND revoked_at IS NULL AND expires_at>now())
$$;
CREATE FUNCTION auth_user_orgs(p_user uuid)
RETURNS TABLE(organization_id uuid,organization_name text,membership_role text,application_role text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
 SELECT o.id,o.name,m.role,m.app_role FROM organization_members m
 JOIN organizations o ON o.id=m.org_id AND o.status='active'
 JOIN users u ON u.id=m.user_id AND u.status='active'
 WHERE m.user_id=p_user ORDER BY m.created_at,o.id
$$;

-- Registration now requires the one-time synthetic activation token. Retire the
-- earlier function that created active accounts and sessions immediately.
REVOKE EXECUTE ON FUNCTION auth_register(text,text,text,text,text,timestamptz) FROM jobsearch_app;
REVOKE ALL ON FUNCTION auth_revoke_session(text) FROM PUBLIC, jobsearch_app;
DROP FUNCTION auth_revoke_session(text);
CREATE FUNCTION auth_revoke_session(p_token text,p_user uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
 UPDATE auth_sessions SET revoked_at=now() WHERE token_hash=p_token AND user_id=p_user AND revoked_at IS NULL
$$;
ALTER FUNCTION auth_register(text,text,text,text,text,timestamptz) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION auth_lookup(text) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION auth_create_session(uuid,text,text,timestamptz) SET search_path = pg_catalog, public, pg_temp;
ALTER FUNCTION auth_session_user(text) SET search_path = pg_catalog, public, pg_temp;

REVOKE ALL ON FUNCTION app_org_app_role(uuid,uuid),app_is_platform_admin(uuid),auth_rate_limit(text,integer,integer),
 auth_store_oidc_state(text,text,text,text),auth_consume_oidc_state(text,text),auth_register_pending(text,text,text,text),
 auth_revoke_session(text,uuid),auth_activate(text),auth_oidc_identity(text,text,text,text),auth_set_account_status(uuid,uuid,text),
 auth_set_org_role(uuid,uuid,uuid,text),auth_session_csrf(text,text),auth_user_orgs(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION app_org_app_role(uuid,uuid),app_is_platform_admin(uuid),auth_rate_limit(text,integer,integer),
 auth_store_oidc_state(text,text,text,text),auth_consume_oidc_state(text,text),auth_register_pending(text,text,text,text),
 auth_revoke_session(text,uuid),auth_activate(text),auth_oidc_identity(text,text,text,text),auth_set_account_status(uuid,uuid,text),
 auth_set_org_role(uuid,uuid,uuid,text),auth_session_csrf(text,text),auth_user_orgs(uuid) TO jobsearch_app;
