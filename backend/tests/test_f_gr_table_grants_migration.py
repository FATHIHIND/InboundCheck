"""Static contract for the F-GR forward-only worker-table privilege migration."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
NAME = "20261212000001_f_gr_revoke_client_privileges_outbox_and_events.sql"
MIGRATION = ROOT / "supabase" / "migrations" / NAME
TABLES = ("notification_outbox", "delivery_failure_events")
EXPECTED_BASELINES_LF_SHA256 = "2ac8ce315de57dfe2067484086f82871ab57f4e008691aebba4aea95d8787013"
EXPECTED_PIN_TABLE_SHA256 = "1cfc7b88e7af06bb695637e45aedfaf7358a614e95878fa524f514165a60a101"
EXPECTED_PIN_COUNT = 35
FGR_MIGRATION_NAME = NAME


def _git_blob_id(data: bytes) -> str:
    data = data.replace(b"\r\n", b"\n")
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def _load_pins(root: Path) -> list[dict[str, str]]:
    baseline = (root / "supabase/tests/f_gr/baselines.json").read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(baseline).hexdigest() != EXPECTED_BASELINES_LF_SHA256:
        raise ValueError("baseline digest mismatch")
    document = json.loads(baseline)
    pins = document["migrations"]
    if document["count"] != EXPECTED_PIN_COUNT or len(pins) != EXPECTED_PIN_COUNT:
        raise ValueError("baseline count mismatch")
    names = [row["path"] for row in pins]
    if names != sorted(set(names)) or any(not re.fullmatch(r"[0-9]{14}_[a-z0-9_]+\.sql", name) for name in names):
        raise ValueError("baseline names invalid")
    if any(not re.fullmatch(r"[0-9a-f]{40}", row["blob"]) for row in pins):
        raise ValueError("baseline blob id invalid")
    table = "".join(f"{row['path']}:{row['blob']}\n" for row in pins).encode("ascii")
    if hashlib.sha256(table).hexdigest() != EXPECTED_PIN_TABLE_SHA256:
        raise ValueError("baseline pin table digest mismatch")
    return pins


def _verify_historical_blobs(migrations_dir: Path, pins: list[dict[str, str]]) -> list[str]:
    expected = {row["path"] for row in pins} | {FGR_MIGRATION_NAME}
    actual = {path.name for path in migrations_dir.iterdir()}
    problems = set(actual ^ expected)
    for name in actual & expected:
        path = migrations_dir / name
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or (getattr(metadata, "st_file_attributes", 0) & 0x400):
            problems.add(name)
    for row in pins:
        name = row["path"]
        if name in problems:
            continue
        if _git_blob_id((migrations_dir / name).read_bytes()) != row["blob"]:
            problems.add(name)
    return sorted(problems)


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
    assert _verify_historical_blobs(ROOT / "supabase/migrations", _load_pins(ROOT)) == []


@pytest.mark.parametrize("data,expected", [
    (b"", "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"),
    (b"hello\n", "ce013625030ba8dba906f756967f9e9ca394464a"),
    (b"test content\n", "d670460b4b4aece5915caf5c68d12f560a9fe3e4"),
])
def test_git_blob_known_answers(data, expected):
    assert _git_blob_id(data) == expected


def test_git_blob_normalizes_only_crlf():
    assert _git_blob_id(b"hello\r\n") == _git_blob_id(b"hello\n")
    assert _git_blob_id(b"hello\r") != _git_blob_id(b"hello\n")
    assert _git_blob_id(b"hello \n") != _git_blob_id(b"hello\n")


def test_pin_manifest_integrity():
    pins = _load_pins(ROOT)
    assert len(pins) == EXPECTED_PIN_COUNT == 35
    assert hashlib.sha256((ROOT / "supabase/tests/f_gr/baselines.json").read_bytes().replace(b"\r\n", b"\n")).hexdigest() == EXPECTED_BASELINES_LF_SHA256
    table = "".join(f"{row['path']}:{row['blob']}\n" for row in pins).encode()
    assert hashlib.sha256(table).hexdigest() == EXPECTED_PIN_TABLE_SHA256
    names = [row["path"] for row in pins]
    assert names == sorted(set(names))
    assert all(re.fullmatch(r"[0-9]{14}_[a-z0-9_]+\.sql", name) for name in names)
    assert all(re.fullmatch(r"[0-9a-f]{40}", row["blob"]) for row in pins)


def test_exact_migration_inventory_coverage():
    pins = _load_pins(ROOT)
    directory = ROOT / "supabase/migrations"
    assert {p.name for p in directory.iterdir()} == {r["path"] for r in pins} | {FGR_MIGRATION_NAME}
    assert _verify_historical_blobs(directory, pins) == []


def _copy_fixture(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(ROOT / "supabase/migrations", root / "supabase/migrations")
    baseline = root / "supabase/tests/f_gr/baselines.json"
    baseline.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "supabase/tests/f_gr/baselines.json", baseline)
    return root, _load_pins(root)


@pytest.mark.parametrize("index", [0, 17, 34])
def test_tampered_first_middle_last_pin_is_named(tmp_path, index):
    root, pins = _copy_fixture(tmp_path)
    name = pins[index]["path"]
    path = root / "supabase/migrations" / name
    path.write_bytes(path.read_bytes() + b"x")
    assert _verify_historical_blobs(path.parent, pins) == [name]


@pytest.mark.parametrize("change", ["truncate", "empty", "delete"])
def test_truncated_empty_or_missing_pin_is_named(tmp_path, change):
    root, pins = _copy_fixture(tmp_path)
    name = pins[-1]["path"]
    path = root / "supabase/migrations" / name
    if change == "delete":
        path.unlink()
    elif change == "empty":
        path.write_bytes(b"")
    else:
        path.write_bytes(path.read_bytes()[:1])
    assert _verify_historical_blobs(path.parent, pins) == [name]


def test_unpinned_extra_file_is_named(tmp_path):
    root, pins = _copy_fixture(tmp_path)
    directory = root / "supabase/migrations"
    (directory / "extra.sql").write_text("SELECT 1;")
    assert _verify_historical_blobs(directory, pins) == ["extra.sql"]


def test_altered_in_memory_pin_is_named(tmp_path):
    root, pins = _copy_fixture(tmp_path)
    pins[-1] = {**pins[-1], "blob": pins[-1]["blob"][:8] + "0" * 32}
    assert _verify_historical_blobs(root / "supabase/migrations", pins) == [pins[-1]["path"]]


def test_altered_baseline_copy_is_rejected(tmp_path):
    root, _ = _copy_fixture(tmp_path)
    baseline = root / "supabase/tests/f_gr/baselines.json"
    baseline.write_bytes(baseline.read_bytes() + b" ")
    with pytest.raises(ValueError, match="baseline"):
        _load_pins(root)


@pytest.mark.parametrize("change", ["count", "blob"])
def test_pin_manifest_rejects_changed_count_or_table_with_updated_file_digest(tmp_path, monkeypatch, change):
    root, _ = _copy_fixture(tmp_path)
    baseline = root / "supabase/tests/f_gr/baselines.json"
    document = json.loads(baseline.read_text(encoding="utf-8"))
    if change == "count":
        document["count"] = 34
    else:
        document["migrations"][0]["blob"] = "0" * 40
    data = json.dumps(document).encode()
    baseline.write_bytes(data)
    monkeypatch.setitem(_load_pins.__globals__, "EXPECTED_BASELINES_LF_SHA256", hashlib.sha256(data).hexdigest())
    with pytest.raises(ValueError, match="baseline"):
        _load_pins(root)


def test_linked_migration_is_named_if_supported(tmp_path):
    root, pins = _copy_fixture(tmp_path)
    name = pins[0]["path"]
    path = root / "supabase/migrations" / name
    target = tmp_path / "target.sql"
    path.rename(target)
    try:
        path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    assert _verify_historical_blobs(path.parent, pins) == [name]


def test_reparse_point_is_named(tmp_path, monkeypatch):
    root, pins = _copy_fixture(tmp_path)
    name = pins[0]["path"]
    path = root / "supabase/migrations" / name
    original_lstat = Path.lstat

    def reparse_lstat(self):
        result = original_lstat(self)
        if self == path:
            return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
        return result

    monkeypatch.setattr(Path, "lstat", reparse_lstat)
    assert _verify_historical_blobs(path.parent, pins) == [name]


def test_crlf_copy_of_all_pins_verifies(tmp_path):
    root, pins = _copy_fixture(tmp_path)
    directory = root / "supabase/migrations"
    for row in pins:
        path = directory / row["path"]
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert _verify_historical_blobs(directory, pins) == []


def test_integrity_module_has_no_process_or_network_imports_or_calls():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    forbidden = {"subprocess", "socket", "urllib", "requests", "httpx"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not ({alias.name.split(".")[0] for alias in node.names} & forbidden)
        if isinstance(node, ast.ImportFrom):
            assert node.module is None or node.module.split(".")[0] not in forbidden
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            assert not (node.func.value.id == "os" and node.func.attr in {"system", "popen", "exec", "spawn"})
