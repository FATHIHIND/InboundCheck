"""Fail-closed guard for the three unsafe October migrations (CS-OCT-GUARD).

SOURCE and TEXT checks only. This script never contacts a database, never uses
the network, never runs another program, never reads environment settings and
never writes a ledger. Output names versions and rule ids only, never file content.

Modes (exit 0 = pass, exit 2 = any violation or invalid input):
  --check-repo [--root P]
  --ledger-versions F --planned-versions F [--root P]                      (release)
  --print-allowed-plan --ledger-versions F [--root P]
  --prepare-release --ledger-versions F --planned-versions F --out DIR [--root P]
  --verify-release-dir DIR --ledger-versions F --planned-versions F
        [--dry-run-output F] [--root P]
  --verify-post-release --ledger-before F --ledger-after F --planned-versions F [--root P]

Rules: C1 deny file, C2 manifest membership, C3 pinned bytes, C4 reconcile exclusion,
C5 inventory, C6 runbook; L0 input files, L1 ledger holds a denied version, L2 planned
version invalid, L3 planned not above ledger maximum, L4 unexplained below-maximum
pending file, L5 ledger version unknown to the manifest; P1 output directory, P2 source
bytes; V1 release directory mismatch, V2 dry-run text mismatch; R1 post-release ledger
mismatch; A0 invalid arguments.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
MAX_INPUT_BYTES = 1_048_576
VERSION_RE = re.compile(r"[0-9]{14}")
NAME_RE = re.compile(r"([0-9]{14})_([a-z0-9_]+)\.sql")
HEX40_RE = re.compile(r"[0-9a-f]{40}")
HEX64_RE = re.compile(r"[0-9a-f]{64}")
DRY_RUN_TOKEN_RE = re.compile(r"(?<![0-9])([0-9]{14})_")
DISPOSITIONS = frozenset({"OBSOLETE", "PARTIALLY_SUPERSEDED", "UNSAFE"})
DENY_ENTRY_KEYS = frozenset({"version", "name", "git_blob", "sha256_lf", "bytes", "disposition", "reason"})
DENIED_COUNT = 3
RUNBOOK = "docs/operations/MIGRATION_RELEASE_GUARD.md"
MANIFEST_NAME = "RELEASE-MANIFEST.json"

# Split on purpose so that this file itself never names a prohibited release path.
PROHIBITED_TOKENS = ("--include" + "-all", "migration " + "repair", "insert into " + "supabase_migrations", "supabase db " + "reset")
STEP_TOKENS = {
    1: ("schema_migrations",),
    2: ("planned",),
    3: ("--ledger-versions", "--planned-versions", "exit 0"),
    4: ("--prepare-release", "--out", "exit 0"),
    5: ("--verify-release-dir", "exit 0"),
    6: ("--workdir", "--dry-run"),
    7: ("--verify-release-dir", "--dry-run-output", "exit 0"),
    8: ("--workdir", "only after step 7"),
    9: ("--verify-post-release", "--ledger-before", "--ledger-after", "exit 0"),
}

Violation = Tuple[str, str]


class GuardError(Exception):
    """Argument or usage error (reported as rule A0)."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: D401 - argparse hook
        raise GuardError("arguments")


# ------------------------------------------------------------------ low-level readers
def _read_limited(path: Path) -> bytes:
    info = os.lstat(path)
    if not _is_regular(info) or _unsafe_link(info):
        raise OSError("not a regular file")
    if info.st_size > MAX_INPUT_BYTES:
        raise OSError("too large")
    return path.read_bytes()


def _is_regular(info: os.stat_result) -> bool:
    return (info.st_mode & 0o170000) == 0o100000


def _unsafe_link(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & 0x400) or info.st_nlink > 1


def _reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # git object id, not a security use


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


# ------------------------------------------------------------------ manifest and deny list
def _assigned_literal(tree: ast.Module, name: str) -> ast.expr:
    values = []
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            values.append(node.value)
    if len(values) != 1 or values[0] is None:
        raise ValueError("single literal required")
    return values[0]


def read_manifest(root: Path) -> Tuple[Tuple[Tuple[str, str], ...], frozenset]:
    source = _read_limited_big(root / "scripts" / "reconcile_migration_ledger.py")
    tree = ast.parse(source.decode("utf-8-sig"))
    rows = ast.literal_eval(_assigned_literal(tree, "CANONICAL_MIGRATIONS"))
    if not isinstance(rows, (tuple, list)) or not rows:
        raise ValueError("manifest empty")
    parsed = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 2 or not all(isinstance(v, str) for v in row):
            raise ValueError("manifest row")
        if not NAME_RE.fullmatch(f"{row[0]}_{row[1]}.sql"):
            raise ValueError("manifest row name")
        parsed.append((row[0], row[1]))
    if len({v for v, _ in parsed}) != len(parsed) or parsed != sorted(parsed):
        raise ValueError("manifest order")
    excluded_node = _assigned_literal(tree, "NON_RECONCILIATION_VERSIONS")
    if not (isinstance(excluded_node, ast.Call) and isinstance(excluded_node.func, ast.Name)
            and excluded_node.func.id == "frozenset" and len(excluded_node.args) == 1 and not excluded_node.keywords):
        raise ValueError("exclusion literal")
    excluded = ast.literal_eval(excluded_node.args[0])
    if not all(isinstance(v, str) for v in excluded):
        raise ValueError("exclusion entries")
    return tuple(parsed), frozenset(excluded)


def _read_limited_big(path: Path) -> bytes:
    info = os.lstat(path)
    if not _is_regular(info) or _unsafe_link(info) or info.st_size > 8 * MAX_INPUT_BYTES:
        raise OSError("source file")
    return path.read_bytes()


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def load_deny(root: Path) -> List[Dict[str, object]]:
    """Return the validated deny entries or raise ValueError (reported as C1)."""
    try:
        data = _read_limited(root / "supabase" / "migration-deny.json")
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (OSError, UnicodeError, ValueError):
        raise ValueError("unreadable") from None
    if not isinstance(doc, dict) or set(doc) != {"version", "denied"}:
        raise ValueError("schema")
    if type(doc["version"]) is not int or doc["version"] != 1:
        raise ValueError("schema")
    entries = doc["denied"]
    if not isinstance(entries, list) or len(entries) != DENIED_COUNT:
        raise ValueError("schema")
    versions = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != DENY_ENTRY_KEYS:
            raise ValueError("schema")
        text_ok = all(isinstance(entry[k], str) for k in ("version", "name", "git_blob", "sha256_lf", "disposition", "reason"))
        if not text_ok or not VERSION_RE.fullmatch(entry["version"]) or not re.fullmatch(r"[a-z0-9_]+", entry["name"]):
            raise ValueError("schema")
        if not HEX40_RE.fullmatch(entry["git_blob"]) or not HEX64_RE.fullmatch(entry["sha256_lf"]):
            raise ValueError("schema")
        if type(entry["bytes"]) is not int or entry["bytes"] <= 0 or entry["disposition"] not in DISPOSITIONS:
            raise ValueError("schema")
        reason = entry["reason"]
        if not (20 <= len(reason) <= 300) or not reason.isascii() or not reason.isprintable():
            raise ValueError("schema")
        versions.append(entry["version"])
    if versions != sorted(set(versions)):
        raise ValueError("schema")
    return entries


def _migration_path(root: Path, version: str, name: str) -> Path:
    return root / "supabase" / "migrations" / f"{version}_{name}.sql"


# ------------------------------------------------------------------ C1-C6
def check_runbook(root: Path) -> List[Violation]:
    try:
        text = _read_limited(root / RUNBOOK).decode("utf-8")
    except (OSError, UnicodeError):
        return [("C6", "runbook-unreadable")]
    outside: List[str] = []
    blocks: List[List[str]] = []
    steps: Dict[int, List[str]] = {}
    order: List[int] = []
    in_block = False
    current: Optional[int] = None
    for line in text.splitlines():
        if line.strip() == "```prohibited":
            if in_block:
                return [("C6", "prohibited-block")]
            in_block = True
            blocks.append([])
            continue
        if in_block:
            if line.strip() == "```":
                in_block = False
            else:
                blocks[-1].append(line)
            continue
        outside.append(line)
        heading = re.match(r"^### STEP ([1-9]) ", line)
        if heading:
            number = int(heading.group(1))
            order.append(number)
            steps.setdefault(number, [])
            current = number
        elif re.match(r"^#{1,3} ", line):
            current = None
        elif current is not None:
            steps[current].append(line)
    found: List[Violation] = []
    if in_block or len(blocks) != 1:
        found.append(("C6", "prohibited-block"))
    if order != list(range(1, 10)):
        found.append(("C6", "steps-order"))
    for number, tokens in STEP_TOKENS.items():
        body = "\n".join(steps.get(number, []))
        if not all(token in body for token in tokens):
            found.append(("C6", f"step-{number}"))
    if re.search(r"--dry-run(?:\s|$)", "\n".join(steps.get(8, []))):
        found.append(("C6", "step-8"))
    outside_text = "\n".join(outside)
    lowered = re.sub(r"\s+", " ", outside_text.lower())
    if any(token in lowered for token in PROHIBITED_TOKENS):
        found.append(("C6", "prohibited-token"))
    if blocks:
        block_text = re.sub(r"\s+", " ", "\n".join(blocks[0]).lower())
        if not all(token in block_text for token in PROHIBITED_TOKENS):
            found.append(("C6", "prohibited-block"))
    pushes = re.findall(r"^.*db push.*$", outside_text, re.M)
    if len(pushes) != 2 or not all("--workdir" in p for p in pushes) or sum(bool(re.search(r"--dry-run(?:\s|$)", p)) for p in pushes) != 1:
        found.append(("C6", "db-push"))
    for fence in re.findall(r"```bash\n(.*?)```", outside_text + "\n", re.S):
        if ";" in fence or "||" in fence:
            found.append(("C6", "shell-chain"))
    if "\\d{14}_" not in outside_text:
        found.append(("C6", "limits"))
    return found


def check_repo(root: Path) -> List[Violation]:
    try:
        entries = load_deny(root)
    except ValueError:
        return [("C1", "deny-file")]
    try:
        rows, excluded = read_manifest(root)
    except (OSError, SyntaxError, UnicodeError, ValueError):
        return [("C2", "manifest")]
    found: List[Violation] = []
    manifest = set(rows)
    for entry in entries:
        version, name = entry["version"], entry["name"]
        if (version, name) not in manifest:
            found.append(("C2", version))
            continue
        path = _migration_path(root, version, name)
        try:
            data = _lf(_read_limited(path))
        except OSError:
            found.append(("C2", version))
            continue
        if (_blob_id(data) != entry["git_blob"] or _sha256(data) != entry["sha256_lf"]
                or len(data) != entry["bytes"]):
            found.append(("C3", version))
        if version not in excluded:
            found.append(("C4", version))
    found.extend(_inventory_violations(root, rows))
    found.extend(check_runbook(root))
    return found


def _inventory_violations(root: Path, rows) -> List[Violation]:
    directory = root / "supabase" / "migrations"
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        return [("C5", "inventory")]
    physical = []
    for entry in entries:
        match = NAME_RE.fullmatch(entry.name)
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False) or not match:
            return [("C5", "inventory")]
        physical.append(match.groups())
    if tuple(physical) != tuple(rows):
        return [("C5", "inventory")]
    return []


# ------------------------------------------------------------------ input files
def read_versions(path_text: str) -> List[str]:
    """Strict list: one 14-digit version per line, blank lines allowed, LF, ASCII, no duplicates."""
    data = _read_limited(Path(path_text))
    if b"\r" in data or b"\x00" in data or not data.isascii():
        raise ValueError("format")
    versions = []
    for line in data.decode("ascii").split("\n"):
        if line == "":
            continue
        if not VERSION_RE.fullmatch(line):
            raise ValueError("format")
        versions.append(line)
    if len(versions) != len(set(versions)):
        raise ValueError("duplicate")
    if not versions:
        raise ValueError("empty")
    return versions


def _load_inputs(**paths: str) -> Tuple[Dict[str, List[str]], List[Violation]]:
    loaded: Dict[str, List[str]] = {}
    found: List[Violation] = []
    for label, path_text in paths.items():
        try:
            loaded[label] = read_versions(path_text)
        except (OSError, UnicodeError, ValueError):
            found.append(("L0", label))
    return loaded, found


# ------------------------------------------------------------------ release rules
def _release_rules(root: Path, ledger: List[str], planned: List[str], rows, entries) -> List[Violation]:
    manifest_versions = {v for v, _ in rows}
    denied = {e["version"] for e in entries}
    ledger_set, planned_set = set(ledger), set(planned)
    found: List[Violation] = []
    found.extend(("L5", v) for v in sorted(ledger_set - manifest_versions))
    found.extend(("L1", v) for v in sorted(ledger_set & denied))
    for version in sorted(planned_set):
        if version not in manifest_versions or version in ledger_set or version in denied:
            found.append(("L2", version))
    ledger_max = max(ledger_set)
    found.extend(("L3", v) for v in sorted(planned_set) if v <= ledger_max)
    pending_below = {v for v in manifest_versions - ledger_set - planned_set if v < ledger_max}
    found.extend(("L4", v) for v in sorted(pending_below - denied))
    return found


def _context(root: Path, ledger_path: str, planned_path: Optional[str]):
    """Return (violations, ledger, planned, rows, entries); violations non-empty means stop."""
    found = check_repo(root)
    if any(rule == "C1" or (rule == "C2" and detail == "manifest") for rule, detail in found):
        return found, [], [], (), []
    paths = {"ledger": ledger_path}
    if planned_path is not None:
        paths["planned"] = planned_path
    loaded, input_errors = _load_inputs(**paths)
    found = found + input_errors
    if input_errors:
        return found, [], [], (), []
    rows, _ = read_manifest(root)
    entries = load_deny(root)
    ledger = loaded["ledger"]
    planned = loaded.get("planned", [])
    return found, ledger, planned, rows, entries


def run_release(root: Path, ledger_path: str, planned_path: str):
    found, ledger, planned, rows, entries = _context(root, ledger_path, planned_path)
    if any(rule in {"C1", "L0"} or (rule == "C2" and detail == "manifest") for rule, detail in found):
        return found, ledger, planned, rows, entries
    found = found + _release_rules(root, ledger, planned, rows, entries)
    return found, ledger, planned, rows, entries


def run_print_plan(root: Path, ledger_path: str) -> Tuple[List[Violation], List[str]]:
    found, ledger, _, rows, entries = _context(root, ledger_path, None)
    if any(rule in {"C1", "L0"} or (rule == "C2" and detail == "manifest") for rule, detail in found):
        return found, []
    denied = {e["version"] for e in entries}
    manifest_versions = {v for v, _ in rows}
    ledger_set = set(ledger)
    found = found + [("L5", v) for v in sorted(ledger_set - manifest_versions)]
    found = found + [("L1", v) for v in sorted(ledger_set & denied)]
    ledger_max = max(ledger_set)
    pending = manifest_versions - ledger_set
    found = found + [("L4", v) for v in sorted(v for v in pending - denied if v < ledger_max)]
    return found, sorted(v for v in pending - denied if v > ledger_max)


# ------------------------------------------------------------------ prepare and verify
def _expected_release(root: Path, ledger: List[str], planned: List[str], rows, entries,
                      ledger_path: str, planned_path: str):
    """Return (violations, files{relpath: bytes}, manifest_doc). Reads repo files as bytes only."""
    names = dict(rows)
    selected = sorted(set(ledger) | set(planned))
    found: List[Violation] = []
    files: Dict[str, bytes] = {}
    records = []
    for version in selected:
        path = _migration_path(root, version, names[version])
        try:
            data = _read_limited(path)
        except OSError:
            found.append(("P2", version))
            continue
        if b"\r" in data or not data:
            found.append(("P2", version))
            continue
        files[f"supabase/migrations/{version}_{names[version]}.sql"] = data
        records.append({"version": version, "name": names[version], "sha256": _sha256(data), "bytes": len(data)})
    config_hash = None
    config = root / "supabase" / "config.toml"
    if os.path.lexists(config):
        try:
            data = _read_limited(config)
        except OSError:
            found.append(("P2", "config"))
        else:
            files["supabase/config.toml"] = data
            config_hash = _sha256(data)
    try:
        input_hashes = {"ledger": _sha256(_read_limited(Path(ledger_path))),
                        "planned": _sha256(_read_limited(Path(planned_path)))}
    except OSError:
        found.append(("L0", "inputs"))
        input_hashes = {}
    document = {
        "version": 1,
        "ledger_versions": sorted(ledger),
        "planned_versions": sorted(planned),
        "ledger_max": max(ledger),
        "excluded_denied_versions": sorted(e["version"] for e in entries),
        "files": records,
        "input_sha256": input_hashes,
        "config_toml_sha256": config_hash,
        "tree_sha256": _tree_sha256(files),
    }
    return found, files, document


def _tree_sha256(files: Dict[str, bytes]) -> str:
    records = [[path, _sha256(data), len(data)] for path, data in sorted(files.items())]
    return _sha256(json.dumps(records, separators=(",", ":"), ensure_ascii=True).encode("ascii"))


def _out_violations(root: Path, out_text: str) -> List[Violation]:
    out = Path(out_text)
    if os.path.lexists(out):
        return [("P1", "output-exists")]
    if not out.parent.is_dir():
        return [("P1", "output-parent")]
    resolved = out.parent.resolve() / out.name
    root_resolved = root.resolve()
    if resolved == root_resolved or root_resolved in resolved.parents or resolved in root_resolved.parents:
        return [("P1", "output-inside-repository")]
    return []


def run_prepare(root: Path, ledger_path: str, planned_path: str, out_text: str) -> List[Violation]:
    found, ledger, planned, rows, entries = run_release(root, ledger_path, planned_path)
    found = found + _out_violations(root, out_text)
    if found:
        return found
    more, files, document = _expected_release(root, ledger, planned, rows, entries, ledger_path, planned_path)
    if more:
        return more
    out = Path(out_text)
    try:
        out.mkdir()
        (out / "supabase" / "migrations").mkdir(parents=True)
        for rel, data in sorted(files.items()):
            target = out / rel
            with open(target, "xb") as handle:
                handle.write(data)
            if target.read_bytes() != data:
                return [("P2", "copy-verify")]
        manifest_text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        with open(out / MANIFEST_NAME, "xb") as handle:
            handle.write(manifest_text.encode("ascii"))
    except OSError:
        return [("P1", "output-write")]
    return _verify_release_files(out, files, document)


def _walk_release_dir(base: Path) -> Optional[Set[str]]:
    """All file paths (posix, relative) or None if any symlink or unexpected directory is present."""
    files: Set[str] = set()
    stack = [(base, "")]
    allowed_dirs = {"", "supabase", "supabase/migrations"}
    while stack:
        directory, prefix = stack.pop()
        if prefix not in allowed_dirs or _reparse(os.lstat(directory)):
            return None
        for entry in os.scandir(directory):
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            info = entry.stat(follow_symlinks=False)
            if entry.is_symlink() or _reparse(info) or (entry.is_file(follow_symlinks=False) and info.st_nlink > 1):
                return None
            if entry.is_dir(follow_symlinks=False):
                stack.append((Path(entry.path), rel))
            elif entry.is_file(follow_symlinks=False):
                files.add(rel)
            else:
                return None
    return files


def _verify_release_files(base: Path, files: Dict[str, bytes], document: dict,
                          expected_digest: Optional[str] = None) -> List[Violation]:
    actual = _walk_release_dir(base)
    if actual is None or actual != set(files) | {MANIFEST_NAME}:
        return [("V1", "inventory")]
    problems: List[Violation] = []
    observed: Dict[str, bytes] = {}
    for rel, expected in files.items():
        try:
            data = _read_limited(base / rel)
            observed[rel] = data
            if data != expected:
                problems.append(("V1", rel.rsplit("/", 1)[-1][:14] if rel.endswith(".sql") else rel))
        except OSError:
            problems.append(("V1", "read"))
    try:
        recorded = json.loads(_read_limited(base / MANIFEST_NAME).decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        recorded = None
    if recorded != document:
        problems.append(("V1", "manifest"))
    digest = _tree_sha256(observed)
    if digest != document["tree_sha256"] or (expected_digest is not None and digest != expected_digest):
        problems.append(("V1", "tree-sha256"))
    return problems


def run_verify_release_dir(root: Path, ledger_path: str, planned_path: str, dir_text: str,
                           dry_run_path: Optional[str], expected_digest: Optional[str] = None) -> List[Violation]:
    found, ledger, planned, rows, entries = run_release(root, ledger_path, planned_path)
    if found:
        return found
    base = Path(dir_text)
    if base.is_symlink() or not base.is_dir() or _reparse(os.lstat(base)):
        return [("V1", "directory")]
    resolved, root_resolved = base.resolve(), root.resolve()
    if resolved == root_resolved or root_resolved in resolved.parents or resolved in root_resolved.parents:
        return [("V1", "inside-repository")]
    more, files, document = _expected_release(root, ledger, planned, rows, entries, ledger_path, planned_path)
    if more:
        return more
    problems = _verify_release_files(base, files, document, expected_digest)
    if dry_run_path is not None:
        problems.extend(_dry_run_violations(dry_run_path, set(planned)))
    return problems


def _dry_run_violations(path_text: str, planned: Set[str]) -> List[Violation]:
    try:
        data = _read_limited(Path(path_text))
        if b"\x00" in data:
            raise ValueError("binary")
        text = data.decode("utf-8")
    except (OSError, UnicodeError, ValueError):
        return [("V2", "unreadable")]
    seen = set(DRY_RUN_TOKEN_RE.findall(text))
    if seen == planned:
        return []
    return [("V2", f"unexpected-{v}") for v in sorted(seen - planned)] + [("V2", f"missing-{v}") for v in sorted(planned - seen)] \
        or [("V2", "empty")]


def run_verify_post_release(root: Path, before_path: str, after_path: str, planned_path: str) -> List[Violation]:
    loaded, found = _load_inputs(before=before_path, after=after_path, planned=planned_path)
    if found:
        return found
    try:
        entries = load_deny(root)
    except ValueError:
        return [("C1", "deny-file")]
    denied = {e["version"] for e in entries}
    before, after, planned = set(loaded["before"]), set(loaded["after"]), set(loaded["planned"])
    problems: List[Violation] = []
    problems.extend(("L1", v) for v in sorted((before | after) & denied))
    problems.extend(("R1", f"overlap-{v}") for v in sorted(before & planned))
    problems.extend(("R1", f"unexpected-{v}") for v in sorted(after - before - planned))
    problems.extend(("R1", f"missing-{v}") for v in sorted((before | planned) - after))
    return problems


# ------------------------------------------------------------------ CLI
MODES = {
    "check_repo": {"root"},
    "print_allowed_plan": {"root", "ledger_versions"},
    "prepare_release": {"root", "ledger_versions", "planned_versions", "out"},
    "verify_release_dir": {"root", "ledger_versions", "planned_versions", "dry_run_output", "expect_tree_sha256"},
    "verify_post_release": {"root", "ledger_before", "ledger_after", "planned_versions"},
    "release": {"root", "ledger_versions", "planned_versions"},
}
REQUIRED = {
    "check_repo": set(),
    "print_allowed_plan": {"ledger_versions"},
    "prepare_release": {"ledger_versions", "planned_versions", "out"},
    "verify_release_dir": {"ledger_versions", "planned_versions"},
    "verify_post_release": {"ledger_before", "ledger_after", "planned_versions"},
    "release": {"ledger_versions", "planned_versions"},
}


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--check-repo", action="store_true")
    parser.add_argument("--print-allowed-plan", action="store_true")
    parser.add_argument("--prepare-release", action="store_true")
    parser.add_argument("--verify-release-dir", dest="verify_release_dir")
    parser.add_argument("--verify-post-release", action="store_true")
    for option in ("root", "ledger-versions", "planned-versions", "out", "dry-run-output", "ledger-before", "ledger-after", "expect-tree-sha256"):
        parser.add_argument(f"--{option}", dest=option.replace("-", "_"))
    return parser


def _select_mode(args: argparse.Namespace) -> str:
    chosen = [name for name, on in (
        ("check_repo", args.check_repo), ("print_allowed_plan", args.print_allowed_plan),
        ("prepare_release", args.prepare_release), ("verify_release_dir", args.verify_release_dir is not None),
        ("verify_post_release", args.verify_post_release)) if on]
    if len(chosen) > 1:
        raise GuardError("mode")
    mode = chosen[0] if chosen else "release"
    supplied = {k for k in ("root", "ledger_versions", "planned_versions", "out", "dry_run_output", "ledger_before", "ledger_after", "expect_tree_sha256")
                if getattr(args, k) is not None}
    if not REQUIRED[mode] <= supplied or not supplied <= MODES[mode]:
        raise GuardError("options")
    return mode


def _dispatch(mode: str, args: argparse.Namespace) -> Tuple[List[Violation], str, str]:
    root = Path(args.root) if args.root is not None else ROOT
    if mode == "check_repo":
        return check_repo(root), "PASS check-repo\n", ""
    if mode == "release":
        return run_release(root, args.ledger_versions, args.planned_versions)[0], "PASS release\n", ""
    if mode == "print_allowed_plan":
        found, plan = run_print_plan(root, args.ledger_versions)
        return found, "".join(f"{v}\n" for v in plan), ""
    if mode == "prepare_release":
        found = run_prepare(root, args.ledger_versions, args.planned_versions, args.out)
        if found:
            return found, "", ""
        digest = json.loads(_read_limited(Path(args.out) / MANIFEST_NAME))["tree_sha256"]
        return [], f"PASS prepare-release {digest}\n", ""
    if mode == "verify_release_dir":
        if args.expect_tree_sha256 is not None and not HEX64_RE.fullmatch(args.expect_tree_sha256):
            return [("V1", "tree-sha256")], "", ""
        found = run_verify_release_dir(root, args.ledger_versions, args.planned_versions, args.verify_release_dir,
                                       args.dry_run_output, args.expect_tree_sha256)
        if found:
            return found, "", ""
        digest = json.loads(_read_limited(Path(args.verify_release_dir) / MANIFEST_NAME))["tree_sha256"]
        return [], f"PASS verify-release-dir {digest}\n", ""
    found = run_verify_post_release(root, args.ledger_before, args.ledger_after, args.planned_versions)
    return found, "PASS verify-post-release\n", ""


def main(argv: Optional[List[str]] = None) -> int:
    try:
        args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
        mode = _select_mode(args)
        violations, success_text, _ = _dispatch(mode, args)
    except GuardError as exc:
        print(f"FAIL A0 {exc}", file=sys.stderr)
        return 2
    except (OSError, SyntaxError, UnicodeError, ValueError, KeyError):
        print("FAIL E0 unexpected-input", file=sys.stderr)
        return 2
    if violations:
        for rule, detail in sorted(set(violations)):
            print(f"FAIL {rule} {detail}", file=sys.stderr)
        return 2
    sys.stdout.write(success_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
