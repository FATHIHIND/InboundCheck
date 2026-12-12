# F-GR disposable database fixtures

The harness is `backend/tests/test_f_gr_db_harness.py`. Set `F_GR_REQUIRE_HARNESS=1` to require Docker cells; without it, tests skip so the ordinary backend suite stays offline. `F_GR_SKIP_APPLY=1` is a RED proof switch: it omits the new migration and must make post-migration assertions fail.

`baselines.json` pins the 35 historical migration blobs. `canon.sh` replays those files inside an isolated disposable Supabase Postgres container. `prodlike.sql`, `identity.sql`, `fence.sql`, and `negative_postconditions.sh` come from the verified CS-01 replay and regression scripts. The fixture uses synthetic users and credentials only. PostgreSQL 15 and 17 use digest-pinned images; PG17 PostgREST uses a digest-pinned image on a temporary internal network. Images are inspected locally and never pulled. No ports are published. Container and network cleanup is mandatory.

PostgREST receives libpq keyword/value connection information in `PGRST_DB_URI`. The old verified source's password-bearing URL is not copied. `expected/` contains assertions, not recorded outcomes. The fixture is intentionally scanner-blocked until the owner reviews exact path, rule, LF hash, and hit counts. Neither the scanner nor its allowlist is modified here.
