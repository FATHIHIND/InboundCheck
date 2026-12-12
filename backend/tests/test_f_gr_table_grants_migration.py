"""Static contract for the F-GR forward-only worker-table privilege migration."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
NAME = "20261212000001_f_gr_revoke_client_privileges_outbox_and_events.sql"
MIGRATION = ROOT / "supabase" / "migrations" / NAME
TABLES = ("notification_outbox", "delivery_failure_events")


def sql() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def statements() -> str:
    return "\n".join(line for line in sql().splitlines() if not line.lstrip().startswith("--"))


def test_migration_exists_with_expected_version_and_is_newest():
    assert MIGRATION.is_file()
    assert sorted((ROOT / "supabase" / "migrations").glob("*.sql"))[-1] == MIGRATION


def test_revokes_all_from_public_anon_authenticated_on_both_tables():
    body = statements()
    for table in TABLES:
        assert f"REVOKE ALL ON TABLE public.{table} FROM PUBLIC, anon, authenticated;" in body


def test_clears_column_level_acls_via_attacl_loop():
    body = statements()
    assert "a.attacl IS NOT NULL" in body
    assert "a.attnum > 0 AND NOT a.attisdropped" in body
    assert "REVOKE ALL (%I) ON TABLE public.%I FROM PUBLIC, anon, authenticated" in body


def test_no_grant_statement_to_public_anon_or_authenticated():
    assert not re.search(r"\bGRANT\b[^;]*\bTO\s+(?:PUBLIC|anon|authenticated)\b", statements(), re.I | re.S)


def test_postconditions_check_each_privilege_separately_not_as_list():
    body = statements()
    assert "aclexplode(acldefault('r', 10::oid))" in body
    assert "has_table_privilege(x.role_name, t.tbl::regclass, p.privilege_type)" in body
    assert not re.search(r"has_table_privilege\([^)]*'(?:SELECT|INSERT),", body, re.I)


def test_postconditions_assert_service_role_select_insert_update_on_both_tables():
    body = statements()
    assert "('public.notification_outbox'), ('public.delivery_failure_events')" in body
    assert "('SELECT'), ('INSERT'), ('UPDATE')" in body
    assert "NOT has_table_privilege('service_role', t.tbl::regclass, p.priv)" in body


def test_transaction_wrapped_and_fails_closed():
    body = statements().strip()
    assert body.startswith("BEGIN;") and body.endswith("COMMIT;")
    assert body.count("RAISE EXCEPTION") >= 2


def test_does_not_alter_rls_policies_or_service_role_grants_or_drop_anything():
    body = statements()
    assert not re.search(r"\b(?:ALTER\s+POLICY|CREATE\s+POLICY|DROP\s+POLICY|DROP\s+TABLE|GRANT\s+ALL|DISABLE\s+ROW\s+LEVEL\s+SECURITY)\b", body, re.I)
    assert not re.search(r"\bREVOKE\b[^;]*\bFROM\s+service_role\b", body, re.I | re.S)


def test_manifest_lists_new_version_last_and_marks_it_non_reconciliation():
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    from reconcile_migration_ledger import CANONICAL_MIGRATIONS, NON_RECONCILIATION_VERSIONS, RECONCILIATION_MIGRATIONS

    assert len(CANONICAL_MIGRATIONS) == 36
    assert CANONICAL_MIGRATIONS[-1] == ("20261212000001", "f_gr_revoke_client_privileges_outbox_and_events")
    assert "20261212000001" in NON_RECONCILIATION_VERSIONS
    assert "20261212000001" not in {version for version, _ in RECONCILIATION_MIGRATIONS}


def test_historical_migration_bytes_unchanged_by_blob_id():
    rows = json.loads((ROOT / "supabase" / "tests" / "f_gr" / "baselines.json").read_text(encoding="utf-8"))["migrations"]
    assert len(rows) == 35
    for row in rows:
        path = f"supabase/migrations/{row['path']}"
        head = subprocess.run(["git", "rev-parse", f"HEAD:{path}"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        current = subprocess.run(["git", "hash-object", path], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        assert head == row["blob"] == current, path
