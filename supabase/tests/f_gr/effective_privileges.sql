-- Read-only catalog and effective privilege snapshot for the two worker tables.
SELECT jsonb_object_agg(c.relname, jsonb_build_object(
  'rls', c.relrowsecurity,
  'relacl_text', c.relacl::text,
  'attacl_text', (SELECT coalesce(jsonb_agg(a.attacl::text ORDER BY a.attnum), '[]'::jsonb)
    FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0
      AND NOT a.attisdropped AND a.attacl IS NOT NULL),
  'policies', (SELECT coalesce(jsonb_agg(jsonb_build_object(
      'name', p.polname, 'command', p.polcmd,
      'using', pg_get_expr(p.polqual, p.polrelid),
      'check', pg_get_expr(p.polwithcheck, p.polrelid)) ORDER BY p.polname), '[]'::jsonb)
    FROM pg_policy p WHERE p.polrelid = c.oid),
  'direct_client_acl_count', (SELECT count(*) FROM aclexplode(c.relacl) acl
    WHERE acl.grantee IN (0, 'anon'::regrole, 'authenticated'::regrole)),
  'direct_client_column_acl_count', (SELECT count(*)
    FROM pg_attribute a, aclexplode(a.attacl) acl
    WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
      AND acl.grantee IN (0, 'anon'::regrole, 'authenticated'::regrole)),
  'anon', (SELECT coalesce(jsonb_agg(v.privilege_type ORDER BY v.privilege_type), '[]'::jsonb)
    FROM (SELECT DISTINCT privilege_type FROM aclexplode(acldefault('r', 10::oid))) v
    WHERE has_table_privilege('anon', c.oid, v.privilege_type)),
  'authenticated', (SELECT coalesce(jsonb_agg(v.privilege_type ORDER BY v.privilege_type), '[]'::jsonb)
    FROM (SELECT DISTINCT privilege_type FROM aclexplode(acldefault('r', 10::oid))) v
    WHERE has_table_privilege('authenticated', c.oid, v.privilege_type)),
  'service_role', (SELECT coalesce(jsonb_agg(v.privilege_type ORDER BY v.privilege_type), '[]'::jsonb)
    FROM (SELECT DISTINCT privilege_type FROM aclexplode(acldefault('r', 10::oid))) v
    WHERE has_table_privilege('service_role', c.oid, v.privilege_type)),
  'anon_column', has_any_column_privilege('anon', c.oid, 'SELECT,INSERT,UPDATE,REFERENCES'),
  'authenticated_column', has_any_column_privilege('authenticated', c.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
))
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname IN ('notification_outbox', 'delivery_failure_events')
  AND c.relkind = 'r';
