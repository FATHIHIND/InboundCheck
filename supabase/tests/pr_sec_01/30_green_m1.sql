-- PR-SEC-01 GREEN (post-M1) observation (read-only). Same JSON shape as
-- 20_red_baseline.sql plus the row level security state, so a harness cell can
-- compare the pre-M1 and post-M1 states with the same matcher. Catalog evidence
-- only: relacl and attacl through aclexplode, plus effective column privileges.
-- The harness (the m1.* cells) runs this file twice per container: once after
-- the baseline replay and once after M1 is applied, and compares the results.
-- Nothing here changes state.
SELECT json_build_object(
  'profiles_exists', to_regclass('public.profiles') IS NOT NULL,
  'rls_enabled', (SELECT relrowsecurity FROM pg_class WHERE oid = 'public.profiles'::regclass),
  'policy_count', (SELECT count(*) FROM pg_policy WHERE polrelid = 'public.profiles'::regclass),
  'policies', (SELECT COALESCE(json_agg(polname ORDER BY polname), '[]'::json) FROM pg_policy WHERE polrelid = 'public.profiles'::regclass),
  'table_acl', (
    SELECT COALESCE(json_object_agg(g.grantee, g.privs), '{}'::json)
    FROM (
      SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
             json_agg(a.privilege_type ORDER BY a.privilege_type) AS privs
      FROM pg_class c, aclexplode(c.relacl) a
      WHERE c.oid = 'public.profiles'::regclass
        AND (a.grantee = 0 OR a.grantee::regrole::text IN ('anon', 'authenticated', 'service_role'))
      GROUP BY 1
    ) g
  ),
  'column_acl', (
    SELECT COALESCE(json_object_agg(g.grantee, g.cols), '{}'::json)
    FROM (
      SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
             json_agg(att.attname || ':' || a.privilege_type ORDER BY att.attname, a.privilege_type) AS cols
      FROM pg_attribute att, aclexplode(att.attacl) a
      WHERE att.attrelid = 'public.profiles'::regclass
        AND att.attnum > 0
        AND NOT att.attisdropped
        AND att.attacl IS NOT NULL
        AND (a.grantee = 0 OR a.grantee::regrole::text IN ('anon', 'authenticated', 'service_role'))
      GROUP BY 1
    ) g
  ),
  'effective_update_columns', (
    SELECT COALESCE(json_object_agg(r.rolname, r.cols), '{}'::json)
    FROM (
      SELECT ro.rolname,
             (SELECT json_agg(att.attname ORDER BY att.attname)
              FROM pg_attribute att
              WHERE att.attrelid = 'public.profiles'::regclass
                AND att.attnum > 0
                AND NOT att.attisdropped
                AND has_column_privilege(ro.rolname, 'public.profiles', att.attname, 'UPDATE')) AS cols
      FROM pg_roles ro
      WHERE ro.rolname IN ('anon', 'authenticated')
    ) r
  )
);
