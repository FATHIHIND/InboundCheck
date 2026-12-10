-- PR-SEC-01 RED baseline (read-only). Runs after a baseline replay and records
-- the client-role privileges on public.profiles BEFORE M1. Catalog evidence
-- only: relacl through aclexplode, and per-column ACLs through attacl.
-- Nothing here changes state.
SELECT json_build_object(
  'profiles_exists', to_regclass('public.profiles') IS NOT NULL,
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
