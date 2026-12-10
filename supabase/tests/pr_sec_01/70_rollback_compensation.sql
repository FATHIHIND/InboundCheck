-- A caught provisioning error must not reintroduce unsafe signup behavior or
-- change the service-only RPC ACL. This runs only in the disposable harness.
DO $$
DECLARE
    v_trigger_source text;
BEGIN
    BEGIN
        PERFORM public.provision_neutral_profile_internal(
            NULL, NULL, '{}'::jsonb, clock_timestamp()
        );
        RAISE EXCEPTION 'rollback check: invalid provisioning unexpectedly succeeded';
    EXCEPTION
        WHEN OTHERS THEN
            IF SQLERRM = 'rollback check: invalid provisioning unexpectedly succeeded' THEN
                RAISE;
            END IF;
            IF SQLERRM <> 'PR-SEC-01 M2 requires an auth user id and creation time' THEN
                RAISE EXCEPTION 'rollback check: unexpected provisioning error: %', SQLERRM;
            END IF;
    END;

    SELECT pg_get_functiondef('public.handle_new_user()'::regprocedure)
      INTO v_trigger_source;
    IF v_trigger_source ILIKE '%DELETE FROM public.profiles%' THEN
        RAISE EXCEPTION 'rollback check: trigger contains destructive profile deletion';
    END IF;
    IF has_table_privilege('authenticated', 'public.profiles', 'INSERT') THEN
        RAISE EXCEPTION 'rollback check: authenticated regained profile INSERT';
    END IF;
    IF has_table_privilege('anon', 'public.profiles', 'SELECT,INSERT,UPDATE,DELETE') THEN
        RAISE EXCEPTION 'rollback check: anon regained profile table access';
    END IF;
    IF has_column_privilege('authenticated', 'public.profiles', 'tier', 'UPDATE')
       OR has_column_privilege('authenticated', 'public.profiles', 'subscription_tier', 'UPDATE')
       OR has_column_privilege('authenticated', 'public.profiles', 'stripe_customer_id', 'UPDATE') THEN
        RAISE EXCEPTION 'rollback check: authenticated regained billing column UPDATE';
    END IF;
    IF has_function_privilege('anon', 'public.provision_neutral_profile(uuid)', 'EXECUTE')
       OR has_function_privilege('authenticated', 'public.provision_neutral_profile(uuid)', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.provision_neutral_profile(uuid)', 'EXECUTE') THEN
        RAISE EXCEPTION 'rollback check: service entrypoint ACL changed';
    END IF;
END;
$$;
