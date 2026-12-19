-- Password credentials and hashed, revocable browser sessions. Raw session tokens
-- are returned once to the caller and are never persisted.
CREATE TABLE user_credentials (
    user_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    password_hash text NOT NULL,
    activated_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE auth_sessions (
    token_hash text PRIMARY KEY CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_hash text NOT NULL CHECK (csrf_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX auth_sessions_user_idx ON auth_sessions(user_id, expires_at);
CREATE TABLE oidc_identities (
    issuer text NOT NULL,
    subject text NOT NULL,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (issuer, subject)
);
REVOKE ALL ON user_credentials, auth_sessions, oidc_identities FROM PUBLIC;

-- Narrow, security-definer account operations let the non-owner API role perform
-- authentication without granting it broad access to identity or tenant tables.
CREATE FUNCTION auth_register(p_email text, p_name text, p_hash text, p_token_hash text,
                              p_csrf_hash text, p_expiry timestamptz)
RETURNS TABLE(user_id uuid, org_id uuid) LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp AS $$
DECLARE u uuid; o uuid;
BEGIN
  INSERT INTO users(email, display_name, status) VALUES (lower(trim(p_email)), p_name, 'active') RETURNING id INTO u;
  INSERT INTO user_credentials(user_id, password_hash, activated_at) VALUES (u, p_hash, now());
  INSERT INTO organizations(name) VALUES (coalesce(nullif(trim(p_name), ''), 'Personal workspace')) RETURNING id INTO o;
  INSERT INTO organization_members(org_id, user_id, role) VALUES (o, u, 'owner');
  INSERT INTO auth_sessions(token_hash, user_id, csrf_hash, expires_at) VALUES (p_token_hash, u, p_csrf_hash, p_expiry);
  RETURN QUERY SELECT u, o;
END $$;
CREATE FUNCTION auth_lookup(p_email text) RETURNS TABLE(user_id uuid, password_hash text, status text)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
 SELECT u.id, c.password_hash, u.status FROM users u JOIN user_credentials c ON c.user_id=u.id
 WHERE lower(u.email)=lower(trim(p_email)) AND c.activated_at IS NOT NULL
$$;
CREATE FUNCTION auth_create_session(p_user uuid, p_token text, p_csrf text, p_expiry timestamptz)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
 INSERT INTO auth_sessions(token_hash,user_id,csrf_hash,expires_at)
 SELECT p_token,p_user,p_csrf,p_expiry FROM users WHERE id=p_user AND status='active';
 RETURN FOUND;
END $$;
CREATE FUNCTION auth_session_user(p_token text) RETURNS uuid
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
 SELECT s.user_id FROM auth_sessions s JOIN users u ON u.id=s.user_id
 WHERE s.token_hash=p_token AND s.revoked_at IS NULL AND s.expires_at>now() AND u.status='active'
$$;
CREATE FUNCTION auth_revoke_session(p_token text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
 UPDATE auth_sessions SET revoked_at=now() WHERE token_hash=p_token AND revoked_at IS NULL
$$;
REVOKE ALL ON FUNCTION auth_register(text,text,text,text,text,timestamptz), auth_lookup(text),
 auth_create_session(uuid,text,text,timestamptz), auth_session_user(text), auth_revoke_session(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_register(text,text,text,text,text,timestamptz), auth_lookup(text),
 auth_create_session(uuid,text,text,timestamptz), auth_session_user(text), auth_revoke_session(text) TO jobsearch_app;
