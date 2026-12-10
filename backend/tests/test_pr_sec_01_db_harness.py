"""PR-SEC-01 database harness wrapper (T1 harness, T2 M1 and T3 M2 steps).

Runs the cells listed in supabase/tests/pr_sec_01/cells.json against disposable
Supabase Postgres containers (PostgreSQL 15 and 17). Every cell is one junit
testcase named test_cell[<cell_id>].

Step families: cal.* (image calibration), base.* and red.* (baseline replay and
the pre-M1 RED state), m1.* (T2: apply the M1 migration from the working tree
 on top of a baseline and verify the result). m1.* steps observe ACLs, run
role-impersonation probes (SET LOCAL ROLE inside rolled-back transactions),
re-apply M1 for idempotency, seed drift, seed two users for an RLS own-row
check, and run a negative control in which authenticated inherits service_role
(M1 must refuse). PR_SEC_01_M1_SKIP_APPLY=1 is a RED-proof switch: M1 is not
applied and the pre-M1 state is observed as if it were the result, so the
green expectations must fail. It can only make cells fail.

cells.json contract:
  "cells"        list of junit testcase names ("test_cell[<id>]"); read by the
                 trusted runner, which requires each to pass with no skip.
  "cell_count"   pinned number of cells; deleting a cell fails collection.
  "definitions"  one entry per cell (id, major, baseline, step, expected,
                 expect); must correspond one-to-one, in order, with "cells".

The manifest is validated at import time in EVERY mode. A malformed manifest is
a collection error, deliberately: it must never degrade into skips.

Modes (decided from environment variables only):
  off      (default) every cell skips with a reason; no subprocess, no container.
  enabled  PR_SEC_01_DB_HARNESS=1: cells run.
  require  PR_SEC_01_REQUIRE_HARNESS=1: cells run and never skip. Enabled and
           require behave identically; both fail on a missing Docker engine,
           image, wrong major or malformed manifest. The distinction exists so
           the trusted runner can force execution.

Container rules: image referenced by pinned digest (never pulled here), no
published ports, --network none, tmpfs data directory, no mounts, a per-run
name and label, --rm, removal by exact name, and a per-run label sweep. The
postgres password is random per run, passed by variable name, never printed.
Docker is refused if DOCKER_HOST or DOCKER_CONTEXT is set.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HARNESS_DIR = REPO_ROOT / "supabase" / "tests" / "pr_sec_01"
CELLS_PATH = HARNESS_DIR / "cells.json"
BASELINES_PATH = HARNESS_DIR / "baselines.json"

REQUIRE = os.environ.get("PR_SEC_01_REQUIRE_HARNESS") == "1"
ENABLED = REQUIRE or os.environ.get("PR_SEC_01_DB_HARNESS") == "1"

# Pinned by digest. Resolved from the locally present images; majors verified
# against the server at start-up.
IMAGES = {
    17: "supabase/postgres@sha256:217546a793146a0e6b518e98f034eff0d30a072fea7da6945622a3a423e59573",
    15: "supabase/postgres@sha256:49653bf383f8e932839ae2b4723c5d7b367b00b5f507a24267eee39352030e58",
}
RUN_ID = secrets.token_hex(6)
LABEL = "inboundcheck.pr-sec-01=harness"
RUN_LABEL = f"inboundcheck.pr-sec-01.run={RUN_ID}"
CELL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
BLOB_ID = re.compile(r"^[0-9a-f]{40}$")
MIGRATION_NAME = re.compile(r"^[0-9]{14}_[a-z0-9_]+\.sql$")
KNOWN_STEPS = {
    "cal.roles", "cal.auth", "cal.extensions", "cal.default_acl",
    "base.replay", "red.table_acl", "red.billing_columns",
    # T2 (M1) steps. m1.* observe the state after the M1 migration is applied
    # on top of a baseline; m1.probes_pre observes the same probes before it.
    "m1.apply", "m1.table_acl", "m1.column_acl", "m1.rls", "m1.probes_pre", "m1.probes", "m1.negative_inherit",
    "m1.idempotent", "m1.drift_column", "m1.own_row",
    "m2.apply", "m2.behavior", "m2.security", "m2.idempotent", "m2.concurrency",
    "m2.rollback", "m2.ordering_before", "m2.ordering_after",
}
EXPECT_STEPS = {
    "cal.default_acl", "red.table_acl", "red.billing_columns",
    "m1.table_acl", "m1.column_acl", "m1.probes_pre", "m1.probes", "m1.drift_column", "m1.own_row",
}
SCENARIOS = {None, "inherit", "drift"}
STEP_SCENARIO = {"m1.negative_inherit": "inherit", "m1.drift_column": "drift"}
# Two fixed users for the RLS own-row check (reserved example domain, no real data).
USER_1 = "00000000-0000-4000-8000-0000000000a1"
USER_2 = "00000000-0000-4000-8000-0000000000a2"
M2_USER = "00000000-0000-4000-8000-0000000000a3"
M2_COLLISION_OWNER = "00000000-0000-4000-8000-0000000000a4"
M2_COLLISION_NEW = "00000000-0000-4000-8000-0000000000a5"
M2_CASE_OWNER = "00000000-0000-4000-8000-0000000000a6"
M2_CASE_NEW = "00000000-0000-4000-8000-0000000000a7"
M2_TRIGGER_FAILURE = "00000000-0000-4000-8000-0000000000a8"
M2_IDEMPOTENT = "00000000-0000-4000-8000-0000000000a9"
M2_CONCURRENT = "00000000-0000-4000-8000-0000000000aa"
M2_REPAIR_EMAIL_CONFLICT = "00000000-0000-4000-8000-0000000000ab"
M2_RPC_CREATED = "00000000-0000-4000-8000-0000000000ac"
M2_RPC_COLLISION_OWNER = "00000000-0000-4000-8000-0000000000b0"
M1_PATH = REPO_ROOT / "supabase" / "migrations" / "20261124000001_pr_sec_01_harden_profile_client_privileges.sql"
M2_PATH = REPO_ROOT / "supabase" / "migrations" / "20261124000002_pr_sec_01_safe_profile_provisioning.sql"
PR1_VARIANT_BLOB = "fa2391f62c1fd3b4b9527db3efedbca2986a837d"
# RED-proof switch: with PR_SEC_01_M1_SKIP_APPLY=1 the M1 migration is NOT applied,
# so every m1.* cell that needs it must fail. It can only make cells fail more.
M1_SKIP_APPLY = os.environ.get("PR_SEC_01_M1_SKIP_APPLY") == "1"
M2_SKIP_APPLY = os.environ.get("PR_SEC_01_M2_SKIP_APPLY") == "1"
DENIED = "permission denied for table profiles"
# (label, role, statement). WHERE false keeps every probe data-free while the
# privilege check, which runs before execution, still applies.
PROBES = [
    ("select", "anon", "SELECT count(*) FROM public.profiles"),
    ("insert", "anon", "INSERT INTO public.profiles (id, email) SELECT gen_random_uuid(), 'probe@example.invalid' WHERE false"),
    ("update_tier", "anon", "UPDATE public.profiles SET tier = 'enterprise' WHERE false"),
    ("delete", "anon", "DELETE FROM public.profiles WHERE false"),
    ("select", "authenticated", "SELECT count(*) FROM public.profiles"),
    ("insert", "authenticated", "INSERT INTO public.profiles (id, email) SELECT gen_random_uuid(), 'probe@example.invalid' WHERE false"),
    ("update_tier", "authenticated", "UPDATE public.profiles SET tier = 'enterprise' WHERE false"),
    ("update_profile_name", "authenticated", "UPDATE public.profiles SET full_name = 'probe' WHERE false"),
    ("delete", "authenticated", "DELETE FROM public.profiles WHERE false"),
    ("select", "service_role", "SELECT count(*) FROM public.profiles"),
    ("insert", "service_role", "INSERT INTO public.profiles (id, email) SELECT gen_random_uuid(), 'probe@example.invalid' WHERE false"),
    ("update_tier", "service_role", "UPDATE public.profiles SET tier = 'enterprise' WHERE false"),
    ("delete", "service_role", "DELETE FROM public.profiles WHERE false"),
]
RULE_KEYS = {"exact", "includes", "excludes"}
# Pinned input counts per baseline (A = 28 common + 1 A-only, B = 28 common).
EXPECTED_INPUTS = {"A": 29, "B": 28, "C": 32}


def _check_rule(label: str, rule) -> None:
    assert isinstance(rule, dict) and rule, f"{label}: rule must be a non-empty object"
    assert set(rule) <= RULE_KEYS, f"{label}: unknown rule keys {sorted(set(rule) - RULE_KEYS)}"
    for key in ("exact", "includes", "excludes"):
        if key in rule:
            assert isinstance(rule[key], list) and all(isinstance(x, str) for x in rule[key]), f"{label}.{key}: list of strings required"
    for key in ("includes", "excludes"):
        assert rule.get(key, ["x"]), f"{label}.{key}: must not be empty"


def _check_expect(cell_id: str, spec) -> None:
    assert isinstance(spec, dict) and spec, f"{cell_id}: expect must be a non-empty object"
    for key, roles in spec.items():
        assert isinstance(roles, dict) and roles, f"{cell_id}.{key}: roles must be a non-empty object"
        for role, rule in roles.items():
            _check_rule(f"{cell_id}.{key}.{role}", rule)


def _load_manifest() -> list[dict]:
    """Fail closed on a missing or malformed manifest, in every mode."""
    data = json.loads(CELLS_PATH.read_text(encoding="utf-8"))
    names, defs, count = data["cells"], data["definitions"], data["cell_count"]
    assert isinstance(count, int) and count > 0, "cell_count must be a positive integer"
    assert isinstance(names, list) and len(names) == count, f"cells lists {len(names)} entries but cell_count is {count}"
    assert isinstance(defs, list) and len(defs) == count, f"definitions lists {len(defs)} entries but cell_count is {count}"
    seen = set()
    for name, cell in zip(names, defs):
        assert CELL_ID.match(cell["id"]), f"bad cell id {cell['id']!r}"
        assert cell["id"] not in seen, f"duplicate cell id {cell['id']}"
        seen.add(cell["id"])
        assert name == f"test_cell[{cell['id']}]", f"cells entry {name!r} does not match definition {cell['id']!r}"
        assert cell["major"] in IMAGES, f"unsupported major in {cell['id']}"
        assert cell["baseline"] in EXPECTED_INPUTS, f"unsupported baseline in {cell['id']}"
        assert cell["step"] in KNOWN_STEPS, f"unknown step in {cell['id']}"
        assert cell.get("scenario") in SCENARIOS, f"unknown scenario in {cell['id']}"
        assert cell.get("scenario") == STEP_SCENARIO.get(cell["step"]), f"{cell['id']}: scenario and step disagree"
        assert isinstance(cell.get("expected"), str) and cell["expected"], f"{cell['id']}: expected text is required"
        if cell["step"] in EXPECT_STEPS:
            _check_expect(cell["id"], cell.get("expect"))
        else:
            assert "expect" not in cell, f"{cell['id']}: expect is only valid on {sorted(EXPECT_STEPS)}"
    return defs


CELLS = _load_manifest()


class HarnessError(AssertionError):
    pass


def _run(args, *, input_text=None, extra_env=None, timeout=300):
    import subprocess  # imported lazily so off mode never touches subprocess

    env = dict(os.environ)
    env.update(extra_env or {})
    return subprocess.run(
        args, input=input_text, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env, cwd=str(REPO_ROOT), check=False,
    )


def _tail(text: str, n: int = 12) -> str:
    return "\n".join((text or "").strip().splitlines()[-n:])


def _read_only(sql: str) -> str:
    return f"START TRANSACTION READ ONLY;\n{sql}\nCOMMIT;\n"


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


class PgEnv:
    """One disposable container for a (major, baseline) pair."""

    def __init__(self, major: int, baseline: str, scenario=None):
        self.major = major
        self.baseline = baseline
        self.scenario = scenario
        suffix = f"-{scenario}" if scenario else ""
        self.name = f"ic-pr-sec-01-{RUN_ID}-{major}-{baseline.lower()}{suffix}"
        self.started = False
        self.password = secrets.token_hex(16)
        self.calibration = None
        self.red = None
        self.is_replayed = False
        self.replayed = 0
        # T2 (M1) state: observations before and after the migration.
        self.pre = None
        self.pre_probes = None
        self.green = None
        self.post_probes = None
        self.m1_applied = False
        self.m1_observed = False
        self.m2_applied = False
        self.m2_observed = None
        self.negative = None
        self.seeded = None  # drift scenario: observation taken after seeding, before M1

    # -- container lifecycle -------------------------------------------------
    def start(self):
        for var in ("DOCKER_HOST", "DOCKER_CONTEXT"):
            if os.environ.get(var):
                raise HarnessError(f"{var} is set; the harness only uses the local default Docker engine")
        image = IMAGES[self.major]
        digest = image.split("@", 1)[1]
        inspect = _run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image])
        if inspect.returncode != 0:
            raise HarnessError(f"pinned image for PG{self.major} is not present locally: {_tail(inspect.stderr, 3)}")
        if digest not in inspect.stdout:
            raise HarnessError(f"pinned digest mismatch for PG{self.major}")
        self.started = True  # the name is fixed before docker run, so cleanup can always address it
        run = _run(
            [
                "docker", "run", "-d", "--rm", "--name", self.name, "--network", "none",
                "--label", LABEL, "--label", RUN_LABEL,
                "--security-opt", "no-new-privileges",
                "--tmpfs", "/var/lib/postgresql/data:rw",
                "-e", "POSTGRES_PASSWORD", image,
            ],
            extra_env={"POSTGRES_PASSWORD": self.password},
        )
        if run.returncode != 0:
            raise HarnessError(f"docker run failed: {_tail(run.stderr, 4)}")
        self._wait_ready()
        self.calibration = json.loads(self.query(_read_only((HARNESS_DIR / "10_calibration.sql").read_text(encoding="utf-8"))))
        major = self.calibration["server_version_num"] // 10000
        if major != self.major:
            raise HarnessError(f"server major {major} differs from requested {self.major}")
        # Applies to every container, including the baseline B one.
        if self.calibration["postgres_superuser"] is not False:
            raise HarnessError("postgres must not be a superuser in the image")
        if self.calibration["client_roles"] != ["anon", "authenticated", "service_role"]:
            raise HarnessError("anon, authenticated and service_role must exist in the image")

    def _wait_ready(self):
        deadline = time.time() + 180
        streak = 0
        while time.time() < deadline:
            state = _run(["docker", "inspect", "--format", "{{.State.Running}}", self.name])
            if state.stdout.strip() != "true":
                logs = _run(["docker", "logs", "--tail", "15", self.name])
                raise HarnessError(f"container exited during start-up: {_tail(logs.stdout + logs.stderr, 10)}")
            probe = self._psql(
                "select count(*) from pg_roles where rolname in ('anon','authenticated','service_role')", flags=["-At"]
            )
            streak = streak + 1 if probe.returncode == 0 and probe.stdout.strip() == "3" else 0
            if streak >= 2:
                return
            time.sleep(3)
        raise HarnessError("database did not become ready within 180s")

    def stop(self):
        """Remove the container by exact name; a real removal failure is raised."""
        if not self.started:
            return
        res = _run(["docker", "rm", "-f", "-v", self.name])
        self.started = False
        if res.returncode != 0 and "No such container" not in (res.stderr or ""):
            raise HarnessError(f"failed to remove container {self.name}: {_tail(res.stderr, 3)}")

    # -- SQL -------------------------------------------------------------------
    def _psql(self, sql, flags=None, user="postgres", timeout=300):
        args = [
            "docker", "exec", "-i", "-e", "PGPASSWORD", self.name,
            "psql", "-h", "localhost", "-U", user, "-d", "postgres",
            "-X", "-q", "-v", "ON_ERROR_STOP=1", *(flags or ["-At"]), "-f", "-",
        ]
        return _run(args, input_text=sql, extra_env={"PGPASSWORD": self.password}, timeout=timeout)

    def query(self, sql):
        res = self._psql(sql)
        if res.returncode != 0:
            raise HarnessError(f"psql failed: {_tail(res.stderr, 6)}")
        return res.stdout.strip()

    # -- baseline replay ---------------------------------------------------------
    def replay(self):
        spec = json.loads(BASELINES_PATH.read_text(encoding="utf-8"))
        inputs = list(spec["common"])
        if self.baseline in {"A", "C"}:
            inputs += list(spec["A_only"])
        if self.baseline == "C":
            inputs += list(spec["ordering_only_inputs"])
        if len(inputs) != EXPECTED_INPUTS[self.baseline]:
            raise HarnessError(f"baseline {self.baseline} lists {len(inputs)} inputs, expected {EXPECTED_INPUTS[self.baseline]}")
        inputs.sort(key=lambda item: item["path"])
        for item in inputs:
            if not (BLOB_ID.match(item["blob"]) and MIGRATION_NAME.match(item["path"])):
                raise HarnessError(f"malformed baseline entry {item['path']!r}")
            present = _run(["git", "cat-file", "-e", f"{item['blob']}^{{blob}}"])
            if present.returncode != 0:
                raise HarnessError(
                    f"blob {item['blob']} for {item['path']} is not in the local git object store; "
                    "baseline A needs the object from source commit 30b6ec9 (see baselines.json provenance), which must be fetched"
                )
            blob = _run(["git", "cat-file", "blob", item["blob"]])
            if blob.returncode != 0 or not blob.stdout:
                raise HarnessError(f"blob for {item['path']} not readable")
            res = self._psql(blob.stdout)
            if res.returncode != 0:
                raise HarnessError(f"replay stopped at {item['path']}: {_tail(res.stderr, 6)}")
            self.replayed += 1
        self.red = json.loads(self.query(_read_only((HARNESS_DIR / "20_red_baseline.sql").read_text(encoding="utf-8"))))
        # Pre-M1 observations for the T2 cells (read-only; nothing is changed).
        self.pre = self._observe()
        self.pre_probes = self._probes()
        self.is_replayed = True

    # -- T2 (M1) ----------------------------------------------------------------
    def _observe(self):
        return json.loads(self.query(_read_only((HARNESS_DIR / "30_green_m1.sql").read_text(encoding="utf-8"))))

    def _probes(self):
        """Run each probe as the client role inside a transaction that is rolled back."""
        seen: dict[str, list[str]] = {}
        for label, role, stmt in PROBES:
            res = self._psql(f"BEGIN;\nSET LOCAL ROLE {role};\n{stmt};\nROLLBACK;\n")
            if res.returncode == 0:
                outcome = "ok"
            elif DENIED in (res.stderr or ""):
                outcome = "denied"
            else:
                outcome = "error: " + _tail(res.stderr, 1)[:120]
            seen.setdefault(role, []).append(f"{label}:{outcome}")
        return seen

    def apply_m1(self):
        """Apply the M1 migration exactly as written (working tree) as the owner role, then observe."""
        if self.m1_applied or self.m1_observed:
            return
        if M1_SKIP_APPLY:
            # RED-proof mode: observe the untouched pre-M1 state as if it were
            # the post-M1 state, so each green expectation is tested against it.
            self.green = self._observe()
            self.post_probes = self._probes()
            self.m1_observed = True
            return
        res = self._psql(M1_PATH.read_text(encoding="utf-8"))
        if res.returncode != 0:
            raise HarnessError(f"M1 failed: {_tail(res.stderr, 6)}")
        self.green = self._observe()
        self.post_probes = self._probes()
        self.m1_applied = True

    def seed_drift(self):
        """Seed column-level privileges that no baseline carries, to prove M1's column loop clears them."""
        res = self._psql(
            "GRANT UPDATE (tier) ON TABLE public.profiles TO authenticated;\n"
            "GRANT INSERT (email) ON TABLE public.profiles TO authenticated;\n"
        )
        if res.returncode != 0:
            raise HarnessError(f"drift seed failed: {_tail(res.stderr, 4)}")
        self.seeded = self._observe()

    def reapply_m1(self):
        """Idempotency: a second application succeeds and changes nothing observable."""
        res = self._psql(M1_PATH.read_text(encoding="utf-8"))
        if res.returncode != 0:
            raise HarnessError(f"second M1 application failed: {_tail(res.stderr, 6)}")
        return self._observe()

    def own_row(self):
        """RLS own-row access for authenticated after M1, with two seeded users (rolled back is not needed: disposable)."""
        seed = self._psql(
            "INSERT INTO auth.users (id, email) VALUES "
            f"('{USER_1}', 'own-row-1@example.invalid'), ('{USER_2}', 'own-row-2@example.invalid');\n",
            user="supabase_admin",
        )
        if seed.returncode != 0:
            raise HarnessError(f"own-row seed failed: {_tail(seed.stderr, 4)}")
        # Both the combined claims document and the per-claim setting are set so that
        # either form of auth.uid() in the image resolves the user.
        claims = (
            f"SET LOCAL request.jwt.claims = '{{\"sub\": \"{USER_1}\", \"role\": \"authenticated\"}}';\n"
            f"SET LOCAL request.jwt.claim.sub = '{USER_1}';"
        )
        # Seed validity: the signup trigger must have created both profile rows, and auth.uid() must resolve.
        made = self.query(f"SELECT count(*) FROM public.profiles WHERE id IN ('{USER_1}', '{USER_2}')")
        if made != "2":
            raise HarnessError(f"own-row seed did not create two profile rows (found {made})")
        uid = self._psql(f"BEGIN;\nSET LOCAL ROLE authenticated;\n{claims}\nSELECT auth.uid();\nROLLBACK;\n")
        if uid.returncode != 0 or uid.stdout.strip() != USER_1:
            raise HarnessError(f"auth.uid() did not resolve to the seeded user: rc={uid.returncode} out={uid.stdout.strip()!r} err={_tail(uid.stderr, 2)}")

        def lines(stmt):
            res = self._psql(f"BEGIN;\nSET LOCAL ROLE authenticated;\n{claims}\n{stmt};\nROLLBACK;\n")
            if res.returncode != 0:
                raise HarnessError(f"own-row probe failed: {_tail(res.stderr, 3)}")
            return [ln for ln in res.stdout.splitlines() if ln.strip()]

        visible = lines("SELECT id FROM public.profiles")
        own = lines(f"UPDATE public.profiles SET full_name = 'own-row' WHERE id = '{USER_1}' RETURNING id")
        other = lines(f"UPDATE public.profiles SET full_name = 'own-row' WHERE id = '{USER_2}' RETURNING id")
        return {"own_row": {"authenticated": [f"visible:{len(visible)}", f"update_own:{len(own)}", f"update_other:{len(other)}"]}}

    def run_negative_inherit(self):
        """Make authenticated inherit service_role, then M1 must refuse and roll back completely."""
        if self.negative is not None:
            return
        if M1_SKIP_APPLY:
            raise HarnessError("M1 apply skipped (PR_SEC_01_M1_SKIP_APPLY=1, RED-proof mode)")
        # Setup needs a superuser; supabase_admin is the image's.
        setup = self._psql("GRANT service_role TO authenticated;\n", user="supabase_admin")
        if setup.returncode != 0:
            raise HarnessError(f"negative setup failed: {_tail(setup.stderr, 4)}")
        before = self._observe()
        res = self._psql(M1_PATH.read_text(encoding="utf-8"))
        after = self._observe()
        self.negative = {
            "refused": res.returncode != 0,
            "reason": (res.stderr or ""),
            "unchanged": after == before,
        }

    # -- T3 (M2) ----------------------------------------------------------------
    def _observe_m2(self):
        sql = (HARNESS_DIR / "40_green_m2.sql").read_text(encoding="utf-8")
        return json.loads(self.query(_read_only(sql)))

    def apply_m2(self):
        """Apply M2 once on top of M1, then capture its owner, ACL and source contract."""
        if self.m2_applied or self.m2_observed is not None:
            return
        if not self.m1_applied:
            raise HarnessError("M2 requires M1 to have applied successfully first")
        if not M2_SKIP_APPLY:
            res = self._psql(M2_PATH.read_text(encoding="utf-8"))
            if res.returncode != 0:
                raise HarnessError(f"M2 failed: {_tail(res.stderr, 6)}")
            self.m2_applied = True
        self.m2_observed = self._observe_m2()

    def apply_pr1_variant(self):
        """Replay the approved PR #1 blob only in ordering baseline C."""
        if self.baseline != "C":
            raise HarnessError("the PR #1 ordering variant is valid only on baseline C")
        present = _run(["git", "cat-file", "-e", f"{PR1_VARIANT_BLOB}^{{blob}}"])
        if present.returncode != 0:
            raise HarnessError(f"pinned PR #1 variant blob {PR1_VARIANT_BLOB} is absent from the local git object store")
        blob = _run(["git", "cat-file", "blob", PR1_VARIANT_BLOB])
        if blob.returncode != 0 or not blob.stdout:
            raise HarnessError("pinned PR #1 variant blob is not readable")
        res = self._psql(blob.stdout)
        if res.returncode != 0:
            raise HarnessError(f"PR #1 ordering variant failed: {_tail(res.stderr, 6)}")

    def assert_m2_catalog(self):
        if self.m2_observed is None:
            raise HarnessError("M2 catalog has not been observed")
        seen = self.m2_observed
        funcs = seen["functions"]
        assert funcs["internal_owner"] == funcs["rpc_owner"] == funcs["trigger_owner"] == "postgres"
        assert funcs["internal_security_definer"] is True
        assert funcs["rpc_security_definer"] is True
        assert funcs["trigger_security_definer"] is True
        assert "DELETE FROM public.profiles" not in funcs["trigger_source"]
        assert "UPDATE public.profiles" not in funcs["trigger_source"]
        for key in ("internal_config", "rpc_config"):
            config = funcs[key] or []
            joined = " ".join(config)
            assert "search_path=pg_catalog, public, pg_temp" in joined, f"{key}: fixed search_path is absent"
            assert "lock_timeout=3s" in joined, f"{key}: lock timeout is absent"
            assert "statement_timeout=5s" in joined, f"{key}: statement timeout is absent"
        assert "search_path=pg_catalog, public, pg_temp" in " ".join(funcs["trigger_config"] or [])
        assert seen["execute"]["rpc"] == {"anon": False, "authenticated": False, "service_role": True}
        assert seen["execute"]["internal"] == {"anon": False, "authenticated": False, "service_role": False}
        assert seen["execute"]["trigger"] == {"anon": False, "authenticated": False, "service_role": False}
        assert "'starter'" in (seen["profiles"]["tier_default"] or "")
        assert "'trialing'" in (seen["profiles"]["subscription_status_default"] or "")
        assert "gen_random_uuid()" in (seen["profiles"]["api_key_default"] or "")

    def _insert_auth_user(self, user_id, email, metadata=None, created_at="2020-01-01T00:00:00+00:00"):
        meta = json.dumps(metadata or {}, separators=(",", ":"))
        sql = (
            "INSERT INTO auth.users (id, email, raw_user_meta_data, created_at) VALUES ("
            f"{_sql_literal(user_id)}::uuid, {_sql_literal(email)}, {_sql_literal(meta)}::jsonb, "
            f"{_sql_literal(created_at)}::timestamptz);"
        )
        res = self._psql(sql, user="supabase_auth_admin")
        if res.returncode != 0:
            raise HarnessError(f"auth user seed failed: {_tail(res.stderr, 4)}")

    def _profile(self, user_id):
        sql = (
            "SELECT row_to_json(p)::text FROM public.profiles AS p WHERE p.id = "
            f"{_sql_literal(user_id)}::uuid;"
        )
        raw = self.query(_read_only(sql))
        if not raw:
            return None
        return json.loads(raw)

    def _rpc(self, user_id, *, search_path=None):
        prefix = "BEGIN;\nSET LOCAL ROLE service_role;\n"
        if search_path:
            prefix += f"SET LOCAL search_path = {search_path};\n"
        sql = prefix + f"SELECT out_outcome FROM public.provision_neutral_profile({_sql_literal(user_id)}::uuid);\nCOMMIT;\n"
        res = self._psql(sql)
        if res.returncode != 0:
            raise HarnessError(f"service provisioning RPC failed: {_tail(res.stderr, 12)}")
        return res.stdout.strip().splitlines()[-1]

    def _seed_without_trigger(self, user_id, email, metadata=None):
        email_sql = "NULL" if email is None else _sql_literal(email)
        sql = (
            "BEGIN;\n"
            "ALTER TABLE auth.users DISABLE TRIGGER on_auth_user_created;\n"
            f"INSERT INTO auth.users (id, email, raw_user_meta_data, created_at) VALUES ({_sql_literal(user_id)}::uuid, "
            f"{email_sql}, {_sql_literal(json.dumps(metadata or {}, separators=(',', ':')))}::jsonb, "
            "'2020-01-01T00:00:00+00:00'::timestamptz);\n"
            "ALTER TABLE auth.users ENABLE TRIGGER on_auth_user_created;\n"
            "COMMIT;\n"
        )
        res = self._psql(sql, user="supabase_admin")
        if res.returncode != 0:
            raise HarnessError(f"auth user no-trigger seed failed: {_tail(res.stderr, 4)}")

    def run_m2_behavior(self):
        # Metadata is hostile input: only the three bounded display fields are accepted.
        self._insert_auth_user(M2_USER, "Exact.Case@example.invalid", {
            "full_name": "N" * 300, "avatar_url": "https://avatar.example.invalid/x",
            "company_name": "Example Co", "tier": "enterprise", "subscription_tier": "enterprise",
            "subscription_status": "active", "trial_ends_at": "2099-01-01T00:00:00Z",
            "stripe_customer_id": "attacker-controlled", "shopify_store_id": "attacker-controlled",
            "billing_provider": "attacker-controlled", "shopify_charge_id": "attacker-controlled",
            "api_key": "attacker-controlled",
        })
        profile = self._profile(M2_USER)
        assert profile is not None, "signup trigger must create a profile"
        assert profile["email"] == "Exact.Case@example.invalid"
        assert profile["full_name"] == "N" * 255
        assert profile["avatar_url"] == "https://avatar.example.invalid/x"
        assert profile["company_name"] == "Example Co"
        assert profile["tier"] == "starter" and profile["subscription_status"] == "trialing"
        assert profile["stripe_customer_id"] is None
        assert profile.get("billing_provider") is None
        assert profile.get("shopify_charge_id") is None
        assert "attacker-controlled" not in json.dumps(profile)
        assert profile["subscription_tier"] == "starter"
        assert self.query(_read_only(
            f"SELECT count(*) FROM public.shopify_stores WHERE user_id = '{M2_USER}'::uuid;")) == "0"
        assert profile["trial_ends_at"] == "2020-01-04T00:00:00+00:00"
        assert re.fullmatch(r"ic_live_[0-9a-f]{48}", profile["api_key"])

        # A profile email can diverge from auth.users. A colliding signup must
        # keep the existing profile and child row, placing only the new row at
        # its deterministic reserved-domain address.
        self._insert_auth_user(M2_COLLISION_OWNER, "owner@example.invalid", {"full_name": "Owner"})
        update = self._psql(
            "UPDATE public.profiles SET email = 'shared@example.invalid', tier = 'agency', subscription_tier = 'agency', "
            f"subscription_status = 'active' WHERE id = '{M2_COLLISION_OWNER}'::uuid;\n"
            f"INSERT INTO public.monitored_domains (user_id, domain_name) VALUES ('{M2_COLLISION_OWNER}'::uuid, 'owner.example.invalid');"
        )
        if update.returncode != 0:
            raise HarnessError(f"collision fixture failed: {_tail(update.stderr, 4)}")
        self._insert_auth_user(M2_COLLISION_NEW, "shared@example.invalid", {
            "tier": "enterprise", "subscription_status": "active", "stripe_customer_id": "untrusted",
        })
        owner = self._profile(M2_COLLISION_OWNER)
        newcomer = self._profile(M2_COLLISION_NEW)
        assert owner["email"] == "shared@example.invalid" and owner["tier"] == "agency"
        assert owner["subscription_tier"] == "agency"
        assert owner["subscription_status"] == "active"
        child_count = self.query(_read_only(
            f"SELECT count(*) FROM public.monitored_domains WHERE user_id = '{M2_COLLISION_OWNER}'::uuid;"
        ))
        assert child_count == "1", "email conflict must preserve the original profile's child rows"
        assert newcomer["email"] == f"{M2_COLLISION_NEW}@unassigned.inboundcheck.invalid"
        assert newcomer["tier"] == "starter" and newcomer["subscription_status"] == "trialing"
        assert newcomer["stripe_customer_id"] is None
        assert newcomer.get("billing_provider") is None
        assert newcomer.get("shopify_charge_id") is None
        assert "untrusted" not in json.dumps(newcomer)
        assert newcomer["subscription_tier"] == "starter"
        assert self.query(_read_only(
            f"SELECT count(*) FROM public.shopify_stores WHERE user_id = '{M2_COLLISION_NEW}'::uuid;")) == "0"

        # Exact-case uniqueness remains exact-case: differently cased email
        # values coexist; matching exact-case values use the placeholder path.
        self._insert_auth_user(M2_CASE_OWNER, "Case@example.invalid", {})
        self._insert_auth_user(M2_CASE_NEW, "case@example.invalid", {})
        assert self._profile(M2_CASE_OWNER)["email"] == "Case@example.invalid"
        assert self._profile(M2_CASE_NEW)["email"] == "case@example.invalid"

        # The trigger shields signup from a provisioning failure. After removing
        # the disposable failure trigger, the service entrypoint repairs it.
        fail_setup = self._psql(
            "CREATE OR REPLACE FUNCTION public.pr_sec_01_test_fail_profile_insert() RETURNS trigger "
            "LANGUAGE plpgsql AS $$ BEGIN IF NEW.id = '00000000-0000-4000-8000-0000000000a8'::uuid "
            "THEN RAISE EXCEPTION 'test-only profile insertion failure'; "
            "ELSIF NEW.id = '00000000-0000-4000-8000-0000000000b2'::uuid "
            "THEN RAISE query_canceled USING MESSAGE = 'test-only cancellation'; "
            "END IF; RETURN NEW; END; $$; "
            "CREATE TRIGGER pr_sec_01_test_fail_profile_insert BEFORE INSERT ON public.profiles "
            "FOR EACH ROW EXECUTE FUNCTION public.pr_sec_01_test_fail_profile_insert();"
        )
        if fail_setup.returncode != 0:
            raise HarnessError(f"failure trigger setup failed: {_tail(fail_setup.stderr, 4)}")
        self._insert_auth_user(M2_TRIGGER_FAILURE, "repair@example.invalid", {})
        assert self._profile(M2_TRIGGER_FAILURE) is None, "trigger failure must not abort signup or create a partial profile"
        canceled_user = "00000000-0000-4000-8000-0000000000b2"
        self._insert_auth_user(canceled_user, "canceled@example.invalid", {})
        assert self._profile(canceled_user) is None, "QUERY_CANCELED must not abort auth signup"
        fail_cleanup = self._psql(
            "DROP TRIGGER pr_sec_01_test_fail_profile_insert ON public.profiles; "
            "DROP FUNCTION public.pr_sec_01_test_fail_profile_insert();"
        )
        if fail_cleanup.returncode != 0:
            raise HarnessError(f"failure trigger cleanup failed: {_tail(fail_cleanup.stderr, 3)}")
        assert self._rpc(M2_TRIGGER_FAILURE) == "created", "service RPC must repair a missing profile"
        assert self._profile(M2_TRIGGER_FAILURE) is not None
        assert self._rpc(canceled_user) == "created"

        # Exercise each service outcome against auth.users as the source of truth.
        self._seed_without_trigger(M2_RPC_CREATED, "rpc-created@example.invalid", {"full_name": "RPC"})
        assert self._rpc(M2_RPC_CREATED) == "created"
        assert self._rpc(M2_RPC_CREATED) == "exists"
        self._insert_auth_user(M2_RPC_COLLISION_OWNER, "rpc-owner@example.invalid", {})
        diverge = self._psql(
            "UPDATE public.profiles SET email = 'rpc-collision@example.invalid' "
            f"WHERE id = '{M2_RPC_COLLISION_OWNER}'::uuid;"
        )
        if diverge.returncode != 0:
            raise HarnessError(f"RPC collision fixture failed: {_tail(diverge.stderr, 3)}")
        self._seed_without_trigger(M2_REPAIR_EMAIL_CONFLICT, "rpc-collision@example.invalid", {})
        assert self._rpc(M2_REPAIR_EMAIL_CONFLICT) == "email_conflict"
        assert self._profile(M2_REPAIR_EMAIL_CONFLICT)["email"] == f"{M2_REPAIR_EMAIL_CONFLICT}@unassigned.inboundcheck.invalid"
        no_email_user = "00000000-0000-4000-8000-0000000000af"
        self._seed_without_trigger(no_email_user, None, {})
        assert self._rpc(no_email_user) == "created", "a missing email is not an email collision"
        assert self._profile(no_email_user)["email"] == f"{no_email_user}@unassigned.inboundcheck.invalid"
        assert self._rpc("00000000-0000-4000-8000-0000000000ad") == "no_auth_user"

    def run_m2_idempotent(self):
        self._insert_auth_user(M2_IDEMPOTENT, "idempotent@example.invalid", {"full_name": "Initial"})
        before = self._profile(M2_IDEMPOTENT)
        changed = self._psql(
            "UPDATE public.profiles SET tier = 'agency', subscription_tier = 'agency', subscription_status = 'active', "
            f"full_name = 'billing-owned' WHERE id = '{M2_IDEMPOTENT}'::uuid;"
        )
        if changed.returncode != 0:
            raise HarnessError(f"idempotency fixture failed: {_tail(changed.stderr, 3)}")
        protected_before = self._profile(M2_IDEMPOTENT)
        outcome = self._rpc(M2_IDEMPOTENT)
        after = self._profile(M2_IDEMPOTENT)
        assert outcome == "exists"
        for field in ("email", "full_name", "tier", "subscription_status", "trial_ends_at", "api_key"):
            assert after[field] == protected_before[field], f"re-provisioning changed existing profile field {field}"
        assert before["id"] == after["id"]

    def run_m2_security(self):
        for role in ("anon", "authenticated"):
            denied = self._psql(
                f"BEGIN; SET LOCAL ROLE {role}; SELECT * FROM public.provision_neutral_profile('{M2_USER}'::uuid); ROLLBACK;"
            )
            assert denied.returncode != 0 and "permission denied" in (denied.stderr or "").lower(), (
                f"{role} unexpectedly invoked the service-only provisioning RPC"
            )
        source = M2_PATH.read_text(encoding="utf-8")
        verify = source.split("-- PR-SEC-01 M2 ACL VERIFY BEGIN", 1)[1].split(
            "-- PR-SEC-01 M2 ACL VERIFY END", 1)[0]
        for tamper in (
            "GRANT EXECUTE ON FUNCTION public.provision_neutral_profile(uuid) TO anon;",
            "GRANT EXECUTE ON FUNCTION public.provision_neutral_profile_internal(uuid,text,jsonb,timestamptz) TO service_role;",
            "REVOKE EXECUTE ON FUNCTION public.provision_neutral_profile(uuid) FROM service_role;",
        ):
            denied = self._psql("BEGIN;\n" + tamper + "\n" + verify + "\nROLLBACK;")
            assert denied.returncode != 0 and "M2 ACL verification failed" in denied.stderr, (
                f"M2 ACL verification accepted tamper: {tamper}"
            )

        # A shadow in public precedes pg_catalog on the caller's hostile path.
        # The SECURITY DEFINER functions must still resolve pg_catalog.left.
        shadow = self._psql(
            "CREATE FUNCTION public.left(text, integer) RETURNS text LANGUAGE plpgsql "
            "AS $$ BEGIN RAISE EXCEPTION 'PR-SEC-01 shadow executed'; END; $$;"
        )
        if shadow.returncode != 0:
            raise HarnessError(f"hostile shadow setup failed: {_tail(shadow.stderr, 3)}")
        try:
            probe = self._psql(
                "BEGIN; SET LOCAL search_path = public, pg_catalog, pg_temp; "
                "SELECT left('probe', 1); ROLLBACK;"
            )
            assert probe.returncode != 0 and "PR-SEC-01 shadow executed" in probe.stderr, (
                "caller search_path did not resolve the planted shadow"
            )
            shadow_user = "00000000-0000-4000-8000-0000000000ae"
            self._seed_without_trigger(shadow_user, "path-test@example.invalid", {"full_name": "Safe"})
            outcome = self._rpc(shadow_user, search_path="public, pg_catalog, pg_temp")
            assert outcome == "created", "hostile caller shadow changed provisioning outcome"
            assert self._profile(shadow_user)["full_name"] == "Safe"
        finally:
            cleanup = self._psql("DROP FUNCTION public.left(text, integer);")
            if cleanup.returncode != 0:
                raise HarnessError(f"hostile shadow cleanup failed: {_tail(cleanup.stderr, 3)}")
        assert not self.query(_read_only(
            "SELECT has_table_privilege('authenticated', 'public.profiles', 'INSERT');"
        )) == "t", "M1 client INSERT protection must remain in place"

    def run_m2_concurrency(self):
        import subprocess

        self._insert_auth_user(M2_CONCURRENT, "concurrent@example.invalid", {})
        removed = self._psql(f"DELETE FROM public.profiles WHERE id = '{M2_CONCURRENT}'::uuid")
        if removed.returncode != 0:
            raise HarnessError(f"concurrency fixture cleanup failed: {_tail(removed.stderr, 3)}")
        call = (HARNESS_DIR / "60_concurrency.sql").read_text(encoding="utf-8")
        call = call.replace("__PR_SEC_01_USER_ID__", M2_CONCURRENT)
        args = ["docker", "exec", "-i", "-e", "PGPASSWORD", self.name,
                "psql", "-h", "localhost", "-U", "postgres", "-d", "postgres",
                "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-f", "-"]
        env = dict(os.environ, PGPASSWORD=self.password)
        holder = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            holder.stdin.write("BEGIN; SET LOCAL ROLE service_role;\n" + call + "\n")
            holder.stdin.flush()
            first = pool.submit(holder.stdout.readline).result(timeout=30).strip()
            assert first == "created", f"first provisioning session returned {first!r}"
            contender_sql = ("BEGIN; SET LOCAL ROLE service_role; "
                             "SET LOCAL application_name = 'pr_sec_01_m2_contender';\n"
                             + call + "\nCOMMIT;")
            future = pool.submit(self._psql, contender_sql, timeout=30)
            deadline = time.monotonic() + 10
            blocked = False
            while time.monotonic() < deadline:
                waiting = self.query(_read_only(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = "
                    "'pr_sec_01_m2_contender' AND wait_event_type = 'Lock';"))
                if waiting == "1":
                    blocked = True
                    break
                time.sleep(0.1)
            assert blocked, "second provisioning session did not contend on the uncommitted profile"
            holder.stdin.write("COMMIT;\n")
            holder.stdin.close()
            result = future.result(timeout=30)
            if result.returncode != 0:
                raise HarnessError(f"concurrent provisioning call failed: {_tail(result.stderr, 3)}")
            outcomes = [first, result.stdout.strip().splitlines()[-1]]
        finally:
            if holder.poll() is None:
                holder.kill()
            try:
                holder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass  # preserve the original assertion or timeout
            pool.shutdown(wait=True, cancel_futures=True)
        assert sorted(outcomes) == ["created", "exists"], f"concurrent callers did not converge: {outcomes}"
        count = self.query(_read_only(f"SELECT count(*) FROM public.profiles WHERE id = '{M2_CONCURRENT}'::uuid;"))
        assert count == "1", "concurrent provisioning must create exactly one profile"

    def run_m2_rollback(self):
        sql = (HARNESS_DIR / "70_rollback_compensation.sql").read_text(encoding="utf-8")
        result = self._psql(sql)
        if result.returncode != 0:
            raise HarnessError(f"rollback/compensation assertions failed: {_tail(result.stderr, 5)}")
        # The test-only invalid call was caught. Reapplying the migration is
        # idempotent and must leave all catalog observations unchanged.
        before = self._observe_m2()
        reapplied = self._psql(M2_PATH.read_text(encoding="utf-8"))
        if reapplied.returncode != 0:
            raise HarnessError(f"M2 compensation reapplication failed: {_tail(reapplied.stderr, 5)}")
        assert self._observe_m2() == before, "reapplying M2 must not change its security contract"

    def run_m2_ordering(self, *, variant_before):
        if self.baseline != "C":
            raise HarnessError("PR #1 ordering checks require profile-scoped baseline C")
        if variant_before:
            self.apply_pr1_variant()
            self.apply_m1()
            self.apply_m2()
        else:
            self.apply_m1()
            self.apply_m2()
            self.apply_pr1_variant()
            self.m2_observed = self._observe_m2()
        sql = (HARNESS_DIR / "50_ordering_pr1.sql").read_text(encoding="utf-8")
        result = self._psql(_read_only(sql))
        if result.returncode != 0:
            raise HarnessError(f"PR #1/M1/M2 ordering invariants failed: {_tail(result.stderr, 5)}")
        self.assert_m2_catalog()


_ENVS: dict[tuple, PgEnv] = {}
_FAILED: dict[tuple, BaseException] = {}


def _env(major: int, baseline: str, *, replayed: bool, scenario=None, applied: bool = False, m2: bool = False) -> PgEnv:
    key = (major, baseline, scenario)
    if key in _FAILED:
        raise HarnessError(f"environment PG{major}/{baseline} already failed: {_FAILED[key]}")
    env = _ENVS.get(key)
    try:
        if env is None:
            env = PgEnv(major, baseline, scenario)
            _ENVS[key] = env
            env.start()
        if replayed and not env.is_replayed:
            env.replay()
        if scenario == "drift" and env.seeded is None:
            env.seed_drift()
        if applied or m2:
            env.apply_m1()
        if m2:
            env.apply_m2()
    except BaseException as exc:  # noqa: BLE001 - recorded so dependent cells fail fast
        _FAILED[key] = exc
        raise
    return env


@pytest.fixture(scope="module", autouse=True)
def _cleanup_containers():
    yield
    if not _ENVS:
        return
    errors = []
    for env in _ENVS.values():
        try:
            env.stop()
        except HarnessError as exc:
            errors.append(str(exc))
    # Per-run label sweep: anything of this run that is still present is a leak.
    left = _run(["docker", "ps", "-aq", "--filter", f"label={RUN_LABEL}"])
    for cid in left.stdout.split():
        _run(["docker", "rm", "-f", "-v", cid])
        errors.append(f"leaked container {cid[:12]} was removed by the sweep")
    assert not errors, "; ".join(errors)


def _expect_match(cell, observed):
    """Check observed {key: {role: [items]}} against the cell's normative spec.

    The spec is {key: {role: {"exact": [...]} | {"includes": [...], "excludes": [...]}}}
    and was validated at load (no empty rule, no unknown key). Roles absent from
    the observation count as an empty list. Roles absent from the spec are not
    checked.
    """
    spec = cell["expect"]
    assert set(spec) == set(observed), f"{cell['id']}: spec keys {sorted(spec)} != observed keys {sorted(observed)}"
    problems = []
    for key, roles in spec.items():
        seen = observed[key]
        for role, rule in sorted(roles.items()):
            have = set(seen.get(role) or [])
            if "exact" in rule and have != set(rule["exact"]):
                problems.append(f"{key}.{role}: exact {sorted(rule['exact'])} != observed {sorted(have)}")
            missing = set(rule.get("includes", [])) - have
            if missing:
                problems.append(f"{key}.{role}: missing {sorted(missing)}")
            present = set(rule.get("excludes", [])) & have
            if present:
                problems.append(f"{key}.{role}: must not hold {sorted(present)}")
    assert not problems, f"{cell['id']}: " + "; ".join(problems) + f" | observed={json.dumps(observed, sort_keys=True)}"


def _run_cell(cell, record):
    major, baseline, step = cell["major"], cell["baseline"], cell["step"]
    if step.startswith("m2.ordering_"):
        scenario = step
        env = _env(major, baseline, replayed=True, scenario=scenario)
        env.run_m2_ordering(variant_before=step == "m2.ordering_before")
        record("m2_sha256", hashlib.sha256(M2_PATH.read_bytes()).hexdigest())
    elif step.startswith("m2."):
        env = _env(major, baseline, replayed=True, m2=True)
        record("m1_sha256", hashlib.sha256(M1_PATH.read_bytes()).hexdigest())
        record("m2_sha256", hashlib.sha256(M2_PATH.read_bytes()).hexdigest())
        env.assert_m2_catalog()
        if step == "m2.apply":
            assert env.m2_applied is True, "M2 must be applied for the green cell"
        elif step == "m2.behavior":
            env.run_m2_behavior()
        elif step == "m2.security":
            env.run_m2_security()
        elif step == "m2.idempotent":
            env.run_m2_idempotent()
        elif step == "m2.concurrency":
            env.run_m2_concurrency()
        elif step == "m2.rollback":
            env.run_m2_rollback()
    elif step.startswith("cal."):
        cal = _env(major, baseline, replayed=False).calibration
        if step == "cal.roles":
            assert cal["postgres_superuser"] is False
            assert cal["client_roles"] == ["anon", "authenticated", "service_role"]
            assert cal["server_version_num"] // 10000 == major
        elif step == "cal.auth":
            assert cal["auth_users"] is True
            assert cal["auth_uid"] is True
        elif step == "cal.default_acl":
            _expect_match(cell, {"default_acl": cal["default_acl"]})
        else:  # cal.extensions: record, never fail on either resolution state
            assert isinstance(cal["gen_random_bytes_resolves"], bool)
            assert cal["trusted_extensions"] is None or isinstance(cal["trusted_extensions"], list)
            record("gen_random_bytes_resolves", cal["gen_random_bytes_resolves"])
            record("trusted_extensions", json.dumps(cal["trusted_extensions"]))
    elif step == "base.replay":
        env = _env(major, baseline, replayed=True)
        assert env.replayed == EXPECTED_INPUTS[baseline]
    elif step == "m1.probes_pre":
        # Pre-M1 (RED): observed before the migration is applied.
        env = _env(major, baseline, replayed=True)
        _expect_match(cell, {"probes": env.pre_probes})
    elif step == "m1.negative_inherit":
        env = _env(major, baseline, replayed=True, scenario="inherit")
        env.run_negative_inherit()
        assert env.negative["refused"], "M1 must refuse when a client role inherits a privileged role"
        assert "inherited table ACL entries reach a client role" in env.negative["reason"], _tail(env.negative["reason"], 3)
        assert env.negative["unchanged"], "a refused M1 must leave every observed privilege unchanged"
    elif step == "m1.drift_column":
        env = _env(major, baseline, replayed=True, scenario="drift", applied=True)
        # The seed must have taken effect before M1 (otherwise the cell proves nothing).
        seeded_cols = set((env.seeded["column_acl"].get("authenticated") or []))
        assert {"tier:UPDATE", "email:INSERT"} <= seeded_cols, f"drift seed not visible before M1: {sorted(seeded_cols)}"
        assert "tier" in (env.seeded["effective_update_columns"].get("authenticated") or [])
        assert env.m1_applied is True, "M1 must be applied for the drift cell"
        _expect_match(
            cell,
            {"column_acl": env.green["column_acl"], "effective_update_columns": env.green["effective_update_columns"]},
        )
    elif step.startswith("m1."):
        env = _env(major, baseline, replayed=True, applied=True)
        record("m1_sha256", hashlib.sha256(M1_PATH.read_bytes()).hexdigest())
        if step == "m1.apply":
            assert env.m1_applied is True
        elif step == "m1.table_acl":
            _expect_match(cell, {"table_acl": env.green["table_acl"]})
        elif step == "m1.column_acl":
            _expect_match(
                cell,
                {"column_acl": env.green["column_acl"], "effective_update_columns": env.green["effective_update_columns"]},
            )
        elif step == "m1.rls":
            assert env.pre["rls_enabled"] is True and env.green["rls_enabled"] is True
            assert env.pre["policy_count"] > 0
            assert env.green["policy_count"] == env.pre["policy_count"], "M1 must not change policies"
            assert env.green["policies"] == env.pre["policies"], "M1 must not rename, drop or swap a policy"
        elif step == "m1.idempotent":
            assert env.m1_applied is True, "M1 must have been applied once before the second application"
            again = env.reapply_m1()
            assert again == env.green, "a second M1 application must change nothing observable"
        elif step == "m1.own_row":
            _expect_match(cell, env.own_row())
        else:  # m1.probes
            _expect_match(cell, {"probes": env.post_probes})
    else:
        env = _env(major, baseline, replayed=True)
        assert env.red["profiles_exists"] is True
        if step == "red.table_acl":
            _expect_match(cell, {"table_acl": env.red["table_acl"]})
        else:
            _expect_match(
                cell,
                {"column_acl": env.red["column_acl"], "effective_update_columns": env.red["effective_update_columns"]},
            )


@pytest.mark.parametrize("cell", CELLS, ids=[c["id"] for c in CELLS])
def test_cell(cell, record_property):
    if not ENABLED:
        pytest.skip("PR_SEC_01_DB_HARNESS is not set; database harness cells run only when enabled")
    _run_cell(cell, record_property)
