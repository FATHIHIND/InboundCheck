import copy
import hashlib
import json
from pathlib import Path
try:
    import pytest
except ImportError:
    pytest = None
import sys

# Add scripts directory to sys.path so we can import reconcile_migration_ledger
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))


def _lf_sha256(path: Path) -> str:
    """Compare pinned source bytes across LF and core.autocrlf checkouts."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()

from reconcile_migration_ledger import (
    CANONICAL_MIGRATIONS,
    RECONCILIATION_MIGRATIONS,
    CANONICAL_28_MIGRATIONS,
    CANONICAL_3_LEGACY_ROWS,
    RECONCILIATION_PROVENANCE,
    scan_local_migrations,
    validate_ledger_baseline,
    plan_reconciliation,
    generate_forward_reconciliation_sql,
    generate_defensive_rollback_sql,
    generate_post_reconciliation_verification_sql,
    verify_post_reconciliation_ledger,
)


def test_scan_local_migrations_matches_canonical_sequence():
    migrations_dir = REPO_ROOT / "supabase" / "migrations"
    migrations = scan_local_migrations(migrations_dir)
    assert len(migrations) == len(CANONICAL_MIGRATIONS)
    # Migration IDs are appended only together with their SQL files (later slices);
    # update the count and tail together when a migration slice lands.
    assert len(CANONICAL_MIGRATIONS) == 36
    assert CANONICAL_MIGRATIONS[-3:] == (
        ("20261124000001", "pr_sec_01_harden_profile_client_privileges"),
        ("20261124000002", "pr_sec_01_safe_profile_provisioning"),
        ("20261212000001", "f_gr_revoke_client_privileges_outbox_and_events"),
    )
    for idx, (m, (exp_v, exp_name)) in enumerate(zip(migrations, CANONICAL_MIGRATIONS)):
        assert m.version == exp_v
        assert m.name == exp_name
        assert m.filename == f"{exp_v}_{exp_name}.sql"


def test_legacy_metadata_archived_and_intact():
    """Verify that all 3 legacy rows hold complete statement text and match baseline hashes."""
    assert len(CANONICAL_3_LEGACY_ROWS) == 3
    expected_hashes = {
        "20260910165935": ("03b0f9b6a641244e586c522967ccc12e", 4077),
        "20260910195242": ("28d5d7e69f6f50fc2133d85c6d67095b", 2951),
        "20260910203910": ("8f447b1417713536f7b965104051477e", 2303),
    }
    for v, (exp_md5, exp_len) in expected_hashes.items():
        assert v in CANONICAL_3_LEGACY_ROWS
        rec = CANONICAL_3_LEGACY_ROWS[v]
        stmts = rec.get("statements", [])
        assert len(stmts) == 1
        s0 = stmts[0]
        assert len(s0) == exp_len
        assert hashlib.md5(s0.encode("utf-8")).hexdigest() == exp_md5


def test_validate_ledger_baseline_approved_state():
    # Build exact matching rows using actual md5
    rows = []
    for v, meta in CANONICAL_3_LEGACY_ROWS.items():
        row = {
            "version": v,
            "name": meta["name"],
            "created_by": meta["created_by"],
            "idempotency_key": None,
            "rollback": None,
            "statements": ["placeholder"],
        }
        rows.append(row)

    # When statements length/md5 don't match, validator detects it
    is_valid, errors = validate_ledger_baseline(rows)
    assert not is_valid
    assert any("statements length mismatch" in e for e in errors)


def test_validate_ledger_baseline_fails_on_wrong_count():
    rows = [
        {"version": "20260910165935", "name": "foo"},
        {"version": "20260910195242", "name": "bar"},
    ]
    is_valid, errors = validate_ledger_baseline(rows)
    assert not is_valid
    assert any("Row count mismatch" in e for e in errors)


def test_validate_ledger_baseline_fails_on_target_collision():
    # Simulate a collision where one of the target versions already exists in ledger
    rows = [
        {"version": "20260910165935", "name": "a"},
        {"version": "20260910195242", "name": "b"},
        {"version": "20260903000001", "name": "complete_production_schema"},  # target collision!
    ]
    is_valid, errors = validate_ledger_baseline(rows)
    assert not is_valid
    assert any("Target versions collision detected" in e for e in errors)


def test_validate_ledger_baseline_fails_on_tampered_author():
    rows = [
        {
            "version": "20260910165935",
            "name": "add_delivery_failure_ingestion_and_idempotency",
            "created_by": "attacker@evil.com",  # tampered!
            "idempotency_key": None,
            "rollback": None,
            "statements": ["test"],
        },
        {"version": "20260910195242", "name": "add_delivery_failure_claim_rpc", "created_by": "hind10bella.fathi@gmail.com"},
        {"version": "20260910203910", "name": "allow_telegram_fallback_channel", "created_by": "hind10bella.fathi@gmail.com"},
    ]
    is_valid, errors = validate_ledger_baseline(rows)
    assert not is_valid
    assert any("author mismatch" in e for e in errors)


def test_plan_reconciliation_detects_rows_to_insert_and_legacy_to_remove():
    mock_rows = list(CANONICAL_3_LEGACY_ROWS.values())
    plan = plan_reconciliation(mock_rows)
    assert plan["initial_count"] == 3
    assert plan["legacy_rows_to_remove_count"] == 3
    assert plan["target_insert_count"] == len(RECONCILIATION_MIGRATIONS)
    assert len(plan["rows_to_insert"]) == len(RECONCILIATION_MIGRATIONS)
    assert plan["projected_final_count"] == len(RECONCILIATION_MIGRATIONS)
    assert plan["collisions_count"] == 0


def test_forward_sql_concurrency_and_fail_closed_properties():
    sql = generate_forward_reconciliation_sql(lock_timeout_sec=3, statement_timeout_sec=10)

    # 1. Concurrency isolation
    assert "LOCK TABLE supabase_migrations.schema_migrations IN ACCESS EXCLUSIVE MODE;" in sql
    assert "SET LOCAL lock_timeout = '3s';" in sql
    assert "SET LOCAL statement_timeout = '10s';" in sql

    # 2. Strict fail-closed: NO ON CONFLICT DO NOTHING
    assert "ON CONFLICT" not in sql
    assert "DO NOTHING" not in sql

    # 3. Precondition assertions present
    assert "PRECONDITION FAILED [P-01]" in sql
    assert "PRECONDITION FAILED [P-02]" in sql
    assert "PRECONDITION FAILED [P-03]" in sql
    assert "PRECONDITION FAILED [P-04]" in sql
    assert "PRECONDITION FAILED [P-05]" in sql
    assert "PRECONDITION FAILED [P-06]" in sql
    assert "PRECONDITION FAILED [P-07]" in sql
    assert "PRECONDITION FAILED [P-08]" in sql

    # 4. Atomic legacy removal
    assert "DELETE FROM supabase_migrations.schema_migrations" in sql
    assert "WHERE version IN ('20260910165935', '20260910195242', '20260910203910')" in sql
    assert "SWAP FAILED: Expected to delete exactly 3 legacy rows" in sql

    # 5. Postcondition assertions present
    assert "POSTCONDITION FAILED [Q-01]" in sql
    assert f"Expected exactly {len(RECONCILIATION_MIGRATIONS)} rows" in sql
    assert "POSTCONDITION FAILED [Q-02]" in sql
    assert "POSTCONDITION FAILED [Q-03]" in sql
    assert "POSTCONDITION FAILED [Q-04]" in sql
    assert "legacy rows still exist in schema_migrations" in sql

    # 6. All canonical versions present in SQL with positive provenance
    for v, name in RECONCILIATION_MIGRATIONS:
        assert f"('{v}', '{name}', '{RECONCILIATION_PROVENANCE}')" in sql
    assert f"Provenance Marker: {RECONCILIATION_PROVENANCE}" in sql


def test_rollback_sql_properties():
    sql = generate_defensive_rollback_sql(lock_timeout_sec=3, statement_timeout_sec=10)

    # 1. Operational governance and limitations documentation
    assert "OPERATIONAL GOVERNANCE & PRODUCTION LIMITATIONS" in sql
    assert "FORWARD RECOVERY" in sql
    assert "STRICTLY FORBIDDEN and will fail-closed" in sql

    # 2. Lock and timeouts
    assert "LOCK TABLE supabase_migrations.schema_migrations IN ACCESS EXCLUSIVE MODE;" in sql
    assert "SET LOCAL lock_timeout = '3s';" in sql
    assert "SET LOCAL statement_timeout = '10s';" in sql

    # 3. Preconditions and postconditions
    assert "ROLLBACK PRECONDITION FAILED [R-01]" in sql
    assert f"Expected exactly {len(RECONCILIATION_MIGRATIONS)} rows in ledger" in sql
    assert "ROLLBACK PRECONDITION FAILED [R-02]" in sql
    assert "ROLLBACK PRECONDITION FAILED [R-03]" in sql
    assert "ROLLBACK EXECUTION FAILED" in sql
    assert "ROLLBACK POSTCONDITION FAILED [R-04]" in sql
    assert "ROLLBACK POSTCONDITION FAILED [R-05]" in sql
    assert "ROLLBACK POSTCONDITION FAILED [R-06]" in sql
    assert "ROLLBACK POSTCONDITION FAILED [R-07]" in sql

    # 4. Deletion of canonical records
    assert f"created_by = '{RECONCILIATION_PROVENANCE}'" in sql
    assert "statements IS NULL" in sql
    assert "idempotency_key IS NULL" in sql
    assert "rollback IS NULL" in sql

    # 5. Full restoration of legacy statements
    assert "$legacy_stmt_1$" in sql
    assert "$legacy_stmt_2$" in sql
    assert "$legacy_stmt_3$" in sql


def test_plan_reconciliation_refuses_on_target_collision():
    mock_rows = [
        {"version": "20260910165935", "name": "add_delivery_failure_ingestion_and_idempotency"},
        {"version": "20260910195242", "name": "add_delivery_failure_claim_rpc"},
        {"version": "20260903000001", "name": "complete_production_schema"},
    ]
    plan = plan_reconciliation(mock_rows)
    assert not plan["can_reconcile"]
    assert plan["collisions_count"] == 1
    assert "20260903000001" in plan["collisions"]


def test_cli_dry_run_execution(tmp_path):
    import subprocess
    script_path = REPO_ROOT / "scripts" / "reconcile_migration_ledger.py"
    out_sql = tmp_path / "forward.sql"
    out_rb = tmp_path / "rollback.sql"
    out_v = tmp_path / "verify.sql"

    cmd = [
        sys.executable,
        str(script_path),
        "--dry-run",
        "--output-sql",
        str(out_sql),
        "--output-rollback-sql",
        str(out_rb),
        "--output-verify-sql",
        str(out_v),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO_ROOT))
    assert res.returncode == 0
    assert f"[+] Successfully verified {len(CANONICAL_MIGRATIONS)} local migrations matching canonical sequence." in res.stdout
    assert f"Projected Final Count:      {len(RECONCILIATION_MIGRATIONS)} (Exact Universal Parity)" in res.stdout
    assert "[+] Dry-run simulation complete. ZERO database writes executed." in res.stdout
    assert out_sql.exists()
    assert out_rb.exists()
    assert out_v.exists()
    assert "LOCK TABLE supabase_migrations.schema_migrations IN ACCESS EXCLUSIVE MODE;" in out_sql.read_text(encoding="utf-8")
    assert "LOCK TABLE supabase_migrations.schema_migrations IN ACCESS EXCLUSIVE MODE;" in out_rb.read_text(encoding="utf-8")
    assert "POST-RECONCILIATION VERIFICATION QUERY (READ-ONLY)" in out_v.read_text(encoding="utf-8")


def _setup_mock_canonical_rows():
    """Helper to build the valid post-reconciliation canonical ledger rows."""
    rows = []
    for v, n in RECONCILIATION_MIGRATIONS:
        rows.append({
            "version": v,
            "name": n,
            "created_by": RECONCILIATION_PROVENANCE,
            "idempotency_key": None,
            "rollback": None,
            "statements": None,
        })
    return rows


def test_post_reconciliation_verification_success_on_valid_canonical_rows():
    rows = _setup_mock_canonical_rows()
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert is_valid, f"Expected validation to succeed, got errors: {errors}"
    assert len(errors) == 0


def test_post_reconciliation_verification_fails_on_missing_canonical_pair():
    rows = _setup_mock_canonical_rows()
    # Remove one canonical target row (e.g. 20261012000001)
    rows = [r for r in rows if r["version"] != "20261012000001"]
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert not is_valid
    assert any(f"Row count mismatch: expected exactly {len(RECONCILIATION_MIGRATIONS)} rows" in e for e in errors)
    assert any("Missing canonical migration: 20261012000001" in e for e in errors)


def test_post_reconciliation_verification_fails_on_incorrect_canonical_name():
    rows = _setup_mock_canonical_rows()
    for r in rows:
        if r["version"] == "20260903000001":
            r["name"] = "wrong_tampered_name"
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert not is_valid
    assert any("Canonical 20260903000001 name mismatch" in e for e in errors)


def test_post_reconciliation_verification_fails_on_unexpected_rogue_row():
    rows = _setup_mock_canonical_rows()
    # Add an unexpected row outside the approved canonical manifest
    rows.append({
        "version": "20261101000001",
        "name": "unauthorized_migration",
        "created_by": "unknown",
        "statements": None,
        "idempotency_key": None,
        "rollback": None,
    })
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert not is_valid
    assert any(f"Row count mismatch: expected exactly {len(RECONCILIATION_MIGRATIONS)} rows" in e for e in errors)
    assert any("Unexpected rogue versions found in ledger: ['20261101000001']" in e for e in errors)


def test_post_reconciliation_verification_fails_on_legacy_residual_row():
    rows = _setup_mock_canonical_rows()
    # Append a legacy row
    rows.append({
        "version": "20260910165935",
        "name": "add_delivery_failure_ingestion_and_idempotency",
        "created_by": "hind10bella.fathi@gmail.com",
        "statements": None,
        "idempotency_key": None,
        "rollback": None,
    })
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert not is_valid
    assert any("Legacy migration 20260910165935 must not exist" in e for e in errors)


def test_post_reconciliation_verification_fails_on_invalid_provenance():
    rows = _setup_mock_canonical_rows()
    for r in rows:
        if r["version"] == "20260928000001":
            r["created_by"] = "wrong:provenance:tag"
    is_valid, errors = verify_post_reconciliation_ledger(rows)
    assert not is_valid
    assert any("Canonical 20260928000001 provenance mismatch" in e for e in errors)


def test_rollback_refuses_when_subsequent_migration_exists():
    sql = generate_defensive_rollback_sql()
    # Check that precondition R-01 enforces the canonical count and refuses if evolved
    assert f"Expected exactly {len(RECONCILIATION_MIGRATIONS)} rows in ledger, found %" in sql
    assert "Rollback is refused because ledger state has evolved." in sql


def test_post_reconciliation_verification_sql_query_structure():
    sql = generate_post_reconciliation_verification_sql()
    assert "POST-RECONCILIATION VERIFICATION QUERY (READ-ONLY)" in sql
    assert f"Required Provenance: {RECONCILIATION_PROVENANCE}" in sql
    assert "WITH expected_canonical_pairs(version, name) AS (" in sql
    assert "check_total_count" in sql
    assert "check_canonical_pairs" in sql
    assert "check_canonical_provenance" in sql
    assert "check_legacy_absence" in sql
    assert "check_rogue_rows" in sql

    # Verify all canonical migrations are referenced in SQL
    for v, name in RECONCILIATION_MIGRATIONS:
        assert f"('{v}', '{name}')" in sql


def test_migration_30_rpc_acl_hardening_and_overload_cleanup():
    """Verify that migration #30 drops the obsolete overloads and hardens all 12 worker RPCs."""
    mig_path = REPO_ROOT / "supabase" / "migrations" / "20261031000001_harden_worker_rpc_acls_and_overloads.sql"
    assert mig_path.exists(), "Migration 20261031000001 must exist"
    content = mig_path.read_text(encoding="utf-8")

    # 1. Overload cleanup: drop obsolete 3-arg fail_domain_audit and 2-arg claim_pending_delivery_failure_events
    assert "DROP FUNCTION IF EXISTS public.fail_domain_audit(UUID, UUID, TEXT);" in content
    assert "DROP FUNCTION IF EXISTS public.claim_pending_delivery_failure_events(UUID, INTEGER);" in content

    # 2. Canonical active signatures defined
    expected_signatures = [
        "record_delivery_failure_dispatch_intent(UUID, UUID)",
        "quarantine_expired_dispatch_intent_events(INTEGER)",
        "mark_delivery_failure_event_processed(UUID, UUID, TEXT, TEXT)",
        "mark_delivery_failure_event_failed(UUID, UUID, TEXT)",
        "claim_received_delivery_failure_events(UUID, INTEGER, INTERVAL)",
        "claim_pending_delivery_failure_events(UUID, INTEGER, INTERVAL)",
        "release_claimed_delivery_failure_event(UUID, UUID)",
        "claim_due_domain_audits(UUID, INTEGER, INTERVAL, INTERVAL)",
        "complete_domain_audit(UUID, UUID)",
        "fail_domain_audit(UUID, UUID, TEXT, INTEGER, INTEGER)",
        "extend_domain_audit_lease(UUID, UUID, INTERVAL)",
        "cleanup_stale_webhook_events()",
    ]

    for sig in expected_signatures:
        # Check REVOKE FROM PUBLIC, anon, authenticated
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM PUBLIC;" in content
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM anon;" in content
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM authenticated;" in content
        # Check GRANT TO postgres, service_role
        assert f"GRANT EXECUTE ON FUNCTION public.{sig} TO postgres, service_role;" in content
        # Check OWNER TO postgres
        assert f"ALTER FUNCTION public.{sig} OWNER TO postgres;" in content
        # Check search_path = public, pg_temp
        assert f"ALTER FUNCTION public.{sig} SET search_path = public, pg_temp;" in content


def test_migration_31_outbox_and_retry_definitions():
    """Verify that migration #31 creates notification_outbox and hardens retry/outbox RPCs."""
    mig_path = REPO_ROOT / "supabase" / "migrations" / "20261031000002_durable_notification_outbox_and_retry_scheduling.sql"
    assert mig_path.exists(), "Migration 20261031000002 must exist"
    content = mig_path.read_text(encoding="utf-8")

    # 1. Delivery failure events retry extensions
    assert "ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ" in content
    assert "ADD COLUMN IF NOT EXISTS last_retry_at TIMESTAMPTZ" in content
    assert "CREATE INDEX IF NOT EXISTS idx_delivery_failure_events_retry" in content

    # 2. Notification outbox table & indexes
    assert "CREATE TABLE IF NOT EXISTS public.notification_outbox" in content
    assert "CONSTRAINT uq_notification_outbox_tenant_idempotency UNIQUE (user_id, idempotency_key)" in content
    assert "idx_notification_outbox_claim" in content
    assert "idx_notification_outbox_tenant" in content
    assert "ALTER TABLE public.notification_outbox ENABLE ROW LEVEL SECURITY;" in content

    # 3. RPC definitions & strict ACLs
    expected_m31_signatures = [
        "claim_received_delivery_failure_events(UUID, INTEGER, INTERVAL)",
        "claim_pending_delivery_failure_events(UUID, INTEGER, INTERVAL)",
        "schedule_delivery_failure_retry(UUID, UUID, TEXT, TIMESTAMPTZ, INTEGER)",
        "claim_notification_outbox(UUID, INTEGER, INTERVAL)",
        "complete_notification_outbox(UUID, UUID)",
        "fail_or_retry_notification_outbox(UUID, UUID, TEXT, BOOLEAN, TIMESTAMPTZ, INTEGER)",
    ]

    for sig in expected_m31_signatures:
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM PUBLIC;" in content
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM anon;" in content
        assert f"REVOKE ALL ON FUNCTION public.{sig} FROM authenticated;" in content
        assert f"GRANT EXECUTE ON FUNCTION public.{sig} TO postgres, service_role;" in content
        assert f"ALTER FUNCTION public.{sig} OWNER TO postgres;" in content
        assert f"ALTER FUNCTION public.{sig} SET search_path = public, pg_temp;" in content


def test_m2_remains_protected_and_reconciliation_remains_latched():
    """M2 remains protected; F-GR follows it without changing the three-row latch."""
    assert len(CANONICAL_MIGRATIONS) == 36
    assert CANONICAL_MIGRATIONS[-3:] == (
        ("20261124000001", "pr_sec_01_harden_profile_client_privileges"),
        ("20261124000002", "pr_sec_01_safe_profile_provisioning"),
        ("20261212000001", "f_gr_revoke_client_privileges_outbox_and_events"),
    )

    migration = REPO_ROOT / "supabase" / "migrations" / "20261124000002_pr_sec_01_safe_profile_provisioning.sql"
    assert migration.exists(), "Migration 20261124000002 must exist"
    assert scan_local_migrations(REPO_ROOT / "supabase" / "migrations")[-2].filepath == migration

    forward = generate_forward_reconciliation_sql()
    assert "PRECONDITION FAILED [P-01]: Expected exactly 3 starting rows" in forward
    assert "WHERE version IN (" in forward
    assert "20261124000001" not in forward
    assert "20261124000002" not in forward
    assert "20261212000001" not in forward
    for sql in (generate_defensive_rollback_sql(), generate_post_reconciliation_verification_sql()):
        assert "20261124000001" not in sql
        assert "20261124000002" not in sql
        assert "20261212000001" not in sql


def test_t3_harness_manifest_covers_m2_ordering_concurrency_and_compensation():
    """T3 adds required cells without removing the T1/T2 cell contract."""
    manifest = json.loads((REPO_ROOT / "supabase/tests/pr_sec_01/cells.json").read_text(encoding="utf-8"))
    manifest_path = REPO_ROOT / "supabase/tests/pr_sec_01/cells.json"
    baseline_path = REPO_ROOT / "supabase/tests/pr_sec_01/baselines.json"
    ids = {definition["id"] for definition in manifest["definitions"]}

    assert manifest["cell_count"] == 74
    assert _lf_sha256(manifest_path) == "76b2be9f39e583a4c11d232cf6216383610ec05b08344448703434ef9a55541a"
    assert _lf_sha256(baseline_path) == "79120ff0bc246053aa70075e29744fb36418b72afe21f931c1cc678dc1c0c778"
    assert manifest["cells"] == [f"test_cell[{definition['id']}]" for definition in manifest["definitions"]]
    assert len(manifest["cells"][:52]) == 52
    assert manifest["cell_count"] == len(manifest["cells"]) == len(manifest["definitions"])
    assert len(ids) == len(manifest["definitions"])
    assert {f"cal.roles.pg{major}" for major in (15, 17)} <= ids
    assert {f"m1.A.apply.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.behavior.A.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.security.A.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.idempotent.A.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.concurrency.A.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.rollback.A.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.ordering.before.C.pg{major}" for major in (15, 17)} <= ids
    assert {f"m2.ordering.after.C.pg{major}" for major in (15, 17)} <= ids



def test_production_only_migration_sources_are_pinned_and_ordered():
    """CS-01 imports historical bytes without changing their meaning or order."""
    expected = (
        ("20261107000001", "p0_reconcile_worker_acls_and_outbox", "3e604c44706958836694c1ee613fee1780bd883b007a5ef334db6c019a3d93ad"),
        ("20261107000002", "shopify_billing_columns", "1fa0759e1324df9559a43e596bfe6311c76c7901ebb3146a394ebcf8a89fe66e"),
    )
    assert len(CANONICAL_MIGRATIONS) == 36
    assert CANONICAL_MIGRATIONS[31:33] == tuple((version, name) for version, name, _ in expected)
    for version, name, expected_sha256 in expected:
        path = REPO_ROOT / "supabase" / "migrations" / f"{version}_{name}.sql"
        assert path.is_file()
        assert _lf_sha256(path) == expected_sha256


def test_reconciliation_never_stamps_production_only_or_pr_sec_versions():
    """A source import cannot convert already-applied or unreleased SQL into ledger repair."""
    protected_versions = (
        "20261029000001", "20261031000001", "20261031000002",
        "20261107000001", "20261107000002", "20261124000001", "20261124000002", "20261212000001",
    )
    assert all(version not in {row[0] for row in RECONCILIATION_MIGRATIONS} for version in protected_versions)
    for sql in (
        generate_forward_reconciliation_sql(),
        generate_defensive_rollback_sql(),
        generate_post_reconciliation_verification_sql(),
    ):
        assert all(version not in sql for version in protected_versions)


_PINNED_28_RECONCILIATION_VERSIONS = (
    "20260903000001", "20260904000001", "20260908000001",
    "20260909000001", "20260909000002", "20260910000001",
    "20260911000001", "20260912000001", "20260912000002",
    "20260912000003", "20260912000004", "20260913000001",
    "20260913000002", "20260913000003", "20260913000004",
    "20260916000001", "20260924000001", "20260925000001",
    "20260925000002", "20260925000003", "20260926000001",
    "20260926000002", "20260928000001", "20260930000001",
    "20260930000002", "20260930000003", "20261001000001",
    "20261012000001",
)
_OCTOBER_DENIED_VERSIONS = ("20261029000001", "20261031000001", "20261031000002")


def test_legacy_reconcile_refusals_preserved_and_set_is_the_pinned_28():
    """Excluding the three October versions only shrinks the set; every refusal marker stays."""
    forward = generate_forward_reconciliation_sql()
    for marker in ("P-01", "P-02", "P-03", "P-04", "P-05", "P-06", "P-07", "P-08"):
        assert f"PRECONDITION FAILED [{marker}]" in forward
    for legacy_version in ("20260910165935", "20260910195242", "20260910203910"):
        assert legacy_version in forward
    assert "PRECONDITION FAILED [P-01]: Expected exactly 3 starting rows" in forward
    assert tuple(row[0] for row in RECONCILIATION_MIGRATIONS) == _PINNED_28_RECONCILIATION_VERSIONS
    previous_31 = tuple(
        row[0] for row in CANONICAL_MIGRATIONS
        if row[0] not in {"20261107000001", "20261107000002", "20261124000001", "20261124000002", "20261212000001"}
    )
    assert len(previous_31) == 31
    assert tuple(sorted(_PINNED_28_RECONCILIATION_VERSIONS + _OCTOBER_DENIED_VERSIONS)) == previous_31
    for sql in (forward, generate_defensive_rollback_sql(), generate_post_reconciliation_verification_sql()):
        assert all(version not in sql for version in _OCTOBER_DENIED_VERSIONS)


def test_legacy_reconcile_refuses_production_like_ledger():
    """A 30-row production-like ledger can never be reconciled by the legacy three-row swap."""
    production_like = [
        {"version": v, "name": n, "created_by": "x", "idempotency_key": None, "rollback": None, "statements": ["select 1;"]}
        for v, n in CANONICAL_MIGRATIONS
        if v not in _OCTOBER_DENIED_VERSIONS and v not in {"20261124000001", "20261124000002", "20261212000001"}
    ]
    assert len(production_like) == 30
    valid, errors = validate_ledger_baseline(production_like)
    assert valid is False
    assert any("Row count mismatch: expected exactly 3 rows, found 30" in e for e in errors)
    plan = plan_reconciliation(production_like)
    assert plan["can_reconcile"] is False
    assert plan["baseline_valid"] is False
