-- Run only on profile-scoped baseline C after applying the pinned PR #1
-- variant on either side of M1+M2. No production database is used.
DO $$
DECLARE
    v_trigger_source text;
BEGIN
    IF to_regclass('public.profiles') IS NULL THEN
        RAISE EXCEPTION 'ordering check: public.profiles is missing';
    END IF;
    IF to_regclass('public.notification_outbox') IS NULL THEN
        RAISE EXCEPTION 'ordering check: PR #1 notification_outbox is missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_proc
         WHERE oid = 'public.provision_neutral_profile(uuid)'::regprocedure
           AND prosecdef
    ) THEN
        RAISE EXCEPTION 'ordering check: M2 service entrypoint is missing or not SECURITY DEFINER';
    END IF;
    SELECT pg_get_functiondef('public.handle_new_user()'::regprocedure)
      INTO v_trigger_source;
    IF v_trigger_source ILIKE '%DELETE FROM public.profiles%' THEN
        RAISE EXCEPTION 'ordering check: destructive profile deletion was restored';
    END IF;
    IF has_function_privilege('anon', 'public.provision_neutral_profile(uuid)', 'EXECUTE')
       OR has_function_privilege('authenticated', 'public.provision_neutral_profile(uuid)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.provision_neutral_profile(uuid)', 'EXECUTE') THEN
        RAISE EXCEPTION 'ordering check: M2 service entrypoint ACL changed';
    END IF;
END;
$$;
