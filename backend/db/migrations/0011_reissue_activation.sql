-- A new verification link for an account that registered but never verified its address.
-- Forward-only. Without it, an address whose 24-hour link expired could never be used again:
-- the account stays disabled and the email address is unique.
--
-- Only accounts that were never activated qualify (a platform administrator's deactivation
-- keeps activated_at, so it is never undone here). Every earlier link of the account stops
-- working, and the password chosen at registration is kept: a second registration of the
-- same address never replaces it, so nobody can set the password of an account whose
-- mailbox they do not control.

CREATE FUNCTION auth_reissue_activation(p_email text, p_activation_hash text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE u uuid;
BEGIN
 IF p_activation_hash IS NULL OR p_activation_hash !~ '^[0-9a-f]{64}$' THEN RETURN false; END IF;
 SELECT us.id INTO u FROM users us JOIN user_credentials c ON c.user_id = us.id
  WHERE us.email = lower(trim(p_email)) AND us.status = 'disabled' AND c.activated_at IS NULL
  FOR UPDATE OF us;
 IF u IS NULL THEN RETURN false; END IF;
 UPDATE auth_activation_tokens SET expires_at = now()
  WHERE user_id = u AND used_at IS NULL AND expires_at > now();
 INSERT INTO auth_activation_tokens(token_hash, user_id, expires_at)
 VALUES (p_activation_hash, u, now() + interval '24 hours');
 RETURN true;
END $$;
ALTER FUNCTION auth_reissue_activation(text, text) OWNER TO jobsearch_auth_owner;
REVOKE ALL ON FUNCTION auth_reissue_activation(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION auth_reissue_activation(text, text) TO jobsearch_auth_login;

-- Fail the migration unless the result is exactly as intended.
DO $$
DECLARE bad text;
BEGIN
    IF (SELECT proowner FROM pg_proc WHERE oid = 'auth_reissue_activation(text,text)'::regprocedure)
           <> 'jobsearch_auth_owner'::regrole
       OR NOT (SELECT 'search_path=pg_catalog, public, pg_temp' = ANY (coalesce(proconfig, ARRAY[]::text[]))
                 FROM pg_proc WHERE oid = 'auth_reissue_activation(text,text)'::regprocedure) THEN
        RAISE EXCEPTION 'unsafe owner or search_path on auth_reissue_activation';
    END IF;
    SELECT string_agg(coalesce(pg_get_userbyid(a.grantee), 'PUBLIC'), ', ') INTO bad
      FROM pg_catalog.pg_proc p, aclexplode(p.proacl) a
     WHERE p.oid = 'auth_reissue_activation(text,text)'::regprocedure
       AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner
       AND a.grantee <> 'jobsearch_auth_login'::regrole;
    IF bad IS NOT NULL OR NOT has_function_privilege('jobsearch_auth_login', 'auth_reissue_activation(text,text)', 'EXECUTE') THEN
        RAISE EXCEPTION 'auth_reissue_activation has unexpected grantees: %', coalesce(bad, 'jobsearch_auth_login is missing');
    END IF;
END $$;
