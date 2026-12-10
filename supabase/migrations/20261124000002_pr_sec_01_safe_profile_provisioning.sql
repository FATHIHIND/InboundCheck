-- ============================================================================
-- Migration 20261124000002: PR-SEC-01 M2 - safe neutral profile provisioning
--
-- Replaces the destructive auth trigger with owner-executed provisioning that
-- never changes an existing profile. The service entrypoint accepts only an
-- auth user id and reads the authoritative email, metadata and creation time
-- from auth.users. User metadata is used only for bounded display fields.
--
-- No billing, entitlement, API-key or Shopify field is accepted from metadata.
-- Existing profiles (including their billing state and child rows) are kept.
-- Email collisions preserve the existing owner and use a deterministic,
-- reserved-domain placeholder for the new profile.
--
-- Operations: never stamp this file as applied through ledger reconciliation.
-- Apply only through the separately authorized operator procedure.
-- ============================================================================

BEGIN;

SET LOCAL lock_timeout = '3s';

DO $$
BEGIN
    IF NOT has_schema_privilege(current_user, 'auth', 'USAGE')
       OR NOT has_table_privilege(current_user, 'auth.users', 'SELECT') THEN
        RAISE EXCEPTION 'PR-SEC-01 M2 precondition failed: migration owner cannot read auth.users';
    END IF;
END
$$;

CREATE OR REPLACE FUNCTION public.provision_neutral_profile_internal(
    p_user_id uuid,
    p_email text,
    p_metadata jsonb,
    p_created_at timestamptz
)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET lock_timeout = '3s'
SET statement_timeout = '5s'
AS $$
DECLARE
    v_email text;
    v_placeholder text;
    v_full_name text;
    v_avatar_url text;
    v_company_name text;
    v_inserted uuid;
    v_email_conflict boolean := false;
BEGIN
    IF p_user_id IS NULL OR p_created_at IS NULL THEN
        RAISE EXCEPTION 'PR-SEC-01 M2 requires an auth user id and creation time';
    END IF;

    v_full_name := left(
        coalesce(p_metadata ->> 'full_name', p_metadata ->> 'name'),
        255
    );
    v_avatar_url := left(
        coalesce(p_metadata ->> 'avatar_url', p_metadata ->> 'picture'),
        255
    );
    v_company_name := left(p_metadata ->> 'company_name', 255);
    v_placeholder := p_user_id::text || '@unassigned.inboundcheck.invalid';

    IF p_email IS NOT NULL THEN
        INSERT INTO public.profiles (
            id, email, full_name, avatar_url, company_name, trial_ends_at
        )
        VALUES (
            p_user_id, p_email, v_full_name, v_avatar_url, v_company_name,
            p_created_at + interval '3 days'
        )
        ON CONFLICT DO NOTHING
        RETURNING id INTO v_inserted;

        IF v_inserted IS NOT NULL THEN
            RETURN 'created';
        END IF;

        IF EXISTS (SELECT 1 FROM public.profiles WHERE id = p_user_id) THEN
            RETURN 'exists';
        END IF;
        v_email_conflict := true;
    END IF;

    INSERT INTO public.profiles (
        id, email, full_name, avatar_url, company_name, trial_ends_at
    )
    VALUES (
        p_user_id, v_placeholder, v_full_name, v_avatar_url, v_company_name,
        p_created_at + interval '3 days'
    )
    ON CONFLICT (id) DO NOTHING
    RETURNING id INTO v_inserted;

    IF v_inserted IS NOT NULL THEN
        IF v_email_conflict THEN
            RETURN 'email_conflict';
        END IF;
        RETURN 'created';
    END IF;

    IF EXISTS (SELECT 1 FROM public.profiles WHERE id = p_user_id) THEN
        RETURN 'exists';
    END IF;

    RAISE EXCEPTION 'PR-SEC-01 M2 could not create a neutral profile for user %', p_user_id;
END;
$$;

ALTER FUNCTION public.provision_neutral_profile_internal(uuid, text, jsonb, timestamptz) OWNER TO postgres;
REVOKE ALL ON FUNCTION public.provision_neutral_profile_internal(uuid, text, jsonb, timestamptz)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.provision_neutral_profile(p_user_id uuid)
RETURNS TABLE(out_outcome text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET lock_timeout = '3s'
SET statement_timeout = '5s'
AS $$
DECLARE
    v_user_id uuid;
    v_email text;
    v_metadata jsonb;
    v_created_at timestamptz;
BEGIN
    SELECT u.id, u.email, u.raw_user_meta_data, u.created_at
      INTO v_user_id, v_email, v_metadata, v_created_at
      FROM auth.users AS u
     WHERE u.id = p_user_id;

    IF NOT FOUND THEN
        RETURN QUERY SELECT 'no_auth_user'::text;
        RETURN;
    END IF;

    RETURN QUERY
    SELECT public.provision_neutral_profile_internal(
        v_user_id, v_email, v_metadata, v_created_at
    );
END;
$$;

ALTER FUNCTION public.provision_neutral_profile(uuid) OWNER TO postgres;
REVOKE ALL ON FUNCTION public.provision_neutral_profile(uuid)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.provision_neutral_profile(uuid) TO service_role;

CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    PERFORM public.provision_neutral_profile_internal(
        NEW.id, NEW.email, NEW.raw_user_meta_data, NEW.created_at
    );
    RETURN NEW;
EXCEPTION
    WHEN QUERY_CANCELED THEN
        RAISE WARNING 'handle_new_user neutral provisioning canceled for user %, SQLSTATE %', NEW.id, SQLSTATE;
        RETURN NEW;
    WHEN OTHERS THEN
        RAISE WARNING 'handle_new_user neutral provisioning failed for user %, SQLSTATE %', NEW.id, SQLSTATE;
        RETURN NEW;
END;
$$;

ALTER FUNCTION public.handle_new_user() OWNER TO postgres;
REVOKE ALL ON FUNCTION public.handle_new_user() FROM PUBLIC, anon, authenticated, service_role;

-- PR-SEC-01 M2 ACL VERIFY BEGIN
DO $$
DECLARE
    v_proc regprocedure;
    v_public_execute boolean;
BEGIN
    FOREACH v_proc IN ARRAY ARRAY[
        'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)'::regprocedure,
        'public.provision_neutral_profile(uuid)'::regprocedure,
        'public.handle_new_user()'::regprocedure
    ] LOOP
        SELECT EXISTS (
            SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
            WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE'
        ) INTO v_public_execute FROM pg_proc p WHERE p.oid = v_proc;
        IF v_public_execute
           OR has_function_privilege('anon', v_proc, 'EXECUTE')
           OR has_function_privilege('authenticated', v_proc, 'EXECUTE') THEN
            RAISE EXCEPTION 'PR-SEC-01 M2 ACL verification failed for %: client EXECUTE', v_proc;
        END IF;
    END LOOP;
    IF has_function_privilege('service_role',
        'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)', 'EXECUTE')
       OR has_function_privilege('service_role', 'public.handle_new_user()', 'EXECUTE')
       OR NOT has_function_privilege('service_role', 'public.provision_neutral_profile(uuid)', 'EXECUTE') THEN
        RAISE EXCEPTION 'PR-SEC-01 M2 ACL verification failed: service_role matrix';
    END IF;
END;
$$;
-- PR-SEC-01 M2 ACL VERIFY END

COMMIT;
