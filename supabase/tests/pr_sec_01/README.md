# PR-SEC-01 database harness

Test-only material. Nothing here is a migration and nothing is applied to any real database.

- `cells.json`: the cell manifest. `cells` lists the junit testcase names `test_cell[<id>]` (the trusted runner requires each to pass with no skip), `cell_count` pins the number, and `definitions` describes each cell and must match `cells` one-to-one. T1 cells are calibration (roles, auth, extensions, default privileges) and RED-baseline (pre-M1) cells on PostgreSQL 15 and 17. A malformed manifest is a collection error in every mode.
- `baselines.json`: git blob ids of the replayed migrations (baseline A = 29 inputs, baseline B = 28). Files are read with `git cat-file blob`, so content is bound by object id. Baseline C (ordering variant) is added in T3.
  **Provenance caveat:** the one A-only input (`20261107000002_shopify_billing_columns.sql`) is not in this branch's `supabase/migrations`. Its blob comes from source commit `30b6ec9`, reachable only from `origin/p0-production-recovery`. A checkout without that object makes the baseline A cells fail closed with an explicit message; fetch that ref to run them.
- `10_calibration.sql`, `20_red_baseline.sql`: read-only catalog queries that emit one JSON document each.
- `backend/tests/test_pr_sec_01_db_harness.py`: the pytest wrapper.

## Modes

| Mode | Variables | Behaviour |
|---|---|---|
| off (default) | none | every cell skips with a reason; no subprocess, no container |
| enabled | `PR_SEC_01_DB_HARNESS=1` | cells run |
| require | `PR_SEC_01_REQUIRE_HARNESS=1` | cells run and never skip; Docker, image, major or manifest problems fail |

The trusted runner sets both variables itself when the diff touches `supabase/migrations/**`, this directory or the wrapper.

## Containers

Images are referenced by pinned digest and are never pulled by the harness. Containers run with `--network none`, no published ports, a tmpfs data directory, no mounts, `--rm`, a per-run name and `inboundcheck.pr-sec-01` labels, and are removed by exact name with a per-run label sweep that reports leaks. Docker is refused if `DOCKER_HOST` or `DOCKER_CONTEXT` is set. Calibration and RED queries run in a read-only transaction. The postgres password is random per run and never printed. No production credential or `.env` value is used.

## RED baseline

The `red.*` cells record the client privileges that exist on `public.profiles` before M1. They are expected to change in T2, which adds new green cells and does not edit these.
