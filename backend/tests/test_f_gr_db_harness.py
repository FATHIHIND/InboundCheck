"""F-GR disposable Postgres and PostgREST regression harness.

Historical inputs are pinned in baselines.json. With F_GR_SKIP_APPLY=1 the
post-migration identity test must fail, proving the suite can see the old grants.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "supabase" / "tests" / "f_gr"
MIGRATION = ROOT / "supabase" / "migrations" / "20261212000001_f_gr_revoke_client_privileges_outbox_and_events.sql"
REQUIRE = os.environ.get("F_GR_REQUIRE_HARNESS") == "1"
SKIP_APPLY = os.environ.get("F_GR_SKIP_APPLY") == "1"  # RED proof only
LABEL = "inboundcheck.f-gr=harness"
SYNTHETIC_AUTH_PASSWORD = "synthetic_auth_pw"
SYNTHETIC_JWT_SECRET = "synthetic-jwt-secret-for-local-test-only-0123456789"


def command(*args: str, input_text: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, input=input_text, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=300, check=False, cwd=ROOT, env={**os.environ, **(env or {})},
    )


def checked(*args: str, input_text: str | None = None, env: dict[str, str] | None = None) -> str:
    result = command(*args, input_text=input_text, env=env)
    assert result.returncode == 0, f"{args[0]} {args[1] if len(args)>1 else ''} failed: {result.stderr[-350:]}"
    return result.stdout.strip()


def expected(name: str) -> dict[str, str]:
    rows = (HERE / "expected" / name).read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in rows if line and not line.startswith("#"))


def assert_identity_result(key: str, actual: str, contract: str) -> None:
    actual = actual.strip()
    if key == "F4":
        assert actual == f"F4 second worker re-claims A1 (duplicate send) {contract}", f"{key}: {actual!r} != {contract!r}"
    elif key == "F3":
        assert actual == f"F3 tenant clear fence {contract}", f"{key}: {actual!r} != {contract!r}"
    elif contract == "ALLOWED":
        assert re.fullmatch(r"ALLOWED rows=[0-9]+(?: after=[0-9]+)?", actual), f"{key}: malformed allowed result {actual!r}"
    else:
        assert actual == contract, f"{key}: {actual!r} != {contract!r}"


def assert_rest_result(actual: str, contract: str) -> None:
    expected_result = contract if ":" in contract else f"{contract}:"
    assert actual == expected_result, f"{actual!r} != {expected_result!r}"


def jwt(role: str, subject: str | None = None) -> str:
    encode = lambda value: base64.urlsafe_b64encode(value).rstrip(b"=").decode()
    header = encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims: dict[str, object] = {"role": role, "exp": int(time.time()) + 3600}
    if subject:
        claims["sub"] = subject
    payload = encode(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}"
    signature = encode(hmac.new(SYNTHETIC_JWT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest())
    return f"{signing_input}.{signature}"


class Harness:
    def __init__(self, major: int):
        self.major = major
        self.run_id = secrets.token_hex(5)
        self.name = f"ic-fgr-{self.run_id}-pg{major}"
        self.rest_name = f"ic-fgr-{self.run_id}-rest"
        self.network = f"ic-fgr-{self.run_id}-net" if major == 17 else None
        self.password = secrets.token_hex(24)
        self.container_attempted = False
        self.network_created = False
        self.rest_attempted = False
        self.results: dict[str, str] = {}
        self.images = json.loads((HERE / "images.json").read_text(encoding="utf-8"))

    def start(self) -> None:
        assert not os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT"), "local Docker engine only"
        for key in ("pg15", "pg17", "postgrest"):
            ref = self.images[key]["ref"]
            digests = checked("docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref)
            assert ref.split("@", 1)[1] in digests, f"pinned {key} image is unavailable"
        if self.network:
            checked("docker", "network", "create", "--internal", "--label", LABEL, self.network)
            self.network_created = True
        self.container_attempted = True
        checked(
            "docker", "run", "-d", "--rm", "--pull=never", "--name", self.name,
            "--network", self.network or "none", "--security-opt", "no-new-privileges",
            "--label", LABEL, "--tmpfs", "/var/lib/postgresql/data:rw",
            "-e", "POSTGRES_PASSWORD", self.images[f"pg{self.major}"]["ref"],
            env={"POSTGRES_PASSWORD": self.password},
        )
        for _ in range(60):
            probe = self.psql("SELECT count(*) FROM pg_roles WHERE rolname IN ('anon','authenticated','service_role');")
            if probe.returncode == 0 and probe.stdout.strip() == "3":
                break
            time.sleep(2)
        else:
            raise AssertionError("Postgres roles were not ready in 120 seconds")
        assert int(self.sql("SHOW server_version_num;")) // 10000 == self.major

    def psql(self, sql: str, *, db: str = "postgres", user: str = "postgres") -> subprocess.CompletedProcess[str]:
        connection = ["-h", "localhost"] if user == "postgres" else []
        return command(
            "docker", "exec", "-i", "-e", "PGPASSWORD", self.name,
            "psql", *connection, "-U", user, "-d", db,
            "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-f", "-",
            input_text=sql, env={"PGPASSWORD": self.password},
        )

    def sql(self, sql: str, *, db: str = "postgres", user: str = "postgres") -> str:
        result = self.psql(sql, db=db, user=user)
        assert result.returncode == 0, f"psql failed: {result.stderr[-350:]}"
        return result.stdout.strip()

    def clone(self, source: str, target: str) -> None:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", source) and re.fullmatch(r"[a-z][a-z0-9_]*", target)
        self.sql(f"CREATE DATABASE {target} TEMPLATE {source};")

    def snapshot(self, db: str) -> dict:
        sql = (HERE / "effective_privileges.sql").read_text(encoding="utf-8")
        return json.loads(self.sql("BEGIN READ ONLY;\n" + sql + "\nCOMMIT;", db=db))

    def prepare(self) -> None:
        manifest = json.loads((HERE / "baselines.json").read_text(encoding="utf-8"))
        rows = manifest["migrations"]
        assert manifest["count"] == len(rows) == 35
        checked("docker", "exec", self.name, "mkdir", "-p", "/tmp/mig")
        for row in rows:
            assert re.fullmatch(r"[0-9]{14}_[a-z0-9_]+\.sql", row["path"])
            path = ROOT / "supabase" / "migrations" / row["path"]
            assert path.is_file() and checked("git", "hash-object", str(path)) == row["blob"]
            checked("docker", "cp", str(path), f"{self.name}:/tmp/mig/{row['path']}")
        copies = {
            "canon.sh": "canon.sh", "prodlike.sql": "prodlike.sql",
            "identity.sql": "identity.sql", "fence.sql": "fence.sql",
            "negative_postconditions.sh": "negative_postconditions.sh",
            "negative_cases.sql": "negative_cases.sql",
            "pgrst_run.sh": "pgrst_run.sh", "pgrst_tests.sh": "pgrst_tests.sh",
        }
        for source, destination in copies.items():
            checked("docker", "cp", str(HERE / source), f"{self.name}:/tmp/{destination}")
        checked("docker", "cp", str(MIGRATION), f"{self.name}:/tmp/fgr_migration.sql")
        result = command(
            "docker", "exec", "-e", f"F_GR_SKIP_APPLY={int(SKIP_APPLY)}", self.name,
            "sh", "/tmp/negative_postconditions.sh",
        )
        assert result.returncode == 0, f"fixture replay failed: {(result.stdout + result.stderr)[-700:]}"
        self.results = dict(line.split("|", 2)[1:] for line in result.stdout.splitlines() if line.startswith("RES|"))
        assert self.results.get("canon") == "ALL_OK 35 files", self.results.get("canon")
        assert self.results.get("prodlike_fixture_rc") == "0", self.results.get("prodlike_fixture_rc")

    def rest_results(self, db: str) -> dict[str, str]:
        assert self.network and self.major == 17
        assert db in {"rest_pre", "rest_post"}
        # The verified source had a password-bearing URL. libpq keyword/value
        # conninfo is the actual PostgREST connection configuration here.
        conninfo = f"host={self.name} port=5432 user=authenticator password={SYNTHETIC_AUTH_PASSWORD} dbname={db}"
        self.rest_attempted = True
        checked(
            "docker", "run", "-d", "--rm", "--pull=never", "--name", self.rest_name,
            "--network", self.network, "--security-opt", "no-new-privileges", "--label", LABEL,
            "-e", "PGRST_DB_URI", "-e", "PGRST_DB_SCHEMAS=public", "-e", "PGRST_DB_ANON_ROLE=anon",
            "-e", "PGRST_JWT_SECRET", "-e", "PGRST_SERVER_HOST=0.0.0.0",
            self.images["postgrest"]["ref"],
            env={"PGRST_DB_URI": conninfo, "PGRST_JWT_SECRET": SYNTHETIC_JWT_SECRET},
        )
        env = {
            "BASE": f"http://{self.rest_name}:3000",
            "TA": jwt("authenticated", "aaaaaaaa-0000-0000-0000-00000000000a"),
            "TANON": jwt("anon"), "TSVC": jwt("service_role"),
        }
        try:
            for _ in range(30):
                probe = command("docker", "exec", self.name, "curl", "-s", "-m", "2", "-o", "/dev/null", "-w", "%{http_code}", env["BASE"] + "/")
                if probe.returncode == 0 and probe.stdout.strip() not in {"000", ""}:
                    break
                time.sleep(1)
            else:
                raise AssertionError("PostgREST did not become reachable with libpq conninfo")
            args = ["docker", "exec"]
            for key, value in env.items():
                args.extend(["-e", key])
            args.extend([self.name, "sh", "/tmp/pgrst_run.sh"])
            output = checked(*args, env=env)
            results = {}
            for line in output.splitlines():
                if not line.startswith("R|"):
                    continue
                _, name, status, body, auth_header = line.split("|", 4)
                status_match = re.fullmatch(r"HTTP ([0-9]{3})", status)
                assert status_match, f"invalid PostgREST status: {line}"
                code_match = re.search(r'"code"\s*:\s*"([^"]+)"', body)
                code = code_match.group(1) if code_match else ""
                # PGRST codes describe API errors; the contract's second field is SQLSTATE.
                sqlstate = code if re.fullmatch(r"[0-9A-Z]{5}", code) else ""
                key = name.split()[0]
                results[key] = f"{status_match.group(1)}:{sqlstate}"
                if key in {"P05", "P06"} and db == "rest_post":
                    assert auth_header == "Bearer", f"{key}: WWW-Authenticate={auth_header!r}"
            return results
        finally:
            self.stop_rest()

    def stop_rest(self) -> None:
        if self.rest_attempted:
            errors: list[str] = []
            if self._remove("PostgREST", ("docker", "rm", "-f", "-v", self.rest_name), errors):
                self.rest_attempted = False
            assert not errors, "Docker cleanup failed: " + "; ".join(errors)

    @staticmethod
    def _remove(label: str, args: tuple[str, ...], errors: list[str]) -> bool:
        try:
            result = command(*args)
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            return False
        absent = "No such container" if args[1] == "rm" else "No such network"
        if result.returncode != 0 and absent not in result.stderr:
            errors.append(f"{label}: {result.stderr[-350:] or f'exit {result.returncode}'}")
            return False
        return True

    def stop(self) -> None:
        errors: list[str] = []
        if self.rest_attempted:
            if self._remove("PostgREST", ("docker", "rm", "-f", "-v", self.rest_name), errors):
                self.rest_attempted = False
        if self.container_attempted:
            if self._remove("Postgres", ("docker", "rm", "-f", "-v", self.name), errors):
                self.container_attempted = False
        if self.network_created:
            if self._remove("network", ("docker", "network", "rm", self.network), errors):
                self.network_created = False
        assert not errors, "Docker cleanup failed: " + "; ".join(errors)


@pytest.fixture(scope="module", params=[15, 17], ids=["pg15", "pg17"])
def harness(request):
    if not REQUIRE:
        pytest.skip("set F_GR_REQUIRE_HARNESS=1 for disposable Docker checks")
    db = Harness(request.param)
    try:
        db.start()
        db.prepare()
        yield db
    finally:
        db.stop()


def test_images_pinned_by_digest_present_and_never_pulled(harness: Harness):
    assert harness.images[f"pg{harness.major}"]["ref"].startswith("supabase/postgres@sha256:")
    assert harness.images["postgrest"]["ref"].startswith("postgrest/postgrest@sha256:")


def test_red_exploit_cells_allowed_before_migration(harness: Harness):
    for key, value in expected("identity_pre.txt").items():
        assert_identity_result(key, harness.results[f"pre_identity_{key}"], value)
    assert harness.results["before_client_privileges"] == ("28" if harness.major == 15 else "32")


def test_identity_matrix_green_after_migration(harness: Harness):
    for key, value in expected("identity_post.txt").items():
        assert_identity_result(key, harness.results[f"identity_{key}"], value)


def test_effective_privileges_zero_for_client_roles(harness: Harness):
    post = harness.snapshot("s_pos")
    assert set(post) == {"notification_outbox", "delivery_failure_events"}
    for table in post.values():
        assert table["direct_client_acl_count"] == table["direct_client_column_acl_count"] == 0
        assert table["anon"] == table["authenticated"] == []
        assert table["anon_column"] is False and table["authenticated_column"] is False
    assert harness.results["after_client_privileges"] == "0"


def test_service_role_privileges_unchanged_and_sufficient(harness: Harness):
    before, after = harness.snapshot("prodlike"), harness.snapshot("s_pos")
    for table in before:
        assert after[table]["service_role"] == before[table]["service_role"]
        assert {"SELECT", "INSERT", "UPDATE"} <= set(after[table]["service_role"])
    assert harness.results["after_service_role_required_privileges"] == "6"
    assert_identity_result("G17", harness.results["identity_G17"], "ALLOWED")


def test_rls_enabled_and_policies_unchanged(harness: Harness):
    before, after = harness.snapshot("prodlike"), harness.snapshot("s_pos")
    for table in before:
        assert before[table]["rls"] is True
        assert after[table]["rls"] is True
        assert after[table]["policies"] == before[table]["policies"]


def test_reapply_is_idempotent_acl_text_identical(harness: Harness):
    assert harness.results["reapply_rc"] == "0"
    assert harness.results["after_reapply_client_privileges"] == "0"
    harness.clone("s_pos", "s_idempotent")
    before = harness.snapshot("s_idempotent")
    expected_acl = (
        "{postgres=arwdDxt/postgres,service_role=arwdDxt/postgres}"
        if harness.major == 15 else
        "{postgres=arwdDxtm/postgres,service_role=arwdDxtm/postgres}"
    )
    for table in before.values():
        assert table["relacl_text"] == expected_acl
        assert table["attacl_text"] == []
    result = harness.psql(MIGRATION.read_text(encoding="utf-8"), db="s_idempotent")
    assert result.returncode == 0
    assert harness.snapshot("s_idempotent") == before


def test_column_level_acl_is_cleared(harness: Harness):
    assert harness.results["col_before_anon_any_column_select"] == "t"
    assert harness.results["col_apply_rc"] == "0"
    assert harness.results["col_after_anon_any_column_select"] == "f"


def test_failed_postcondition_rolls_back_entirely(harness: Harness):
    for privilege in ("ins", "upd", "sel"):
        assert harness.results[f"neg_{privilege}_apply_rc"] == "nonzero"
        assert harness.results[f"neg_{privilege}_rolled_back_anon_select"] == "t"
    if harness.major == 17:
        assert harness.results["maintain_before"] == "t"
        assert harness.results["maintain_after"] == "f"
        assert harness.results["postcondition_detects_maintain"] == "1"


@pytest.mark.parametrize("harness", [17], indirect=True, ids=["pg17"])
def test_postgrest_regression(harness: Harness):
    harness.sql(f"ALTER ROLE authenticator WITH LOGIN PASSWORD '{SYNTHETIC_AUTH_PASSWORD}';", user="supabase_admin")
    for source, target in (("prodlike", "rest_pre"), ("s_pos", "rest_post")):
        harness.clone(source, target)
        harness.sql(
            "CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$ "
            "SELECT coalesce(nullif(current_setting('request.jwt.claim.sub', true), ''), "
            "(nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub'))::uuid $$;",
            db=target, user="supabase_admin",
        )
        setup = (HERE / "identity.sql").read_text(encoding="utf-8").split("-- F-GR identity probes follow setup.", 1)[0]
        harness.sql(setup, db=target)
    for db, filename in (("rest_pre", "pgrst_pre.txt"), ("rest_post", "pgrst_post.txt")):
        actual = harness.rest_results(db)
        mismatches = []
        for key, contract in expected(filename).items():
            try:
                assert_rest_result(actual.get(key, ""), contract)
            except AssertionError:
                mismatches.append(f"{key}: expected {contract}, got {actual.get(key, 'missing')}")
        assert not mismatches, f"{db}: " + "; ".join(mismatches)


@pytest.mark.parametrize("key, raw, contract", [
    ("G01", "DENIED 42501", "DENIED 42501"),
    ("G17", "ALLOWED rows=1 ", "ALLOWED"),
    ("G11", "ALLOWED rows=0 after=0", "ALLOWED"),
    ("F3", "F3 tenant clear fence DENIED 42501", "DENIED 42501"),
    ("F4", "F4 second worker re-claims A1 (duplicate send) = false", "= false"),
])
def test_identity_result_accepts_exact_contract(key, raw, contract):
    assert_identity_result(key, raw, contract)


@pytest.mark.parametrize("key, raw, contract", [
    ("G01", "NOT DENIED 42501", "DENIED 42501"),
    ("G01", "DENIED 42501 extra", "DENIED 42501"),
    ("G17", "ALLOWED rows=1 DENIED 42501", "ALLOWED"),
    ("G17", "ALLOWED rows=x", "ALLOWED"),
    ("F3", "F3 tenant clear fence DENIED 42501 extra", "DENIED 42501"),
    ("F4", "F4 second worker re-claims A1 (duplicate send) = true false", "= false"),
])
def test_identity_result_rejects_mutation(key, raw, contract):
    with pytest.raises(AssertionError):
        assert_identity_result(key, raw, contract)


@pytest.mark.parametrize("actual, contract", [
    ("401:PGRST301", "401:42501"),
    ("403:42501 extra", "403:42501"),
    ("200:42501", "200:"),
    ("201:42501", "201"),
])
def test_postgrest_result_rejects_mutation(actual, contract):
    with pytest.raises(AssertionError):
        assert_rest_result(actual, contract)


@pytest.mark.parametrize("failure", ["exit", "raise"])
def test_cleanup_attempts_all_resources_and_aggregates_errors(monkeypatch, failure):
    db = Harness(17)
    db.rest_attempted = db.container_attempted = db.network_created = True
    calls = []

    def failing_command(*args):
        calls.append(args)
        if failure == "raise":
            raise OSError("synthetic Docker failure")
        return subprocess.CompletedProcess(args, 1, "", "synthetic Docker failure")

    monkeypatch.setattr(__import__(__name__), "command", failing_command)
    with pytest.raises(AssertionError, match="PostgREST.*Postgres.*network"):
        db.stop()
    assert calls == [
        ("docker", "rm", "-f", "-v", db.rest_name),
        ("docker", "rm", "-f", "-v", db.name),
        ("docker", "network", "rm", db.network),
    ]
