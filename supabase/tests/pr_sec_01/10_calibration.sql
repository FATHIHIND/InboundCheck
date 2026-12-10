-- PR-SEC-01 harness calibration (read-only). Runs on a fresh Supabase image
-- before any migration is replayed. Emits one JSON document; the wrapper
-- asserts on it. Nothing here changes state.
SELECT json_build_object(
  'server_version_num', current_setting('server_version_num')::int,
  'postgres_superuser', (SELECT rolsuper FROM pg_roles WHERE rolname = 'postgres'),
  'client_roles', (SELECT json_agg(rolname ORDER BY rolname) FROM pg_roles WHERE rolname IN ('anon', 'authenticated', 'service_role')),
  'auth_users', to_regclass('auth.users') IS NOT NULL,
  'auth_uid', to_regprocedure('auth.uid()') IS NOT NULL,
  'gen_random_bytes_resolves', to_regprocedure('extensions.gen_random_bytes(integer)') IS NOT NULL,
  'trusted_extensions', (SELECT json_agg(DISTINCT name) FROM pg_available_extension_versions WHERE name IN ('pgcrypto', 'uuid-ossp', 'pg_trgm') AND trusted),
  -- Default table privileges that tables created by the replay role (postgres)
  -- in schema public inherit for the client roles. This is the premise behind
  -- the RED expectations: anon receives its table access from these defaults,
  -- not from any statement in the baseline migrations.
  'default_acl', (
    SELECT COALESCE(json_object_agg(g.grantee, g.privs), '{}'::json)
    FROM (
      SELECT a.grantee::regrole::text AS grantee, json_agg(DISTINCT a.privilege_type) AS privs
      FROM pg_default_acl d, aclexplode(d.defaclacl) a
      WHERE d.defaclrole = 'postgres'::regrole
        AND d.defaclobjtype = 'r'
        AND d.defaclnamespace IN (0, 'public'::regnamespace)
        AND a.grantee::regrole::text IN ('anon', 'authenticated', 'service_role')
      GROUP BY 1
    ) g
  )
);
