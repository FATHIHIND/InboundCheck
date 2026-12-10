# PR-SEC-01 profile privilege and provisioning release runbook

**Status:** T5 correction for independent review. This document grants no live database access, migration execution, production mutation, or deployment authority.

## Security floor and evidence boundary

M1 (`20261124000001_pr_sec_01_harden_profile_client_privileges.sql`) removes client profile writes except authenticated UPDATE of `full_name`, `avatar_url`, and `company_name`. M2 (`20261124000002_pr_sec_01_safe_profile_provisioning.sql`) replaces destructive signup repair with neutral provisioning; only `service_role` may EXECUTE `public.provision_neutral_profile(uuid)`. T4 allows a legitimate write to recover a missing row through that RPC with the authenticated user ID only and one UPDATE retry. Missing-profile GET remains read-only; billing retains its starter/expired response and protected routes retain HTTP 402. Existing expired rows may still be normalized by UPDATE.

Never restore anon or authenticated profile INSERT, DELETE, table UPDATE, billing-column UPDATE, client EXECUTE on provisioning functions, a deleting signup trigger, or missing-profile upsert/default-to-active self-healing. RLS alone does not compensate for broad grants. Preserve existing profiles, child rows, billing state, and neutral trial terms.

The local PG15/PG17 harness tests **profile-scoped** baselines A/B/C, not a production-equivalent worker, outbox, or delivery schema. Baseline A contains `20261107000002_shopify_billing_columns.sql` from git blob `fa6bcf97d8394e3d4337d0d9e47892bdb7fcf7f3`, source commit `30b6ec9154296b7dba5b67fcd3a74137f91497ff` on `origin/p0-production-recovery`; it is absent from this branch. A clone lacking that object fails closed until the authorized ref is fetched. Baseline C approximates the PR #1 ordering variant with pinned ordering-only blobs and the pinned `20261106000001_p0_client_table_boundaries.sql` step; it is not a full production replay of PR #1. `50_ordering_pr1.sql` checks profile/outbox existence, RPC SECURITY DEFINER, absence of destructive DELETE text, and the RPC ACL. It checks **no M1 profile table or column ACLs after PR #1** and does not run full signup/RPC behavior in either ordering scenario. Local gate PASS is development evidence, not proof of target state.

**Local validation boundary:** Cycle 1 executed the earlier audit and rollback-contained probes on pinned disposable Supabase PostgreSQL 15 and 17 baseline-B containers after M1/M2, with an isolated canary. It did not run baselines A/C or the absent-object path, and left no reproducible artifact in this repository. Cycle 2 executed this document's audit in empty, baseline-B, post-M1 and post-M2 states on both PG majors; the post-M2 canary probes completed with nine asserted SQLSTATE `42501` denials and service RPC outcome `exists` on each. The separate read-only canary query returned zero rows on disposable PG15, and a negative control proved the SQLSTATE assertion exits nonzero when the tested operation succeeds. The Bash HTTP probe passed a local `bash -n` syntax check; no managed Auth or backend HTTP service was exercised. Containers were removed by exact name. The registered harness has 74 cells; the cycle-1 G-BE-FULL receipt reported 1155 passed and 2 skipped. These local results do not verify production Auth settings, data, backups, runtime configuration or deployed behavior.

## Release prerequisites and stop rules

1. Obtain a separate release authorization, named database and application operators, incident channel, maintenance window, tested isolated restore, and exact reviewed SQL/application hashes. Restrict snapshots: auth identities and profiles are sensitive.
2. Identify the target project, PostgreSQL major, migration ledger, actual catalog, current application image, Supabase Auth configuration, and whether PR #1 is already applied. Stop on ledger/catalog disagreement, unknown migration order, missing baseline provenance, incompatible image, or unreviewed drift. Never stamp M1/M2 as applied before their physical SQL executes; `scripts/reconcile_migration_ledger.py` intentionally excludes both from generated repair SQL.
3. Confirm the M2 owner can read `auth.users`; confirm trusted backend alone holds the service key. Frontend signup uses `supabase.auth.signUp` directly, so disabling the page or blocking only backend routes **does not drain signup**. Under separate release authorization, disable **Allow new users to sign up** in the target project's Supabase Auth general configuration, inspect provider-specific email/phone/OAuth and anonymous signup settings, and stop admin invitations/creation jobs and other authorized user-creation paths. The toggle does not block service-role admin create-user or invite operations; pause those separately. Confirm the effective Auth setting and attempt one fresh, disposable direct Auth signup: it must be rejected and leave no `auth.users` row. Existing-user sign-in should continue. If any path can still create users, stop. For self-hosted/local configuration use the environment's documented `auth.enable_signup`/`GOTRUE_DISABLE_SIGNUP` equivalent; do not assume a local CLI flag changes a managed project. [Supabase Auth configuration](https://supabase.com/docs/guides/auth/general-configuration), [CLI configuration](https://supabase.com/docs/guides/local-development/cli/config).
4. Require an explicitly configured `ENVIRONMENT=production` or `ENVIRONMENT=staging`, or reviewed `STAGING_MODE`, on every target backend instance. Check the effective runtime value at boot and after rollout; an unset `ENVIRONMENT` defaults to development and enables an in-memory fallback. Stop on unset/development mode. Drain profile-write traffic and pause background writers before M1. Keep the Auth-level signup restriction and write drain in place throughout **M1 committed / M2 not committed**, through compatible backend rollout and required checks. Do not re-enable signup merely because M1 committed. Confirm the new backend cannot receive write traffic before M2 exists; remove the old self-healing image from rollback inventory.
5. Require fresh trusted scope, scan, full-backend and relevant migration/billing/auth evidence, including required harness cells, plus independent code/security/test review. Confirm backup restore and incident rollback practice in isolation. Stop on stale or failing evidence, inability to pause Auth creation, missing safe canary, missing owner permission, or any catalog/probe mismatch.

## Read-only target audit

Only a separately authorized operator runs this on the intended target. Execute with a read-only role able to inspect the named catalogs and `auth.users`; use `psql -X -v ON_ERROR_STOP=1` with a protected connection method. No query below changes data. Capture before M1, after M1, after M2, after any PR #1 migration, and after application rollout. Compare each snapshot to its phase below and to the reviewed baseline. An absent object is acceptable only where the phase allows it. Any other missing role/object, unexpected NULL, or ACL/policy/trigger difference is STOP. A snapshot does not prove behavior.

| Phase | Expected state | STOP condition |
|---|---|---|
| Baseline before M1 | `profiles`, `auth.users`, expected roles and current signup handler/trigger exist. Record approved ACL/policy/function inventory. M2 RPC and helper may be absent; broad profile grants are the vulnerability to remove. | Inventory differs from reviewed baseline or M2 functions exist unexpectedly. |
| M1 committed, M2 pending | M1 table/column ACL and RLS/policy invariants below hold. Old handler/trigger remain. M2 RPC/helper may be absent. Auth creation and profile writes remain drained. | M1 mismatch, missing old handler/trigger, unexpected M2 function, or drain lost. |
| M2 committed | M1 invariants continue; all three M2 functions, definitions/ACLs and the auth.users AFTER INSERT ROW trigger match M2. | Missing M2 object, unauthorized EXECUTE, destructive handler, wrong trigger, or M1 regression. |
| After PR #1 ordering variant | Approved ordering manifest and ledger identify expected PR #1 objects; all M1/M2 profile invariants continue. | Unknown order, unapproved drift, or M1/M2 regression. |
| After compatible backend rollout | Post-M2 or approved PR #1 catalog remains; explicit non-development runtime mode and probes below match. | Object/ACL/policy drift, fallback enabled, or probe mismatch. |

```sql
BEGIN TRANSACTION READ ONLY;

-- Presence first; later queries must not silently pass on an absent object.
SELECT to_regclass('public.profiles') IS NOT NULL AS profiles_present,
       to_regclass('auth.users') IS NOT NULL AS auth_users_present,
       to_regclass('supabase_migrations.schema_migrations') IS NOT NULL AS ledger_present,
       to_regprocedure('public.handle_new_user()') IS NOT NULL AS handler_present,
       to_regprocedure('public.provision_neutral_profile(uuid)') IS NOT NULL AS rpc_present,
       to_regprocedure('public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)') IS NOT NULL AS internal_present;
SELECT rolname FROM pg_roles
WHERE rolname IN ('anon','authenticated','service_role','postgres') ORDER BY rolname;

-- Presence and direct ACL: COALESCE exposes the table default when relacl is NULL; a NULL attacl has no explicit column entries. The effective matrix below still checks inherited/table privileges.
SELECT c.oid IS NOT NULL AS present, c.relrowsecurity, c.relforcerowsecurity,
       c.relowner::regrole::text AS owner, c.relacl
FROM (SELECT to_regclass('public.profiles') AS oid) AS x
LEFT JOIN pg_class AS c ON c.oid = x.oid;
SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
       a.privilege_type, a.is_grantable
FROM pg_class AS c
CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r',c.relowner))) AS a
WHERE c.oid = to_regclass('public.profiles') ORDER BY 1,2;
SELECT att.attname,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
       a.privilege_type, a.is_grantable
FROM pg_attribute AS att
CROSS JOIN LATERAL aclexplode(att.attacl) AS a
WHERE att.attrelid = to_regclass('public.profiles')
  AND att.attnum > 0 AND NOT att.attisdropped ORDER BY 1,2,3;

-- Null-safe effective privilege matrix. Every expected role and table must exist.
WITH x AS (SELECT to_regclass('public.profiles') AS rel),
r AS (SELECT (SELECT oid FROM pg_roles WHERE rolname='anon') AS anon,
             (SELECT oid FROM pg_roles WHERE rolname='authenticated') AS auth,
             (SELECT oid FROM pg_roles WHERE rolname='service_role') AS svc)
SELECT x.rel IS NOT NULL AS profiles_present, r.anon IS NOT NULL AS anon_present,
       r.auth IS NOT NULL AS auth_present, r.svc IS NOT NULL AS service_present,
       has_table_privilege(r.anon,x.rel,'SELECT,INSERT,UPDATE,DELETE') AS anon_any_table,
       has_table_privilege(r.auth,x.rel,'SELECT') AS auth_select,
       has_table_privilege(r.auth,x.rel,'INSERT,UPDATE,DELETE') AS auth_any_write,
       has_column_privilege(r.auth,x.rel,'full_name','UPDATE') AS auth_name_update,
       has_column_privilege(r.auth,x.rel,'avatar_url','UPDATE') AS auth_avatar_update,
       has_column_privilege(r.auth,x.rel,'company_name','UPDATE') AS auth_company_update,
       has_column_privilege(r.auth,x.rel,'tier','UPDATE') AS auth_tier_update,
       has_column_privilege(r.auth,x.rel,'subscription_status','UPDATE') AS auth_status_update,
       has_table_privilege(r.svc,x.rel,'SELECT,INSERT,UPDATE,DELETE') AS service_any_table
FROM x CROSS JOIN r;
-- Expected after M1: all present true; anon_any_table/auth_any_write/auth_tier_update/
-- auth_status_update false; auth_select and the three editing updates true.
-- has_*_privilege with a comma-separated list means ANY. Verify each service grant:
WITH x AS (SELECT to_regclass('public.profiles') AS rel),
r AS (SELECT oid FROM pg_roles WHERE rolname='service_role')
SELECT v.privilege, r.oid IS NOT NULL AS service_present,
       has_table_privilege(r.oid,x.rel,v.privilege) AS granted
FROM x CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE')) AS v(privilege)
LEFT JOIN r ON true ORDER BY v.privilege;
-- Expected: four rows and granted=true for each; NULL or missing role is STOP.
SELECT att.attname,
       has_column_privilege(r.oid,att.attrelid,att.attname,'UPDATE') AS auth_can_update
FROM pg_attribute AS att
LEFT JOIN pg_roles AS r ON r.rolname='authenticated'
WHERE att.attrelid=to_regclass('public.profiles')
  AND att.attnum>0 AND NOT att.attisdropped ORDER BY att.attname;
-- Expected: true only for full_name, avatar_url, company_name; all other columns false.

-- Policy snapshot and count. Compare names, commands, permissive flags, roles and expressions
-- before/after; an empty policy list is not proof of unchanged policies.
SELECT c.oid IS NOT NULL AS profiles_present,
       (SELECT count(*) FROM pg_policy WHERE polrelid=c.oid) AS policy_count
FROM (SELECT to_regclass('public.profiles') AS oid) AS x
LEFT JOIN pg_class AS c ON c.oid=x.oid;
SELECT p.polname, p.polcmd, p.polpermissive,
       ARRAY(SELECT CASE WHEN role_oid=0 THEN 'PUBLIC' ELSE role_oid::regrole::text END
             FROM unnest(p.polroles) AS role_oid ORDER BY 1) AS policy_roles,
       pg_get_expr(p.polqual,p.polrelid) AS using_expr,
       pg_get_expr(p.polwithcheck,p.polrelid) AS with_check_expr
FROM pg_policy AS p WHERE p.polrelid=to_regclass('public.profiles') ORDER BY p.polname;

-- Every expected function produces a row, including when absent. Inspect definition and ACL.
WITH f(signature,oid) AS (VALUES
 ('internal',to_regprocedure('public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)')),
 ('rpc',to_regprocedure('public.provision_neutral_profile(uuid)')),
 ('handler',to_regprocedure('public.handle_new_user()')))
SELECT f.signature, f.oid IS NOT NULL AS present, p.proowner::regrole::text AS owner,
       p.prosecdef AS security_definer, p.proconfig, p.proacl,
       pg_get_functiondef(f.oid) AS definition
FROM f LEFT JOIN pg_proc AS p ON p.oid=f.oid ORDER BY f.signature;
WITH f(signature,oid) AS (VALUES
 ('internal',to_regprocedure('public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)')),
 ('rpc',to_regprocedure('public.provision_neutral_profile(uuid)')),
 ('handler',to_regprocedure('public.handle_new_user()'))),
r(expected_role,role_oid) AS (
 SELECT v.role_name, p.oid
 FROM (VALUES ('anon'),('authenticated'),('service_role')) AS v(role_name)
 LEFT JOIN pg_roles AS p ON p.rolname=v.role_name)
SELECT f.signature, r.expected_role, r.role_oid IS NOT NULL AS role_present,
       f.oid IS NOT NULL AS function_present,
       has_function_privilege(r.role_oid,f.oid,'EXECUTE') AS can_execute
FROM f CROSS JOIN r ORDER BY f.signature,r.expected_role;
SELECT p.oid::regprocedure::text AS function,
       CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END AS grantee,
       a.privilege_type, a.is_grantable
FROM pg_proc AS p
CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) AS a
WHERE p.oid IN (to_regprocedure('public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz)'),
                to_regprocedure('public.provision_neutral_profile(uuid)'),
                to_regprocedure('public.handle_new_user()')) ORDER BY 1,2;
-- Expected after M2: all three owner=postgres, SECURITY DEFINER true;
-- anon/authenticated/PUBLIC EXECUTE false on all; service_role true only on rpc.

-- Exact auth.users trigger attachment, not merely presence of a function.
WITH x AS (SELECT to_regclass('auth.users') AS auth_rel,
                  to_regprocedure('public.handle_new_user()') AS handler_oid)
SELECT x.auth_rel IS NOT NULL AS auth_users_present,
       x.handler_oid IS NOT NULL AS handler_present,
       t.oid IS NOT NULL AS trigger_present, t.tgenabled, t.tgfoid=x.handler_oid AS correct_function,
       (t.tgtype & 1)=1 AND (t.tgtype & 2)=0 AND (t.tgtype & 4)=4 AS after_insert_row,
       pg_get_triggerdef(t.oid) AS definition
FROM x LEFT JOIN pg_trigger AS t ON t.tgrelid=x.auth_rel
  AND t.tgname='on_auth_user_created' AND NOT t.tgisinternal;
-- Expected after M2: trigger_present, correct_function and after_insert_row true; enabled = O or A.
-- Inspect every other non-internal auth.users trigger against the approved inventory.
SELECT t.tgname, t.tgenabled, t.tgfoid::regprocedure::text AS function,
       pg_get_triggerdef(t.oid) AS definition
FROM pg_trigger AS t WHERE t.tgrelid=to_regclass('auth.users')
  AND NOT t.tgisinternal AND t.tgname<>'on_auth_user_created' ORDER BY t.tgname;
-- Expected: only reviewed triggers; any unreviewed attachment is STOP.

COMMIT;
```

The matrix above uses `has_*_privilege`'s ANY semantics for comma-separated privileges. The following per-privilege service and per-column client rows must also match M1; `service_any_table = true` alone is insufficient. Check role membership, grant options, and default grants against M1's verification rules. For each phase, compare absent objects, roles and NULLs to the expected-state table; on any unexpected result, ROLLBACK the read-only transaction and stop. Function definitions must show M2's non-deleting body and bounded search path/timeouts; a name or `SECURITY DEFINER` flag alone is insufficient. If the ledger relation exists, separately run `SELECT version,name FROM supabase_migrations.schema_migrations WHERE version IN ('20261124000001','20261124000002') ORDER BY version;` in the same read-only mode. If `auth.users` and `profiles` both exist and the audit role is authorized, separately count missing rows with `SELECT count(*) FROM auth.users u WHERE NOT EXISTS (SELECT 1 FROM public.profiles p WHERE p.id=u.id);`. Never run those relation-dependent queries when their presence check failed.

## Migration order and Auth-level drain

1. Capture a restorable backup and the read-only baseline. Disable direct Supabase Auth signup and every other user-creation path as above; verify a fresh Auth signup is denied. Drain profile writes. Keep both drains through the whole M1-committed/M2-pending interval.
2. Execute M1 as table owner. Its transaction has a 3-second lock timeout and fail-closed ACL/RLS checks. If it aborts, confirm no ledger advance, investigate and seek a new operator decision. If it commits, capture the post-M1 ACL/policy snapshot. **If M2 fails or is delayed, keep Auth signup and profile writes drained.** Do not revert to old profile grants or serve the old self-healing backend.
3. Execute M2 as owner with `auth.users` SELECT. It checks its function ACL matrix in the transaction. Confirm the commit, exact trigger attachment, functions, and catalog before recording M2 as applied through the approved migration mechanism. Never use ledger reconciliation to stamp either physical migration without execution.
4. Under separate deployment authority, activate only the compatible backend while writes remain drained. Repeat the target audit after any PR #1 ordering variant. Complete authorized canary probes before reopening profile writes. Verify successful signup and neutral provisioning first in isolated staging with an authorized temporary re-enable after M2, then restore its drain. On the target, re-enable Auth signup last after target audits and drain-denial checks pass; successful signup cannot be verified there while drained. Restore the Auth setting to its recorded approved value, not an assumed default.

## Executable probes and expected results

**Safe prerequisites:** Use psql 15 or later for SQLSTATE assertions below. The SQL write/denial probes below are for a disposable local or isolated staging clone only, not a real merchant or production database. Use a locally created canary `auth.users` row and matching neutral `public.profiles` row; no payment, Shopify, webhook, email or background dispatch. Pin the test database identity and take a before snapshot. The operator must have permission to `SET ROLE` for role simulation. Replace `00000000-0000-4000-8000-000000000001` with that canary ID. Run each block in `psql -X` with the appropriate connection; all mutations are inside transactions that end in ROLLBACK. For expected-denial blocks, keep `ON_ERROR_STOP` off only for the tested statement, capture `:SQLSTATE` immediately, roll back, then assert `42501` with `ON_ERROR_STOP` on; success or any other code exits nonzero. A syntax, missing-object, or RLS error is not interchangeable with the expected privilege denial.

```sql
-- Probe A: existing canary can read and edit only an approved display column.
BEGIN;
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',true);
SELECT id FROM public.profiles WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
UPDATE public.profiles SET full_name=full_name
WHERE id='00000000-0000-4000-8000-000000000001'::uuid RETURNING id;
ROLLBACK;
-- Expected: one canary id from SELECT and UPDATE; no persisted change.

-- Probe B: each denied operation has its own rollback transaction.
-- Execute with psql 15+; the tested statement alone has ON_ERROR_STOP off.
-- Capture SQLSTATE before ROLLBACK resets it; assert 42501 for EVERY probe.
\set ON_ERROR_STOP off
\set VERBOSITY verbose
BEGIN;
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',true);
INSERT INTO public.profiles(id,email) VALUES
  ('00000000-0000-4000-8000-000000000002','pr-sec-01-denied@invalid.example');
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: auth_insert expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',true);
UPDATE public.profiles SET subscription_status='active'
WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: auth_billing_update expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','00000000-0000-4000-8000-000000000001',true);
DELETE FROM public.profiles WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: auth_delete expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE authenticated;
SELECT out_outcome FROM public.provision_neutral_profile(
  '00000000-0000-4000-8000-000000000001'::uuid);
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: auth_rpc expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE anon;
SELECT id FROM public.profiles WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: anon_select expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE anon;
INSERT INTO public.profiles(id,email) VALUES
  ('00000000-0000-4000-8000-000000000002','pr-sec-01-denied@invalid.example');
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: anon_insert expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE anon;
UPDATE public.profiles SET full_name=full_name
WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: anon_update expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE anon;
DELETE FROM public.profiles WHERE id='00000000-0000-4000-8000-000000000001'::uuid;
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: anon_delete expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
BEGIN;
SET LOCAL ROLE anon;
SELECT out_outcome FROM public.provision_neutral_profile(
  '00000000-0000-4000-8000-000000000001'::uuid);
\set observed_state :SQLSTATE
ROLLBACK;
\set ON_ERROR_STOP on
SELECT :'observed_state' = '42501' AS expected_denial \gset
\if :expected_denial
\else
\echo FAIL: anon_rpc expected SQLSTATE 42501, got :observed_state
SELECT 1/0; -- assertion failure; ON_ERROR_STOP exits nonzero
\endif
\set ON_ERROR_STOP off
-- Probe C: existing neutral canary via service role, inside its own transaction.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE service_role;
SELECT out_outcome FROM public.provision_neutral_profile(
  '00000000-0000-4000-8000-000000000001'::uuid);
ROLLBACK;
-- Expected exactly one row, out_outcome = exists; existing billing/child rows unchanged.
```

For an isolated staging clone with the fixture and canary credentials above, this Bash probe exercises direct Auth and backend routes. Prerequisites: Bash, `python3`, `curl`, `jq`, `psql` 15+, a protected libpq connection configuration for the isolated database, and private environment variables `SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`, `BACKEND_URL`, `CANARY_EMAIL`, `CANARY_PASSWORD`, and `CANARY_JWT`. The email must be a fresh disposable address; the JWT must belong to the separate missing-profile fixture. Avoid command tracing and CI response logs. This probe never runs against a live merchant database.

```bash
set -euo pipefail
umask 077
probe_dir=$(mktemp -d)
trap 'rm -f -- "$probe_dir/auth-response.json" "$probe_dir/billing-response.json" "$probe_dir/guard-response.json" "$probe_dir/signup.json" "$probe_dir/curl.cfg"; rmdir -- "$probe_dir"' EXIT
python3 -c 'import json,os,sys; json.dump({"email":os.environ["CANARY_EMAIL"],"password":os.environ["CANARY_PASSWORD"]},sys.stdout)' > "$probe_dir/signup.json"
[[ "$CANARY_JWT" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]] || { echo 'FAIL: malformed canary JWT'; exit 1; }
printf 'header = "Authorization: Bearer %s"\n' "$CANARY_JWT" > "$probe_dir/curl.cfg"

# Protected PGHOST/PGUSER/PGPASSFILE/PGDATABASE or PGSERVICE select the isolated clone.
# Repeat before and after the denied signup; zero is mandatory both times.
check_no_auth_user() {
  local rows
  rows=$(psql -X -qAt -v ON_ERROR_STOP=1 <<'SQL'
\getenv canary_email CANARY_EMAIL
BEGIN TRANSACTION READ ONLY;
SELECT count(*) FROM auth.users WHERE lower(email)=lower(:'canary_email');
COMMIT;
SQL
)
  [[ "$rows" == 0 ]] || { echo 'FAIL: canary auth.users row exists'; exit 1; }
}
check_no_auth_user
auth_status=$(curl --silent --show-error --output "$probe_dir/auth-response.json" \
  --write-out '%{http_code}' --request POST \
  "$SUPABASE_URL/auth/v1/signup" \
  --header "apikey: $SUPABASE_PUBLISHABLE_KEY" \
  --header 'Content-Type: application/json' \
  --data-binary "@$probe_dir/signup.json")
[[ "$auth_status" == 422 ]] || { echo "FAIL: direct signup HTTP $auth_status, expected 422"; exit 1; }
jq -e '.error_code == "signup_disabled"' "$probe_dir/auth-response.json" > /dev/null ||
  { echo 'FAIL: Auth error_code is not signup_disabled'; exit 1; }
check_no_auth_user
# Expected: HTTP 422, error_code signup_disabled, and zero canary auth.users rows.

# Only after an approved missing-profile fixture for a separate disposable Auth canary exists:
billing_status=$(curl --silent --show-error --output "$probe_dir/billing-response.json" \
  --write-out '%{http_code}' "$BACKEND_URL/api/v1/billing/subscription" \
  --config "$probe_dir/curl.cfg")
[[ "$billing_status" == 200 ]] || { echo "FAIL: billing HTTP $billing_status"; exit 1; }
jq -e '.success == true and .tier == "starter" and .subscription_status == "expired"' "$probe_dir/billing-response.json" > /dev/null ||
  { echo 'FAIL: billing body'; exit 1; }
# Expected: 200 with starter/expired; no profile write or RPC.
guard_status=$(curl --silent --show-error --output "$probe_dir/guard-response.json" \
  --write-out '%{http_code}' --request POST "$BACKEND_URL/api/v1/domains" \
  --config "$probe_dir/curl.cfg" --header 'Content-Type: application/json' \
  --data-binary '{"domain":"example.invalid"}')
[[ "$guard_status" == 402 ]] || { echo "FAIL: guarded POST HTTP $guard_status"; exit 1; }
# Expected: 402; no domain/profile write or provisioning RPC.
```

The `signup_disabled`/422 expectation follows Supabase Auth's [error-code reference](https://supabase.com/docs/guides/auth/debugging/error-codes) and [signup handler](https://github.com/supabase/auth/blob/master/internal/api/signup.go); verify it against the target's pinned Auth version in isolated staging. A 400, 401, 429, other 4xx, or 5xx fails the drain check. Inspect the effective Auth setting, error body and read-only canary count before proceeding. A failed drain can create a **real disposable `auth.users` row**; stop and handle it under the separate canary lifecycle procedure, never by an automatic delete in this script. The EXIT trap removes the generated payload, response bodies and JWT config; the shell environment and operator logs still require private handling. Compare isolated profile/domain rows before and after and use instrumented test assertions from `backend/tests/test_pr_sec_01_profile_provisioning.py` for zero UPDATE/RPC on GET. A missing-profile fixture must come from isolated setup, never merchant-row deletion.

In isolated staging, exercise a direct fresh Supabase Auth signup through the same `supabase.auth.signUp`/`POST /auth/v1/signup` path as the frontend. While the Auth-level drain is active, expect rejection and no new `auth.users` row. After M2 and authorized re-enable, expect a new auth row and a neutral profile with only bounded display metadata, trial end derived from `auth.users.created_at + 3 days`, and no active entitlement or changed child rows. Use a disposable identity and inspect its row with read-only queries; delete or retain it only under a separate canary lifecycle procedure. Never use merchant data as a probe.

On the isolated clone only, arrange a missing profile for a disposable auth canary by an approved fixture (never delete a production profile). Call authenticated billing `GET /billing/subscription`: expect HTTP 200 with starter/expired and no profile INSERT/UPDATE/RPC. Call a route guarded by `verify_active_subscription_or_trial`: expect HTTP 402 with no write/RPC. Invoke a legitimate profile-write route: expect neutral RPC outcome created or exists, one retry of the requested UPDATE, and no billing entitlement grant. Force RPC failure, malformed outcome, email_conflict, no_auth_user, and second missing UPDATE in isolated test doubles: expect `DatabaseUnavailableError`/HTTP 503, no upsert. Verify existing expired-row normalization separately. Collect request logs and before/after aggregate counts without secrets; these fault-injection cases are not safe to induce in production. A local harness or mock result is not production confirmation.

After release authorization, production checks are limited to the read-only target audit, Auth configuration/denial verification with an approved disposable identity, telemetry, and separately approved canary workflows. Stop rollout on any unexpected success, missing row, ACL/policy drift, 5xx/503 spike, orphaned signup, or billing/status discrepancy.

## Safe rollback and incident response

Before commit, M1/M2 failures roll back their own transactions; verify catalog and ledger. After M1 commits there is **no safe automatic down path**. Keep Auth signup and writes drained if M2 is delayed or fails. Preserve hardened ACLs and restricted RPCs; use a compatible reviewed application image or maintenance mode while a new scoped forward fix is prepared. Test point-in-time restores only in isolation; a separately authorized production restore must re-establish M1/M2 security before traffic resumes.

**M1 comment contradiction:** M1's header says a compensating action could restore previously recorded privileges. That describes a possible database operation, not an approved safe rollback for this product. The prior anon/authenticated grants are the vulnerability, so this runbook forbids restoring them even from an accurate snapshot. The migration file is unchanged here; resolving its stale rollback comment needs a separate authorized migration/documentation Change Set. The generic deprecation skill's advice to write a down migration does not override this security requirement.

Never reintroduce deleting `handle_new_user`, client EXECUTE on internal functions, active-status self-healing, or manual entitlement creation. Re-audit ACLs, policy definitions, trigger attachment, data/child-row preservation, and canary behavior after a forward repair before staged traffic return. Record the incident and residual discrepancies without PII.

## Residual risks and limits

- M2's `handle_new_user` catches errors, including cancellation, and logs a warning so Auth signup can succeed without a profile. Direct Auth signup must be drained during migration; after release, detect orphaned users and investigate. No bulk backfill is authorized here.
- `backend/app/services/ai/plan_policy.py` resolves missing/unknown profiles to starter and missing subscription status to `trialing`. Its `get_current_ai_policy` uses `enforce_active=False`: existing profiles retain their stored tier, so expired, canceled or past_due rows may still receive paid-tier AI limits. AI entitlement hardening is a separate product-security change, not fixed by T5.
- `backend/app/api/v1/settings.py` passes client-provided email into `update_user_profile`; the neutral RPC derives authoritative email from Auth, but the subsequent requested UPDATE can still write that input. A separate scoped fix must align profile email with verified Auth identity.
- A profile provisioned late gets `trial_ends_at = auth.users.created_at + 3 days`; the trial may already be expired. Do not reset it to a fresh three days or mark it active as a recovery shortcut.
- Expiry status normalization is lazy at existing-row callers; the stored status may remain `trialing` after its trial end until an authorized path updates it. Access decisions must check `trial_ends_at`, not trust the stored status alone.
- The in-memory fallback is fail-open by default because `ENVIRONMENT` defaults to `development`; it can synthesize a trialing profile, and the settings mock can return growth tier. Every deployed instance must explicitly use `ENVIRONMENT=production` or `ENVIRONMENT=staging`, or a reviewed `STAGING_MODE`; check effective runtime values and absence of mock/fallback responses after rollout. This documentation cannot make an unset environment fail closed.
- Baseline A provenance depends on a git object outside this branch; profile-scoped harness and PR #1 ordering cells leave the coverage limits stated above. M1's 3-second lock wait can abort under load. No live target was inspected for this document, so backup quality, Auth settings, current ACLs, role membership, policies, and production behavior remain unverified until separately authorized release checks.
- Existing older operational docs may describe destructive or active self-healing. This runbook and reviewed SQL/code set the PR-SEC-01 target; updating other docs or the M1 comment requires separate scope.
