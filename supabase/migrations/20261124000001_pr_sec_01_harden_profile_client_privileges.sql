-- =====================================================================
-- Migration 20261124000001: PR-SEC-01 M1 - client privileges on public.profiles
-- Purpose: end the client-role privilege escalation path on public.profiles.
--   public.profiles holds entitlement and billing columns. Client roles must
--   not be able to insert a profile row, write any column other than the three
--   profile-editing columns, or reach the table through default privileges.
--
-- End state (identical to the P0 client-table-boundaries variant for this table):
--   PUBLIC         : no table privileges, no column privileges
--   anon           : no table privileges, no column privileges
--   authenticated  : table SELECT only; column UPDATE on full_name, avatar_url,
--                    company_name only
--   service_role   : full table privileges (backend writers)
--   postgres       : owner
--
-- Scope: public.profiles only. No policy, trigger, function, column or data
--   change. Row level security stays enabled and every existing policy is kept;
--   without the table INSERT privilege the old own-row INSERT policy is inert
--   because the privilege check fails before any policy is evaluated.
-- Idempotent: every statement can be re-run. The privilege statements are not
--   named per privilege, so the same file runs on PostgreSQL 15 and 17
--   (PostgreSQL 17 adds MAINTAIN, which the blanket revoke covers).
-- Locking: SET LOCAL lock_timeout bounds the wait for the table lock.
-- Verification: the DO block at the end uses catalog ACLs (aclexplode on the
--   table ACL and the column ACLs) and the effective-privilege functions, which
--   include role membership. Any mismatch raises and the whole migration rolls
--   back.
-- Rollback: there is no automatic down path. A compensating action must
--   restore the privileges recorded before the run (see the PR-SEC-01 runbook);
--   it needs an explicit human decision because it widens client access.
-- Operations: never stamp this file as applied through ledger reconciliation.
--   Apply it by executing it, and record it with the CLI only after the
--   execution has been verified.
-- Run as: the table owner (postgres).
-- =====================================================================

BEGIN;

SET LOCAL lock_timeout = '3s';

-- 1. Table level: remove everything from the client roles and PUBLIC.
REVOKE ALL ON TABLE public.profiles FROM PUBLIC, anon, authenticated;

-- 2. Column level: a table revoke does not remove per-column entries, so clear
--    every column explicitly from the catalog.
DO $$
DECLARE
    v_col record;
BEGIN
    FOR v_col IN
        SELECT attname
        FROM pg_attribute
        WHERE attrelid = 'public.profiles'::regclass
          AND attnum > 0
          AND NOT attisdropped
    LOOP
        EXECUTE format('REVOKE ALL (%I) ON TABLE public.profiles FROM PUBLIC, anon, authenticated', v_col.attname);
    END LOOP;
END
$$;

-- 3. Restore the legitimate access.
GRANT SELECT ON TABLE public.profiles TO authenticated;
GRANT UPDATE (full_name, avatar_url, company_name) ON TABLE public.profiles TO authenticated;
GRANT ALL ON TABLE public.profiles TO postgres, service_role;

-- 4. Fail-closed verification (the whole migration rolls back on any mismatch).
DO $$
DECLARE
    v_rel      oid := 'public.profiles'::regclass;
    v_anon     oid;
    v_auth     oid;
    v_svc      oid;
    v_allowed  text[] := ARRAY['full_name', 'avatar_url', 'company_name'];
    v_bad      integer;
    v_priv     text;
BEGIN
    SELECT oid INTO v_anon FROM pg_roles WHERE rolname = 'anon';
    SELECT oid INTO v_auth FROM pg_roles WHERE rolname = 'authenticated';
    SELECT oid INTO v_svc FROM pg_roles WHERE rolname = 'service_role';
    IF v_anon IS NULL OR v_auth IS NULL OR v_svc IS NULL THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: a client role is missing';
    END IF;

    -- Row level security must still be on.
    IF NOT (SELECT relrowsecurity FROM pg_class WHERE oid = v_rel) THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: row level security is not enabled on public.profiles';
    END IF;

    -- Direct table ACL: nothing for PUBLIC or anon; authenticated holds SELECT only.
    SELECT count(*) INTO v_bad
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = v_rel
      AND (a.grantee = 0 OR a.grantee = v_anon
           OR (a.grantee = v_auth AND (a.privilege_type <> 'SELECT' OR a.is_grantable)));
    IF v_bad <> 0 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: % unexpected direct table ACL entries', v_bad;
    END IF;
    SELECT count(*) INTO v_bad
    FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = v_rel AND a.grantee = v_auth AND a.privilege_type = 'SELECT' AND NOT a.is_grantable;
    IF v_bad <> 1 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: authenticated must hold table SELECT';
    END IF;

    -- Direct column ACL: nothing for PUBLIC or anon; authenticated only UPDATE on the three columns.
    SELECT count(*) INTO v_bad
    FROM pg_attribute att, aclexplode(att.attacl) a
    WHERE att.attrelid = v_rel
      AND att.attnum > 0
      AND NOT att.attisdropped
      AND (a.grantee = 0 OR a.grantee = v_anon
           OR (a.grantee = v_auth AND (NOT (a.privilege_type = 'UPDATE' AND att.attname = ANY (v_allowed)) OR a.is_grantable)));
    IF v_bad <> 0 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: % unexpected direct column ACL entries', v_bad;
    END IF;
    SELECT count(*) INTO v_bad
    FROM pg_attribute att, aclexplode(att.attacl) a
    WHERE att.attrelid = v_rel
      AND att.attnum > 0
      AND NOT att.attisdropped
      AND a.grantee = v_auth
      AND a.privilege_type = 'UPDATE'
      AND NOT a.is_grantable
      AND att.attname = ANY (v_allowed);
    IF v_bad <> 3 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: authenticated must hold column UPDATE on exactly the three profile columns, found %', v_bad;
    END IF;

    -- Inherited table access: follow role membership from anon and authenticated.
    -- No role they can inherit from may hold any table ACL entry, except the
    -- authenticated role's own SELECT. Because this reads the ACL catalog it
    -- covers every privilege type of the running major (including MAINTAIN on
    -- PostgreSQL 17) without naming them.
    WITH RECURSIVE reach(client, role_oid) AS (
        SELECT r, r FROM unnest(ARRAY[v_anon, v_auth]) AS r
        UNION
        SELECT reach.client, m.roleid
        FROM reach JOIN pg_auth_members m ON m.member = reach.role_oid
    )
    SELECT count(*) INTO v_bad
    FROM reach, pg_class c, aclexplode(c.relacl) a
    WHERE c.oid = v_rel
      AND a.grantee = reach.role_oid
      AND NOT (reach.client = v_auth AND a.grantee = v_auth AND a.privilege_type = 'SELECT' AND NOT a.is_grantable);
    IF v_bad <> 0 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: % inherited table ACL entries reach a client role', v_bad;
    END IF;

    -- Effective table privileges (these include role membership and PUBLIC).
    IF has_table_privilege(v_anon, v_rel, 'SELECT,INSERT,UPDATE,DELETE,REFERENCES,TRIGGER') THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: anon still reaches public.profiles';
    END IF;
    IF has_table_privilege(v_auth, v_rel, 'INSERT,UPDATE,DELETE,REFERENCES,TRIGGER') THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: authenticated holds a table privilege beyond SELECT';
    END IF;
    IF NOT has_table_privilege(v_auth, v_rel, 'SELECT') THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: authenticated lost SELECT';
    END IF;
    IF current_setting('server_version_num')::integer >= 170000 THEN
        IF has_table_privilege(v_anon, v_rel, 'MAINTAIN') OR has_table_privilege(v_auth, v_rel, 'MAINTAIN') THEN
            RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: a client role holds MAINTAIN';
        END IF;
    END IF;

    -- Effective column privileges, per column.
    SELECT count(*) INTO v_bad
    FROM pg_attribute att
    WHERE att.attrelid = v_rel
      AND att.attnum > 0
      AND NOT att.attisdropped
      AND (has_column_privilege(v_anon, v_rel, att.attnum, 'SELECT,INSERT,UPDATE,REFERENCES')
           OR has_column_privilege(v_auth, v_rel, att.attnum, 'INSERT,REFERENCES')
           OR (att.attname <> ALL (v_allowed) AND has_column_privilege(v_auth, v_rel, att.attnum, 'UPDATE'))
           OR (att.attname = ANY (v_allowed) AND NOT has_column_privilege(v_auth, v_rel, att.attnum, 'UPDATE')));
    IF v_bad <> 0 THEN
        RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: % columns have unexpected effective privileges', v_bad;
    END IF;

    -- The backend writer keeps full access.
    FOREACH v_priv IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'] LOOP
        IF NOT has_table_privilege(v_svc, v_rel, v_priv) THEN
            RAISE EXCEPTION 'PR-SEC-01 M1 verification failed: service_role lost %', v_priv;
        END IF;
    END LOOP;
END
$$;

COMMIT;
