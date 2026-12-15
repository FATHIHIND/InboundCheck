"""CS-OCT-GUARD: pins, fail-closed guard and release-directory tests (tests 1-27).

All tests run the guard in-process through ``main(argv)`` on synthetic trees under
``tmp_path``. No subprocess, network, database or dotenv access is used. The three
unsafe October migrations stay in the repository; the guard must keep them out of
every directory a release runs from.
"""
import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from reconcile_migration_ledger import CANONICAL_MIGRATIONS  # noqa: E402

DENIED = (
    {
        "version": "20261029000001",
        "name": "durable_failover_dispatch_intent_and_quarantine",
        "git_blob": "64709bb91faf1f293396890b76faab467267ed38",
        "sha256_lf": "a575bd1254adcf91603e5317bb48cf96f0a2aac40ce36cfa92686cf83a06bc46",
        "bytes": 11291,
        "disposition": "PARTIALLY_SUPERSEDED",
    },
    {
        "version": "20261031000001",
        "name": "harden_worker_rpc_acls_and_overloads",
        "git_blob": "1653b35f005fdc0be9523e0ccf78a33c727541de",
        "sha256_lf": "7b0276a80420373cf1b5664865bd0ae0e5227f993901846a7a6ee58ed6432207",
        "bytes": 10207,
        "disposition": "OBSOLETE",
    },
    {
        "version": "20261031000002",
        "name": "durable_notification_outbox_and_retry_scheduling",
        "git_blob": "dae6fc7862ae17b54d8d52b623f9f6a6b26eb868",
        "sha256_lf": "fef38033f3fe28d1cf21334bedb67570d156c5bc05223161ba15d74f4c514494",
        "bytes": 15407,
        "disposition": "UNSAFE",
    },
)
DENIED_V = [d["version"] for d in DENIED]
PLANNED = ["20261124000001", "20261124000002", "20261212000001"]
MANIFEST = [v for v, _ in CANONICAL_MIGRATIONS]
NAMES = dict(CANONICAL_MIGRATIONS)
PROD_LEDGER = [v for v in MANIFEST if v not in DENIED_V and v not in PLANNED]
LEDGER_MAX = "20261107000002"
RUNBOOK_REL = "docs/operations/MIGRATION_RELEASE_GUARD.md"
GUARD_PATH = SCRIPTS / "guard_unsafe_migrations.py"


# ---------------------------------------------------------------- helpers
def load_guard():
    spec = importlib.util.spec_from_file_location("guard_unsafe_migrations_under_test", GUARD_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(capsys, *argv):
    guard = load_guard()
    capsys.readouterr()
    code = guard.main([str(a) for a in argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def rules(err):
    return {m.group(1) for m in re.finditer(r"^FAIL (\S+)", err, re.M)}


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def write_versions(path: Path, versions) -> Path:
    path.write_text("".join(f"{v}\n" for v in versions), encoding="ascii", newline="")
    return path


def make_root(tmp_path: Path, name: str = "root") -> Path:
    root = tmp_path / name
    (root / "scripts").mkdir(parents=True)
    (root / "supabase").mkdir()
    (root / "docs" / "operations").mkdir(parents=True)
    shutil.copy2(SCRIPTS / "reconcile_migration_ledger.py", root / "scripts" / "reconcile_migration_ledger.py")
    shutil.copy2(REPO_ROOT / "supabase" / "migration-deny.json", root / "supabase" / "migration-deny.json")
    shutil.copytree(REPO_ROOT / "supabase" / "migrations", root / "supabase" / "migrations")
    shutil.copy2(REPO_ROOT / RUNBOOK_REL, root / RUNBOOK_REL)
    return root


def inputs(tmp_path: Path, ledger=None, planned=None):
    ledger_file = write_versions(tmp_path / "ledger.txt", PROD_LEDGER if ledger is None else ledger)
    planned_file = write_versions(tmp_path / "planned.txt", PLANNED if planned is None else planned)
    return ledger_file, planned_file


def release_args(root, ledger_file, planned_file):
    return ["--root", root, "--ledger-versions", ledger_file, "--planned-versions", planned_file]


def prepared(tmp_path, capsys, planned=None):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path, planned=planned)
    out = tmp_path / "release-dir"
    code, stdout, stderr = run(capsys, "--prepare-release", "--out", out, *release_args(root, ledger_file, planned_file))
    assert code == 0 and re.fullmatch(r"PASS prepare-release [0-9a-f]{64}\n", stdout) and stderr == ""
    return root, ledger_file, planned_file, out


def dry_run_text(versions):
    return "".join(f"Applying migration {v}_{NAMES[v]}.sql...\n" for v in versions) + "Finished (dry run).\n"


def list_tree(base: Path):
    return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())


# ---------------------------------------------------------------- 1-5 pins
def test_inventory_assumptions_hold():
    assert len(MANIFEST) == 36
    assert len(PROD_LEDGER) == 30
    assert max(PROD_LEDGER) == LEDGER_MAX


@pytest.mark.parametrize("pin", DENIED, ids=DENIED_V)
def test_deny_file_pins_exact_three_versions(pin):
    data = json.loads((REPO_ROOT / "supabase" / "migration-deny.json").read_text(encoding="utf-8"))
    assert set(data) == {"version", "denied"}
    assert data["version"] == 1
    assert [e["version"] for e in data["denied"]] == DENIED_V
    entry = next(e for e in data["denied"] if e["version"] == pin["version"])
    assert set(entry) == {"version", "name", "git_blob", "sha256_lf", "bytes", "disposition", "reason"}
    for key, value in pin.items():
        assert entry[key] == value
    assert 20 <= len(entry["reason"]) <= 300 and entry["reason"].isascii()


def _mutate(fn):
    def apply(data):
        fn(data)
        return json.dumps(data, indent=2)
    return apply


DENY_MUTATIONS = {
    "extra_top_key": _mutate(lambda d: d.update(extra=1)),
    "extra_entry_key": _mutate(lambda d: d["denied"][0].update(extra=1)),
    "wrong_version": _mutate(lambda d: d.update(version=2)),
    "duplicate_entry": _mutate(lambda d: d["denied"].__setitem__(2, dict(d["denied"][1]))),
    "unordered": _mutate(lambda d: d["denied"].reverse()),
    "two_entries": _mutate(lambda d: d["denied"].pop()),
    "bad_blob_hex": _mutate(lambda d: d["denied"][0].update(git_blob="z" * 40)),
    "short_sha": _mutate(lambda d: d["denied"][1].update(sha256_lf="ab" * 8)),
    "zero_bytes": _mutate(lambda d: d["denied"][2].update(bytes=0)),
    "bool_bytes": _mutate(lambda d: d["denied"][2].update(bytes=True)),
    "short_reason": _mutate(lambda d: d["denied"][0].update(reason="too short")),
    "bad_disposition": _mutate(lambda d: d["denied"][0].update(disposition="FINE")),
    "bad_json": lambda d: "{not json",
}


@pytest.mark.parametrize("case", sorted(DENY_MUTATIONS))
def test_deny_file_schema_rejects_malformed_shapes(tmp_path, capsys, case):
    root = make_root(tmp_path)
    deny = root / "supabase" / "migration-deny.json"
    deny.write_text(DENY_MUTATIONS[case](json.loads(deny.read_text(encoding="utf-8"))), encoding="utf-8")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert code == 2
    assert out == ""
    assert "C1" in rules(err)


def test_deny_file_rejects_repeated_json_key_within_entry(tmp_path, capsys):
    root = make_root(tmp_path)
    deny = root / "supabase" / "migration-deny.json"
    data = deny.read_text(encoding="utf-8")
    assert data.count('"version": "20261029000001"') == 1
    deny.write_text(data.replace('"version": "20261029000001"',
                                 '"version": "20261029000001", "version": "20261029000001"'), encoding="utf-8")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert code == 2 and out == "" and "C1" in rules(err)


@pytest.mark.parametrize("case", ["duplicate", "out_of_order"])
def test_manifest_rejects_duplicate_or_out_of_order_versions(case, tmp_path, capsys):
    root = make_root(tmp_path)
    manifest = root / "scripts" / "reconcile_migration_ledger.py"
    source = manifest.read_text(encoding="utf-8")
    first = '    ("20260903000001", "complete_production_schema"),'
    second = '    ("20260904000001", "fix_handle_new_user_trigger"),'
    assert source.count(first) == source.count(second) == 1
    if case == "duplicate":
        changed = source.replace(second, first, 1)
    else:
        changed = source.replace(first + "\n" + second, second + "\n" + first, 1)
        assert changed != source
    manifest.write_text(changed, encoding="utf-8")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert code == 2 and out == "" and "C2" in rules(err)


@pytest.mark.parametrize("pin", DENIED, ids=DENIED_V)
def test_real_repo_files_match_pins_lf_normalized(pin, tmp_path, capsys):
    path = REPO_ROOT / "supabase" / "migrations" / f"{pin['version']}_{pin['name']}.sql"
    lf = path.read_bytes().replace(b"\r\n", b"\n")
    assert git_blob_id(lf) == pin["git_blob"]
    assert hashlib.sha256(lf).hexdigest() == pin["sha256_lf"]
    assert len(lf) == pin["bytes"]
    root = make_root(tmp_path)
    for sql in (root / "supabase" / "migrations").glob("*.sql"):
        sql.write_bytes(sql.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert (code, out, err) == (0, "PASS check-repo\n", "")


@pytest.mark.parametrize("pin", DENIED, ids=DENIED_V)
def test_tampered_denied_file_fails_check_repo(pin, tmp_path, capsys):
    root = make_root(tmp_path)
    target = root / "supabase" / "migrations" / f"{pin['version']}_{pin['name']}.sql"
    target.write_bytes(target.read_bytes() + b"-")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert code == 2
    assert out == ""
    assert "C3" in rules(err)
    assert pin["version"] in err


def test_check_repo_passes_on_repository(capsys):
    code, out, err = run(capsys, "--check-repo")
    assert (code, out, err) == (0, "PASS check-repo\n", "")


@pytest.mark.parametrize("case", ["missing_denied_file", "extra_readme_file"])
def test_check_repo_inventory_rules(tmp_path, capsys, case):
    root = make_root(tmp_path)
    migrations = root / "supabase" / "migrations"
    if case == "missing_denied_file":
        (migrations / f"{DENIED[0]['version']}_{DENIED[0]['name']}.sql").unlink()
        expected = "C2"
    else:
        (migrations / "README.txt").write_text("x", encoding="ascii")
        expected = "C5"
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert code == 2 and out == ""
    assert expected in rules(err)


# ---------------------------------------------------------------- 6-14 release rules
def test_release_passes_for_production_like_ledger_and_prepares_and_verifies(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path)
    assert run(capsys, *release_args(root, ledger_file, planned_file)) == (0, "PASS release\n", "")
    out = tmp_path / "rel"
    assert run(capsys, "--prepare-release", "--out", out, *release_args(root, ledger_file, planned_file))[0] == 0
    code, stdout, stderr = run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, planned_file))
    assert code == 0 and re.fullmatch(r"PASS verify-release-dir [0-9a-f]{64}\n", stdout) and stderr == ""


@pytest.mark.parametrize("version", DENIED_V)
def test_planned_denied_version_fails(version, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path, planned=PLANNED + [version])
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L2" in rules(err)
    assert version in err


def test_planned_below_ledger_max_fails_even_if_not_denied(tmp_path, capsys):
    root = make_root(tmp_path)
    older = "20260903000001"
    assert older in PROD_LEDGER and older not in DENIED_V
    ledger = [v for v in PROD_LEDGER if v != older]
    ledger_file, planned_file = inputs(tmp_path, ledger=ledger, planned=[older] + PLANNED)
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L3" in rules(err)
    assert older in err


@pytest.mark.parametrize("case", ["removed_from_ledger", "synthetic_old_policy_file"])
def test_unexplained_below_max_pending_fails(case, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger = list(PROD_LEDGER)
    if case == "removed_from_ledger":
        ledger.remove("20260903000001")
        unexplained = "20260903000001"
    else:
        unexplained = "20261013000001"
        script = root / "scripts" / "reconcile_migration_ledger.py"
        text = script.read_text(encoding="utf-8")
        anchor = '    ("20261029000001",'
        assert text.count(anchor) == 1
        script.write_text(text.replace(anchor, f'    ("{unexplained}", "synthetic_old_policy"),\n{anchor}'), encoding="utf-8")
        (root / "supabase" / "migrations" / f"{unexplained}_synthetic_old_policy.sql").write_text("select 1;\n", encoding="ascii")
    ledger_file, planned_file = inputs(tmp_path, ledger=ledger)
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L4" in rules(err)
    assert unexplained in err


@pytest.mark.parametrize("version", DENIED_V)
def test_ledger_containing_denied_version_fails(version, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path, ledger=sorted(PROD_LEDGER + [version]))
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L1" in rules(err)
    assert version in err


def test_unknown_ledger_version_fails(tmp_path, capsys):
    root = make_root(tmp_path)
    unknown = "20260903000000"
    ledger_file, planned_file = inputs(tmp_path, ledger=[unknown] + PROD_LEDGER)
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == "" and "L5" in rules(err) and unknown in err


@pytest.mark.parametrize("extra", ["20260903000001", "20261999999999"], ids=["already_in_ledger", "unknown_version"])
def test_planned_already_in_ledger_or_unknown_fails(extra, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path, planned=PLANNED + [extra])
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L2" in rules(err)


@pytest.mark.parametrize("case", [
    "empty_ledger", "empty_planned", "non_numeric", "thirteen_digits", "trailing_space", "crlf_line_endings",
    "duplicate_ledger_entry", "comment_line", "missing_ledger_file", "binary_garbage",
])
def test_malformed_empty_or_non_numeric_inputs_fail_closed(case, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path)
    if case == "empty_ledger":
        ledger_file.write_text("", encoding="ascii")
    elif case == "empty_planned":
        planned_file.write_text("\n\n", encoding="ascii")
    elif case == "non_numeric":
        planned_file.write_text("2026112400000x\n", encoding="ascii")
    elif case == "thirteen_digits":
        planned_file.write_text("2026112400001\n", encoding="ascii")
    elif case == "trailing_space":
        planned_file.write_text("20261124000001 \n", encoding="ascii")
    elif case == "crlf_line_endings":
        planned_file.write_bytes(b"20261124000001\r\n20261124000002\r\n20261212000001\r\n")
    elif case == "duplicate_ledger_entry":
        ledger_file.write_text("".join(f"{v}\n" for v in PROD_LEDGER + [PROD_LEDGER[0]]), encoding="ascii")
    elif case == "comment_line":
        planned_file.write_text("# planned\n20261124000001\n", encoding="ascii")
    elif case == "missing_ledger_file":
        ledger_file.unlink()
    else:
        ledger_file.write_bytes(b"\x00\xff\xfe" * 10)
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "L0" in rules(err)


@pytest.mark.parametrize("input_file", ["ledger", "planned"])
def test_crlf_version_files_fail_closed(input_file, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    target = ledger if input_file == "ledger" else planned
    target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))
    code, out, err = run(capsys, *release_args(root, ledger, planned))
    assert code == 2 and out == "" and "L0" in rules(err)


def test_missing_deny_file_fails_closed(tmp_path, capsys):
    root = make_root(tmp_path)
    (root / "supabase" / "migration-deny.json").unlink()
    ledger_file, planned_file = inputs(tmp_path)
    code, out, err = run(capsys, *release_args(root, ledger_file, planned_file))
    assert code == 2 and out == ""
    assert "C1" in rules(err)


def test_release_requires_both_inputs_and_rejects_unknown_arguments(tmp_path, capsys):
    ledger_file, planned_file = inputs(tmp_path)
    for argv in ([], ["--ledger-versions", ledger_file], ["--planned-versions", planned_file], ["--bogus"],
                 ["--check-repo", "--prepare-release"]):
        code, out, err = run(capsys, *argv)
        assert code == 2 and out == ""
        assert "A0" in rules(err)


def test_output_names_versions_only_never_file_content(tmp_path, capsys):
    root = make_root(tmp_path)
    tampered = root / "supabase" / "migrations" / f"{DENIED[2]['version']}_{DENIED[2]['name']}.sql"
    tampered.write_bytes(tampered.read_bytes() + b"-")
    collected = []
    collected.extend(run(capsys, "--check-repo", "--root", root)[1:])
    ledger_file, planned_file = inputs(tmp_path, ledger=sorted(PROD_LEDGER + DENIED_V), planned=PLANNED + DENIED_V)
    collected.extend(run(capsys, *release_args(root, ledger_file, planned_file))[1:])
    text = "".join(collected)
    assert "FAIL" in text
    for pin in DENIED:
        source = (REPO_ROOT / "supabase" / "migrations" / f"{pin['version']}_{pin['name']}.sql").read_text(encoding="utf-8")
        for line in source.splitlines():
            if len(line.strip()) >= 24:
                assert line.strip() not in text


def test_print_allowed_plan_excludes_denied(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger_file, _ = inputs(tmp_path)
    code, out, err = run(capsys, "--print-allowed-plan", "--root", root, "--ledger-versions", ledger_file)
    assert (code, out, err) == (0, "".join(f"{v}\n" for v in PLANNED), "")
    partial, _ = inputs(tmp_path, ledger=PROD_LEDGER + PLANNED[:2])
    code, out, err = run(capsys, "--print-allowed-plan", "--root", root, "--ledger-versions", partial)
    assert (code, out, err) == (0, "20261212000001\n", "")
    gap, _ = inputs(tmp_path, ledger=[v for v in PROD_LEDGER if v != "20260903000001"])
    code, out, err = run(capsys, "--print-allowed-plan", "--root", root, "--ledger-versions", gap)
    assert code == 2 and out == ""
    assert "L4" in rules(err)


# ---------------------------------------------------------------- 15-18 static properties
def test_guard_source_is_stdlib_only_no_network_db_dotenv_subprocess():
    tree = ast.parse(GUARD_PATH.read_text(encoding="utf-8"))
    allowed = {"__future__", "argparse", "ast", "hashlib", "json", "os", "pathlib", "re", "sys", "typing"}
    imported = set()
    banned_names = {"subprocess", "socket", "urllib", "http", "ssl", "requests", "dotenv", "psycopg", "supabase",
                    "eval", "exec", "__import__", "system", "popen", "environ", "getenv", "importlib"}
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
    assert imported <= allowed
    assert used.isdisjoint(banned_names)


def _non_reconciliation_literal():
    tree = ast.parse((SCRIPTS / "reconcile_migration_ledger.py").read_text(encoding="utf-8-sig"))
    found = [n for n in tree.body if isinstance(n, ast.Assign)
             and any(isinstance(t, ast.Name) and t.id == "NON_RECONCILIATION_VERSIONS" for t in n.targets)]
    assert len(found) == 1
    call = found[0].value
    assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "frozenset"
    assert len(call.args) == 1 and not call.keywords
    values = ast.literal_eval(call.args[0])
    assert len(values) == len(set(values))
    return set(values)


def test_non_reconciliation_frozenset_covers_denied_and_is_single_literal():
    expected = {"20261107000001", "20261107000002", "20261124000001", "20261124000002", "20261212000001", *DENIED_V}
    assert _non_reconciliation_literal() == expected


def test_reconcile_outputs_never_contain_denied_versions():
    import reconcile_migration_ledger as legacy

    texts = [
        legacy.generate_forward_reconciliation_sql(),
        legacy.generate_defensive_rollback_sql(),
        legacy.generate_post_reconciliation_verification_sql(),
        json.dumps(legacy.plan_reconciliation([]), default=str),
    ]
    for text in texts:
        for version in DENIED_V:
            assert version not in text
        for pin in DENIED:
            assert pin["name"] not in text


def test_reconciliation_row_count_is_28():
    import reconcile_migration_ledger as legacy

    assert len(legacy.RECONCILIATION_MIGRATIONS) == 28
    assert len(legacy.CANONICAL_MIGRATIONS) == 36


# ---------------------------------------------------------------- 19-26 prepared release directory
def test_prepare_release_contains_exactly_ledger_union_planned_no_denied_no_unplanned(tmp_path, capsys):
    root, _, _, out = prepared(tmp_path, capsys)
    expected = sorted(f"supabase/migrations/{v}_{NAMES[v]}.sql" for v in PROD_LEDGER + PLANNED)
    assert list_tree(out) == sorted(expected + ["RELEASE-MANIFEST.json"])
    assert len(expected) == 33


def test_prepare_release_staged_plan_leaves_unplanned_pending_file_absent(tmp_path, capsys):
    _, _, _, out = prepared(tmp_path, capsys, planned=PLANNED[:1])
    names = list_tree(out)
    assert f"supabase/migrations/{PLANNED[0]}_{NAMES[PLANNED[0]]}.sql" in names
    for absent in PLANNED[1:] + DENIED_V:
        assert not any(absent in name for name in names)


def test_prepared_files_byte_equal_to_repo_and_lf_preserved(tmp_path, capsys):
    root, _, _, out = prepared(tmp_path, capsys)
    manifest = json.loads((out / "RELEASE-MANIFEST.json").read_text(encoding="utf-8"))
    for version in PROD_LEDGER + PLANNED:
        rel = f"supabase/migrations/{version}_{NAMES[version]}.sql"
        data = (out / rel).read_bytes()
        assert data == (root / rel).read_bytes()
        assert b"\r" not in data
    assert manifest["ledger_max"] == LEDGER_MAX
    assert manifest["planned_versions"] == PLANNED
    assert manifest["excluded_denied_versions"] == DENIED_V
    assert {f["version"] for f in manifest["files"]} == set(PROD_LEDGER + PLANNED)
    for f in manifest["files"]:
        rel = f"supabase/migrations/{f['version']}_{NAMES[f['version']]}.sql"
        assert f["sha256"] == hashlib.sha256((out / rel).read_bytes()).hexdigest()


def test_prepare_rejects_source_file_with_cr_bytes_without_creating_output(tmp_path, capsys):
    root = make_root(tmp_path)
    victim = root / "supabase" / "migrations" / f"{PLANNED[0]}_{NAMES[PLANNED[0]]}.sql"
    victim.write_bytes(victim.read_bytes().replace(b"\n", b"\r\n"))
    ledger_file, planned_file = inputs(tmp_path)
    out = tmp_path / "rel"
    code, stdout, err = run(capsys, "--prepare-release", "--out", out, *release_args(root, ledger_file, planned_file))
    assert code == 2 and stdout == ""
    assert "P2" in rules(err)
    assert not out.exists()


def test_prepare_copies_config_toml_byte_for_byte_when_present(tmp_path, capsys):
    root = make_root(tmp_path)
    (root / "supabase" / "config.toml").write_bytes(b"project_id = \"x\"\n")
    ledger_file, planned_file = inputs(tmp_path)
    out = tmp_path / "rel"
    assert run(capsys, "--prepare-release", "--out", out, *release_args(root, ledger_file, planned_file))[0] == 0
    assert (out / "supabase" / "config.toml").read_bytes() == b"project_id = \"x\"\n"
    assert run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, planned_file))[0] == 0


PREPARE_FAILURES = {
    "unknown_ledger_version": ("L5", lambda t, r: dict(ledger=PROD_LEDGER + ["20261999999999"]), None),
    "existing_dir": ("P1", lambda t, r: {}, lambda t, r: (t / "rel").mkdir() or t / "rel"),
    "dir_inside_repo": ("P1", lambda t, r: {}, lambda t, r: r / "rel"),
    "dir_parent_missing": ("P1", lambda t, r: {}, lambda t, r: t / "nope" / "rel"),
    "planned_empty": ("L0", lambda t, r: dict(planned=[]), None),
    "planned_unknown": ("L2", lambda t, r: dict(planned=PLANNED + ["20261999999999"]), None),
    "planned_denied": ("L2", lambda t, r: dict(planned=PLANNED + [DENIED_V[0]]), None),
    "planned_below_max": ("L3", lambda t, r: dict(ledger=[v for v in PROD_LEDGER if v != "20260903000001"],
                                                  planned=["20260903000001"] + PLANNED), None),
}


@pytest.mark.parametrize("case", sorted(PREPARE_FAILURES))
def test_prepare_fails_closed_and_creates_nothing(case, tmp_path, capsys):
    rule, make_inputs, make_out = PREPARE_FAILURES[case]
    root = make_root(tmp_path)
    ledger_file, planned_file = inputs(tmp_path, **make_inputs(tmp_path, root))
    out = make_out(tmp_path, root) if make_out else tmp_path / "rel"
    existed_before = out.exists()
    before = list_tree(out) if existed_before else None
    code, stdout, err = run(capsys, "--prepare-release", "--out", out, *release_args(root, ledger_file, planned_file))
    assert code == 2 and stdout == ""
    assert rule in rules(err)
    assert out.exists() == existed_before
    if existed_before:
        assert list_tree(out) == before


def _mutate_release_dir(case, root, out):
    migrations = out / "supabase" / "migrations"
    victim = migrations / f"{PLANNED[0]}_{NAMES[PLANNED[0]]}.sql"
    if case == "extra_file":
        (migrations / "99999999999999_extra.sql").write_text("select 1;\n", encoding="ascii")
    elif case == "missing_file":
        victim.unlink()
    elif case == "modified_byte":
        victim.write_bytes(victim.read_bytes() + b" ")
    elif case == "injected_denied_file":
        name = f"{DENIED[2]['version']}_{DENIED[2]['name']}.sql"
        shutil.copy2(root / "supabase" / "migrations" / name, migrations / name)
    elif case == "manifest_mismatch":
        path = out / "RELEASE-MANIFEST.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["ledger_max"] = "20260101000000"
        path.write_text(json.dumps(data), encoding="utf-8")
    elif case == "manifest_missing":
        (out / "RELEASE-MANIFEST.json").unlink()
    elif case == "extra_top_level_file":
        (out / "notes.txt").write_text("x", encoding="ascii")
    elif case == "config_toml_injected":
        (out / "supabase" / "config.toml").write_text("x = 1\n", encoding="ascii")
    else:
        raise AssertionError(case)


@pytest.mark.parametrize("case", ["extra_file", "missing_file", "modified_byte", "injected_denied_file",
                                  "manifest_mismatch", "manifest_missing", "extra_top_level_file", "config_toml_injected"])
def test_verify_release_dir_fails_on_extra_missing_modified_or_injected_files(case, tmp_path, capsys):
    root, ledger_file, planned_file, out = prepared(tmp_path, capsys)
    _mutate_release_dir(case, root, out)
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, planned_file))
    assert code == 2 and stdout == ""
    assert "V1" in rules(err)


def test_verify_release_dir_rejects_inputs_that_differ_from_the_prepared_plan(tmp_path, capsys):
    root, ledger_file, _, out = prepared(tmp_path, capsys)
    other_planned = write_versions(tmp_path / "other-planned.txt", PLANNED[:2])
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, other_planned))
    assert code == 2 and stdout == ""
    assert "V1" in rules(err)


def test_dry_run_output_must_equal_planned_set(tmp_path, capsys):
    root, ledger_file, planned_file, out = prepared(tmp_path, capsys)
    base = ["--verify-release-dir", out, *release_args(root, ledger_file, planned_file), "--dry-run-output"]
    good = tmp_path / "dry-good.txt"
    good.write_text(dry_run_text(PLANNED), encoding="utf-8")
    code, stdout, stderr = run(capsys, *base, good)
    assert code == 0 and re.fullmatch(r"PASS verify-release-dir [0-9a-f]{64}\n", stdout) and stderr == ""
    cases = {
        "extra_denied_version": dry_run_text(PLANNED + [DENIED_V[2]]),
        "extra_unplanned_version": dry_run_text(PLANNED + ["20261107000002"]),
        "missing_one": dry_run_text(PLANNED[:2]),
        "empty": "",
        "garbage": "nothing to see here 123\n",
        "version_without_underscore": "20261124000001\n20261124000002\n20261212000001\n",
    }
    for label, text in cases.items():
        path = tmp_path / f"dry-{label}.txt"
        path.write_text(text, encoding="utf-8")
        code, stdout, err = run(capsys, *base, path)
        assert code == 2, label
        assert stdout == "", label
        assert "V2" in rules(err), label
    binary = tmp_path / "dry-binary.txt"
    binary.write_bytes(b"\x00\x01\x02")
    code, stdout, err = run(capsys, *base, binary)
    assert code == 2 and "V2" in rules(err)
    code, stdout, err = run(capsys, *base, tmp_path / "does-not-exist.txt")
    assert code == 2 and "V2" in rules(err)


def test_post_release_requires_ledger_equals_before_union_planned_and_no_denied(tmp_path, capsys):
    before = write_versions(tmp_path / "before.txt", PROD_LEDGER)
    planned = write_versions(tmp_path / "planned.txt", PLANNED)
    after = write_versions(tmp_path / "after.txt", sorted(PROD_LEDGER + PLANNED))
    base = ["--verify-post-release", "--ledger-before", before, "--planned-versions", planned, "--ledger-after"]
    assert run(capsys, *base, after) == (0, "PASS verify-post-release\n", "")
    bad = {
        "missing_planned": PROD_LEDGER + PLANNED[:2],
        "unchanged": PROD_LEDGER,
        "extra_unplanned": PROD_LEDGER + PLANNED + ["20261999999999"],
        "denied_added": PROD_LEDGER + PLANNED + [DENIED_V[1]],
        "before_row_lost": PROD_LEDGER[1:] + PLANNED,
    }
    for label, versions in bad.items():
        path = write_versions(tmp_path / f"after-{label}.txt", sorted(versions))
        code, stdout, err = run(capsys, *base, path)
        assert code == 2 and stdout == "", label
        assert "R1" in rules(err), label
    empty = tmp_path / "after-empty.txt"
    empty.write_text("", encoding="ascii")
    code, stdout, err = run(capsys, *base, empty)
    assert code == 2 and "L0" in rules(err)


def test_production_like_end_to_end(tmp_path, capsys):
    root, ledger_file, planned_file, out = prepared(tmp_path, capsys)
    in_dir = {Path(p).name.split("_")[0] for p in list_tree(out / "supabase" / "migrations")}
    assert in_dir == set(PROD_LEDGER + PLANNED)
    assert len(in_dir) == 33
    pending_in_dir = in_dir - set(PROD_LEDGER)
    assert pending_in_dir == set(PLANNED)
    assert all(v > LEDGER_MAX for v in pending_in_dir)
    assert in_dir.isdisjoint(DENIED_V)
    dry = tmp_path / "dry.txt"
    dry.write_text(dry_run_text(PLANNED), encoding="utf-8")
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, planned_file),
                            "--dry-run-output", dry)
    assert code == 0 and re.fullmatch(r"PASS verify-release-dir [0-9a-f]{64}\n", stdout) and err == ""
    after = write_versions(tmp_path / "after.txt", sorted(PROD_LEDGER + PLANNED))
    code, stdout, err = run(capsys, "--verify-post-release", "--ledger-before", ledger_file, "--ledger-after", after,
                            "--planned-versions", planned_file)
    assert (code, stdout, err) == (0, "PASS verify-post-release\n", "")


def test_deadlock_regression_denied_files_remain_in_repo_yet_release_succeeds(tmp_path, capsys):
    root, ledger_file, planned_file, out = prepared(tmp_path, capsys)
    for pin in DENIED:
        assert (REPO_ROOT / "supabase" / "migrations" / f"{pin['version']}_{pin['name']}.sql").is_file()
        assert (root / "supabase" / "migrations" / f"{pin['version']}_{pin['name']}.sql").is_file()
    assert len(list((root / "supabase" / "migrations").glob("*.sql"))) == 36
    for path in out.rglob("*"):
        for version in DENIED_V:
            assert version not in path.name
    dry = tmp_path / "dry-denied.txt"
    dry.write_text(dry_run_text(PLANNED + [DENIED_V[0]]), encoding="utf-8")
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger_file, planned_file),
                            "--dry-run-output", dry)
    assert code == 2 and "V2" in rules(err)


# ---------------------------------------------------------------- 27 runbook structure
PROHIBITED_TOKENS = ("--include-all", "migration repair", "insert into supabase_migrations", "supabase db reset")
STEP_TOKENS = {
    1: ["schema_migrations"],
    2: ["planned"],
    3: ["--ledger-versions", "--planned-versions", "exit 0"],
    4: ["--prepare-release", "--out", "exit 0"],
    5: ["--verify-release-dir", "exit 0"],
    6: ["--workdir", "--dry-run"],
    7: ["--verify-release-dir", "--dry-run-output", "exit 0"],
    8: ["--workdir", "only after step 7"],
    9: ["--verify-post-release", "--ledger-before", "--ledger-after", "exit 0"],
}


def _split_runbook(text):
    outside, prohibited_blocks, steps = [], [], {}
    in_block, current_step = False, None
    for line in text.splitlines():
        if line.strip() == "```prohibited":
            assert not in_block
            in_block = True
            prohibited_blocks.append([])
            continue
        if in_block:
            if line.strip() == "```":
                in_block = False
            else:
                prohibited_blocks[-1].append(line)
            continue
        outside.append(line)
        heading = re.match(r"^### STEP ([1-9]) ", line)
        if heading:
            number = int(heading.group(1))
            assert number not in steps
            steps[number] = []
            current_step = number
        elif re.match(r"^#{1,3} ", line):
            current_step = None
        elif current_step is not None:
            steps[current_step].append(line)
    assert not in_block
    return outside, prohibited_blocks, steps


def test_runbook_structure_and_prohibited_tokens_only_in_prohibited_block():
    text = (REPO_ROOT / RUNBOOK_REL).read_text(encoding="utf-8")
    outside, blocks, steps = _split_runbook(text)
    assert sorted(steps) == list(range(1, 10))
    order = [int(m.group(1)) for line in outside if (m := re.match(r"^### STEP ([1-9]) ", line))]
    assert order == list(range(1, 10))
    for number, tokens in STEP_TOKENS.items():
        body = "\n".join(steps[number])
        for token in tokens:
            assert token in body, (number, token)
    assert not re.search(r"--dry-run(?:\s|$)", "\n".join(steps[8]))
    assert len(blocks) == 1
    outside_text = "\n".join(outside)
    lowered = outside_text.lower()
    for token in PROHIBITED_TOKENS:
        assert token not in lowered, token
    block_text = "\n".join(blocks[0]).lower()
    for token in PROHIBITED_TOKENS:
        assert token in block_text, token
    pushes = re.findall(r"^.*db push.*$", outside_text, re.M)
    assert len(pushes) == 2
    assert all("--workdir" in line for line in pushes)
    assert sum(bool(re.search(r"--dry-run(?:\s|$)", line)) for line in pushes) == 1
    apply_line = pushes[1]
    assert "--verify-release-dir" in apply_line and "--expect-tree-sha256" in apply_line
    assert "--dry-run-output" in apply_line and " && supabase db push" in apply_line
    for fence in re.findall(r"```bash\n(.*?)```", outside_text + "\n", re.S):
        assert ";" not in fence and "||" not in fence
    assert "\\d{14}_" in outside_text


@pytest.mark.parametrize("command", ["supabase db reset --linked", "supabase  db\treset --linked"])
def test_runbook_rejects_reset_and_whitespace_evasion(command, tmp_path):
    root = make_root(tmp_path)
    runbook = root / RUNBOOK_REL
    runbook.write_text(runbook.read_text(encoding="utf-8") + "\n" + command + "\n", encoding="utf-8")
    assert ("C6", "prohibited-token") in load_guard().check_runbook(root)


def test_release_tree_digest_and_expectation(tmp_path, capsys):
    root, ledger, planned, out = prepared(tmp_path, capsys)
    manifest = json.loads((out / "RELEASE-MANIFEST.json").read_text())
    digest = manifest["tree_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    args = ("--verify-release-dir", out, *release_args(root, ledger, planned))
    assert run(capsys, *args, "--expect-tree-sha256", digest)[0] == 0
    code, _, err = run(capsys, *args, "--expect-tree-sha256", "0" * 64)
    assert code == 2 and "V1" in rules(err)


def test_release_dir_rejects_hardlink(tmp_path, capsys):
    root, ledger, planned, out = prepared(tmp_path, capsys)
    target = next((out / "supabase" / "migrations").iterdir())
    copy = tmp_path / "copy.sql"
    os.link(target, copy)
    code, _, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger, planned))
    assert code == 2 and "V1" in rules(err)


def test_prepare_rejects_hardlinked_source(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    source = next((root / "supabase" / "migrations").glob(f"{PROD_LEDGER[0]}_*.sql"))
    copy = tmp_path / "source-link.sql"
    os.link(source, copy)
    code, _, err = run(capsys, "--prepare-release", "--out", tmp_path / "out", *release_args(root, ledger, planned))
    assert code == 2 and "P2" in rules(err)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction only")
def test_release_dir_rejects_junction(tmp_path, capsys):
    import _winapi

    root, ledger, planned, out = prepared(tmp_path, capsys)
    migrations = out / "supabase" / "migrations"
    replacement = tmp_path / "actual-migrations"
    migrations.rename(replacement)
    _winapi.CreateJunction(str(replacement), str(migrations))
    code, _, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger, planned))
    assert code == 2 and "V1" in rules(err)


def test_prepare_self_verifies(tmp_path, capsys, monkeypatch):
    guard = load_guard()
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    monkeypatch.setattr(guard, "_walk_release_dir", lambda _base: None)
    assert ("V1", "inventory") in guard.run_prepare(root, str(ledger), str(planned), str(tmp_path / "out"))


def test_reconciliation_test_preserves_only_original_cr_byte(tmp_path):
    data = (REPO_ROOT / "backend" / "tests" / "test_migration_ledger_reconciliation.py").read_bytes()
    original = b"        assert all(version not in sql for version in protected_versions)\r\n"

    def scratch_bytes(name, raw):
        path = tmp_path / name
        path.write_bytes(raw)
        return path.read_bytes()

    def valid_checkout(raw):
        lines = raw.splitlines(keepends=True)
        cr_lines = [line for line in lines if b"\r" in line]
        if cr_lines == [original]:
            return True
        return all(line.endswith(b"\r\n") and line.count(b"\r") == 1 for line in lines)

    data = scratch_bytes("as-is.py", data)
    assert data.count(b"\r") == 1
    assert [line for line in data.splitlines(keepends=True) if b"\r" in line] == [original]
    assert valid_checkout(data)
    lf = data.replace(b"\r\n", b"\n")
    converted = scratch_bytes("autocrlf.py", lf.replace(b"\n", b"\r\n"))
    assert valid_checkout(converted)
    assert converted.count(b"\r\n") == len(converted.splitlines())
    assert not valid_checkout(scratch_bytes("extra-cr.py", converted.replace(original, original.replace(b"\r\n", b"\r\r\n"), 1)))
    assert not valid_checkout(scratch_bytes("moved-cr.py", data.replace(original, original.replace(b"\r\n", b"\n"), 1).replace(
        b"    protected_versions = (\n", b"    protected_versions = (\r\n", 1)))
    assert not valid_checkout(scratch_bytes("wrong-mixed-cr.py", data.replace(
        b"    protected_versions = (\n", b"    protected_versions = (\r\n", 1)))


def _scan_targets():
    targets = [p for p in (REPO_ROOT / "scripts").rglob("*") if p.is_file() and p.suffix in {".py", ".sh", ".ps1", ".md", ".json", ".txt", ".mjs", ".js"}]
    targets += [p for p in (REPO_ROOT / ".github" / "workflows").rglob("*") if p.is_file()]
    targets.append(REPO_ROOT / "docs" / "branch-protection.md")
    return targets


def test_tooling_workflows_and_branch_protection_never_name_prohibited_release_paths():
    legacy = (REPO_ROOT / "scripts" / "reconcile_migration_ledger.py").resolve()
    for path in _scan_targets():
        text = re.sub(r"\s+", " ", path.read_text(encoding="utf-8", errors="replace").lower())
        for token in PROHIBITED_TOKENS:
            # The latched legacy reconcile script generates ledger SQL by design; its
            # row set can no longer include a denied version (tests 16-18, 28). Every
            # other file must not name a prohibited release path.
            if token == "insert into supabase_migrations" and path.resolve() == legacy:
                continue
            assert token not in text, (path.relative_to(REPO_ROOT).as_posix(), token)


# Final test-only mutation review. Every fixture below is confined to tmp_path.
def test_denied_versions_are_pinned_independently_of_the_deny_document():
    document = json.loads((REPO_ROOT / "supabase" / "migration-deny.json").read_text(encoding="utf-8"))
    assert len(document["denied"]) == 3
    assert [row["version"] for row in document["denied"]] == [
        "20261029000001", "20261031000001", "20261031000002",
    ]


def test_source_safety_ci_runs_guard_in_the_validator_job():
    workflow = (REPO_ROOT / ".github" / "workflows" / "release-gates.yml").read_text(encoding="utf-8")
    jobs = re.split(r"(?m)^  (?=[a-z][a-z-]*:\s*$)", workflow.split("jobs:\n", 1)[1])
    source = next(job for job in jobs if job.startswith("source-safety:"))
    assert "python scripts/validate_migration_sources.py" in source
    guard_steps = re.findall(r"(?m)^      - (?:name:.*\n        )?run: (.*guard_unsafe_migrations\.py.*)$", source)
    assert guard_steps == ["python scripts/guard_unsafe_migrations.py --check-repo"]
    guard_line = source.split("      - run: python scripts/guard_unsafe_migrations.py --check-repo", 1)[1]
    assert not re.match(r"\n        (?:if|continue-on-error):", guard_line)


def test_reconcile_exclusion_missing_denied_version_is_c4(tmp_path, capsys):
    root = make_root(tmp_path)
    path = root / "scripts" / "reconcile_migration_ledger.py"
    source = path.read_text(encoding="utf-8")
    anchor = '    "20261029000001",'
    assert source.count(anchor) == 1
    path.write_text(source.replace(anchor, "", 1), encoding="utf-8")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert (code, out) == (2, "")
    assert ("C4", DENIED_V[0]) in [tuple(line.split()[1:3]) for line in err.splitlines()]


@pytest.mark.parametrize("field,value,rule", [
    ("reason", "é" * 20, "C1"),
    ("reason", "x" * 20 + "\n", "C1"),
    ("reason", "x" * 301, "C1"),
    ("version", True, "C1"),
    ("name", "Uppercase_name", "C1"),
    ("git_blob", "0" * 40, "C3"),
    ("sha256_lf", "0" * 64, "C3"),
    ("bytes", DENIED[0]["bytes"] + 1, "C3"),
])
def test_deny_field_boundaries_fail_with_exact_rule(field, value, rule, tmp_path, capsys):
    root = make_root(tmp_path)
    path = root / "supabase" / "migration-deny.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["denied"][0][field] = value
    path.write_text(json.dumps(document), encoding="utf-8")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert (code, out) == (2, "")
    assert (rule, DENIED_V[0] if rule == "C3" else "deny-file") in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_reason_at_300_characters_is_accepted(tmp_path, capsys):
    root = make_root(tmp_path)
    path = root / "supabase" / "migration-deny.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["denied"][0]["reason"] = "x" * 300
    path.write_text(json.dumps(document), encoding="utf-8")
    assert run(capsys, "--check-repo", "--root", root) == (0, "PASS check-repo\n", "")


@pytest.mark.parametrize("case", ["four_entries", "bom", "oversized"])
def test_deny_document_strict_shape_and_size(case, tmp_path, capsys):
    root = make_root(tmp_path)
    path = root / "supabase" / "migration-deny.json"
    data = path.read_bytes()
    if case == "four_entries":
        document = json.loads(data)
        version = PLANNED[0]
        name = NAMES[version]
        sql = (root / "supabase" / "migrations" / f"{version}_{name}.sql").read_bytes().replace(b"\r\n", b"\n")
        document["denied"].append({
            "version": version, "name": name, "git_blob": git_blob_id(sql),
            "sha256_lf": hashlib.sha256(sql).hexdigest(), "bytes": len(sql),
            "disposition": "UNSAFE", "reason": "Synthetic fourth denied entry for schema boundary proof.",
        })
        data = json.dumps(document).encode()
    elif case == "bom":
        data = b"\xef\xbb\xbf" + data
    else:
        data += b" " * (1_048_577 - len(data))
    path.write_bytes(data)
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert (code, out) == (2, "")
    assert ("C1", "deny-file") in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_lone_cr_in_denied_source_is_not_lf_normalized(tmp_path, capsys):
    root = make_root(tmp_path)
    path = root / "supabase" / "migrations" / f"{DENIED_V[0]}_{DENIED[0]['name']}.sql"
    path.write_bytes(path.read_bytes() + b"\r")
    code, out, err = run(capsys, "--check-repo", "--root", root)
    assert (code, out) == (2, "")
    assert ("C3", DENIED_V[0]) in [tuple(line.split()[1:3]) for line in err.splitlines()]


@pytest.mark.parametrize("which,length", [("ledger", 13), ("ledger", 15), ("planned", 13), ("planned", 15)])
def test_version_length_is_exactly_fourteen(which, length, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    (ledger if which == "ledger" else planned).write_text("1" * length + "\n", encoding="ascii", newline="")
    code, out, err = run(capsys, *release_args(root, ledger, planned))
    assert (code, out) == (2, "")
    assert ("L0", which) in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_oversized_ledger_rejected_at_one_mib_plus_one(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    ledger.write_bytes(b"1" * 1_048_577)
    with pytest.raises(OSError, match="too large"):
        load_guard()._read_limited(ledger)
    code, out, err = run(capsys, *release_args(root, ledger, planned))
    assert (code, out) == (2, "")
    assert ("L0", "ledger") in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_one_mib_input_reaches_format_validation(tmp_path):
    path = tmp_path / "exactly-one-mib.txt"
    path.write_bytes(b"1" * 1_048_576)
    guard = load_guard()
    assert len(guard._read_limited(path)) == 1_048_576
    with pytest.raises(ValueError, match="format"):
        guard.read_versions(str(path))


@pytest.mark.parametrize("which,version,rule", [
    ("denied", DENIED_V[0], "L1"),
    ("unknown", "20269999000001", "L5"),
])
def test_print_plan_rejects_denied_or_unknown_ledger(which, version, rule, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger = write_versions(tmp_path / "ledger.txt", sorted(PROD_LEDGER + [version]))
    code, out, err = run(capsys, "--print-allowed-plan", "--root", root, "--ledger-versions", ledger)
    assert (code, out) == (2, "")
    assert (rule, version) in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_post_release_reports_both_denied_and_overlap_rules(tmp_path, capsys):
    root = make_root(tmp_path)
    before = write_versions(tmp_path / "before.txt", sorted(PROD_LEDGER + [DENIED_V[0]]))
    after = write_versions(tmp_path / "after.txt", sorted(PROD_LEDGER + PLANNED + [DENIED_V[0]]))
    planned = write_versions(tmp_path / "planned.txt", PLANNED + [DENIED_V[0]])
    code, out, err = run(capsys, "--verify-post-release", "--root", root, "--ledger-before", before,
                         "--ledger-after", after, "--planned-versions", planned)
    assert (code, out) == (2, "")
    assert ("R1", f"overlap-{DENIED_V[0]}") in [tuple(line.split()[1:3]) for line in err.splitlines()]
    assert ("L1", DENIED_V[0]) in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_post_release_rejects_planned_version_already_in_before(tmp_path, capsys):
    root = make_root(tmp_path)
    before = write_versions(tmp_path / "before.txt", PROD_LEDGER)
    after = write_versions(tmp_path / "after.txt", sorted(PROD_LEDGER + PLANNED))
    planned = write_versions(tmp_path / "planned.txt", PLANNED + [PROD_LEDGER[0]])
    code, out, err = run(capsys, "--verify-post-release", "--root", root, "--ledger-before", before,
                         "--ledger-after", after, "--planned-versions", planned)
    assert (code, out) == (2, "")
    assert ("R1", f"overlap-{PROD_LEDGER[0]}") in [tuple(line.split()[1:3]) for line in err.splitlines()]


def test_equal_ledger_max_emits_l2_and_l3(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path, planned=[LEDGER_MAX])
    code, out, err = run(capsys, *release_args(root, ledger, planned))
    assert (code, out, err.splitlines()) == (2, "", [f"FAIL L2 {LEDGER_MAX}", f"FAIL L3 {LEDGER_MAX}"])


def test_embedded_dry_run_version_is_ignored(tmp_path, capsys):
    root, ledger, planned, out = prepared(tmp_path, capsys)
    path = tmp_path / "dry.txt"
    path.write_text(dry_run_text(PLANNED) + f"Would push: 9{DENIED_V[0]}_x.sql\n", encoding="ascii")
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger, planned),
                            "--dry-run-output", path)
    assert code == 0 and re.fullmatch(r"PASS verify-release-dir [0-9a-f]{64}\n", stdout) and err == ""


@pytest.mark.parametrize("option", ["--out", "--dry-run-output"])
def test_rejects_option_from_another_mode(option, tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    argv = (["--check-repo", "--root", root] if option == "--dry-run-output" else release_args(root, ledger, planned))
    code, out, err = run(capsys, *argv, option, tmp_path / "unused")
    assert (code, out, err.splitlines()) == (2, "", ["FAIL A0 options"])


@pytest.mark.parametrize("case,detail", [
    ("steps_order", "steps-order"),
    ("semicolon", "shell-chain"),
    ("or_chain", "shell-chain"),
    ("third_push", "db-push"),
    ("no_workdir", "db-push"),
    ("no_dry_run", "db-push"),
    ("step_token", "step-3"),
])
def test_runbook_failures_emit_specific_c6_detail(case, detail, tmp_path):
    root = make_root(tmp_path)
    path = root / RUNBOOK_REL
    source = path.read_text(encoding="utf-8")
    if case == "steps_order":
        changed = source.replace("### STEP 1 -", "### STEP X -", 1).replace("### STEP 2 -", "### STEP 1 -", 1).replace("### STEP X -", "### STEP 2 -", 1)
    elif case in {"semicolon", "or_chain"}:
        changed = source.replace("python scripts/guard_unsafe_migrations.py --ledger-versions ledger-before.txt --planned-versions planned.txt",
                                 "python scripts/guard_unsafe_migrations.py --ledger-versions ledger-before.txt --planned-versions planned.txt " + ("; " if case == "semicolon" else "|| ") + "true", 1)
    elif case == "third_push":
        changed = source.replace("## PROHIBITED", "supabase db push --workdir ../release-dir\n\n## PROHIBITED", 1)
    elif case == "no_workdir":
        changed = source.replace("supabase db push --workdir ../release-dir", "supabase db push", 1)
    elif case == "no_dry_run":
        changed = source.replace(" --dry-run > dryrun.txt", " > dryrun.txt", 1)
    else:
        changed = source.replace("Continue only on exit 0 (output `PASS release`).", "Continue only (output `PASS release`).", 1)
    assert changed != source
    path.write_text(changed, encoding="utf-8")
    assert ("C6", detail) in load_guard().check_runbook(root)


def test_unexpected_error_has_e0_and_exit_two(capsys, monkeypatch):
    guard = load_guard()

    def broken_dispatch(_mode, _args):
        raise KeyError("synthetic")

    monkeypatch.setattr(guard, "_dispatch", broken_dispatch)
    capsys.readouterr()
    code = guard.main(["--check-repo"])
    captured = capsys.readouterr()
    assert (code, captured.out, captured.err) == (2, "", "FAIL E0 unexpected-input\n")


def test_verify_rejects_directory_inside_scratch_repository(tmp_path, capsys):
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    inside = root / "release"
    inside.mkdir()
    code, out, err = run(capsys, "--verify-release-dir", inside, *release_args(root, ledger, planned))
    assert (code, out, err.splitlines()) == (2, "", ["FAIL V1 inside-repository"])


@pytest.mark.parametrize("place", ["release_entry", "release_base", "inventory"])
def test_symlink_is_rejected_with_real_link_when_permitted(place, tmp_path, capsys):
    if place == "inventory":
        root = make_root(tmp_path)
        target = root / "supabase" / "migrations" / f"{PROD_LEDGER[0]}_{NAMES[PROD_LEDGER[0]]}.sql"
        target.unlink()
        other = tmp_path / "target.sql"
        other.write_text("select 1;\n", encoding="ascii")
        try:
            os.symlink(other, target)
        except OSError as exc:
            pytest.skip(f"symlink not permitted: {exc}")
        code, out, err = run(capsys, "--check-repo", "--root", root)
        assert (code, out) == (2, "") and ("C5", "inventory") in [tuple(x.split()[1:3]) for x in err.splitlines()]
        return
    root, ledger, planned, out = prepared(tmp_path, capsys)
    if place == "release_entry":
        target = next((out / "supabase" / "migrations").iterdir())
        link = out / "supabase" / "migrations" / "extra.sql"
        try:
            os.symlink(target, link)
        except OSError as exc:
            pytest.skip(f"symlink not permitted: {exc}")
    else:
        link = tmp_path / "release-link"
        try:
            os.symlink(out, link, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlink not permitted: {exc}")
        out = link
    code, stdout, err = run(capsys, "--verify-release-dir", out, *release_args(root, ledger, planned))
    assert (code, stdout) == (2, "") and "V1" in rules(err)


class _SymlinkLookingEntry:
    def __init__(self, entry):
        self._entry = entry
        self.name = entry.name
        self.path = entry.path

    def is_symlink(self):
        return True

    def is_file(self, **kwargs):
        return self._entry.is_file(**kwargs)

    def is_dir(self, **kwargs):
        return self._entry.is_dir(**kwargs)

    def stat(self, **kwargs):
        return self._entry.stat(**kwargs)


@pytest.mark.parametrize("place", ["release_entry", "release_base", "inventory"])
def test_symlink_detection_without_windows_link_privilege(place, tmp_path, capsys, monkeypatch):
    guard = load_guard()
    root = make_root(tmp_path)
    ledger, planned = inputs(tmp_path)
    if place == "release_base":
        out = tmp_path / "release"
        assert guard.main(["--prepare-release", "--out", str(out), *map(str, release_args(root, ledger, planned))]) == 0
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda self: self == out or original(self))
        found = guard.run_verify_release_dir(root, str(ledger), str(planned), str(out), None)
        assert found == [("V1", "directory")]
        return
    if place == "release_entry":
        out = tmp_path / "release"
        assert guard.main(["--prepare-release", "--out", str(out), *map(str, release_args(root, ledger, planned))]) == 0
        directory = out / "supabase" / "migrations"
    else:
        directory = root / "supabase" / "migrations"
    original = os.scandir

    def fake_scandir(path):
        entries = list(original(path))
        if Path(path) == directory:
            entries[0] = _SymlinkLookingEntry(entries[0])
        return entries

    monkeypatch.setattr(guard.os, "scandir", fake_scandir)
    if place == "inventory":
        assert ("C5", "inventory") in guard._inventory_violations(root, CANONICAL_MIGRATIONS)
    else:
        assert guard._walk_release_dir(out) is None
