-- DRAFT (not in repo): F-GR forward migration. Revokes every client privilege on the worker tables.
-- Forward-only. Never restore unsafe grants as rollback (see Change Set rollback strategy).
BEGIN;

REVOKE ALL ON TABLE public.notification_outbox FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.delivery_failure_events FROM PUBLIC, anon, authenticated;

DO $$
DECLARE r record;
BEGIN
  -- Table-level REVOKE does not remove column-level ACLs; clear them explicitly.
  FOR r IN
    SELECT c.relname, a.attname
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    WHERE n.nspname = 'public'
      AND c.relname IN ('notification_outbox', 'delivery_failure_events')
      AND a.attacl IS NOT NULL
  LOOP
    EXECUTE format('REVOKE ALL (%I) ON TABLE public.%I FROM PUBLIC, anon, authenticated', r.attname, r.relname);
  END LOOP;

  -- Fail closed: no client role may retain any table or column privilege. The privilege list comes from the server
  -- itself (acldefault), so each privilege is checked separately and server-specific ones (PG17 MAINTAIN) are covered.
  IF EXISTS (
    SELECT 1
    FROM (VALUES ('anon'), ('authenticated')) AS x(role_name),
         (VALUES ('public.notification_outbox'), ('public.delivery_failure_events')) AS t(tbl),
         aclexplode(acldefault('r', 10::oid)) AS p
    WHERE has_table_privilege(x.role_name, t.tbl::regclass, p.privilege_type)
       OR has_any_column_privilege(x.role_name, t.tbl::regclass, 'SELECT,INSERT,UPDATE,REFERENCES')
  ) THEN
    RAISE EXCEPTION 'F-GR post-condition failed: anon/authenticated retain a privilege on the worker tables';
  END IF;

  -- Fail closed: the backend/worker identity must keep what it needs.
  IF EXISTS (
    SELECT 1
    FROM (VALUES ('public.notification_outbox'), ('public.delivery_failure_events')) AS t(tbl),
         (VALUES ('SELECT'), ('INSERT'), ('UPDATE')) AS p(priv)
    WHERE NOT has_table_privilege('service_role', t.tbl::regclass, p.priv)
  ) THEN
    RAISE EXCEPTION 'F-GR post-condition failed: service_role lost a required privilege (SELECT, INSERT or UPDATE)';
  END IF;
END
$$;

COMMIT;
