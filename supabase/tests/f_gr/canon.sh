set -u
db=$1
psql -U postgres -qAtc "create database $db"
pg_dump -U postgres -s -n auth --no-owner --no-privileges postgres 2>/dev/null | psql -U postgres -d $db -q >/dev/null 2>&1
psql -U postgres -d $db -qAtc "create schema if not exists extensions" -c "create extension if not exists pgcrypto schema extensions" -c "create extension if not exists \"uuid-ossp\" schema extensions" >/dev/null 2>&1
psql -U postgres -d $db -Atc "select count(*) from information_schema.tables where table_schema='auth'" -c "select proname from pg_proc where pronamespace='auth'::regnamespace" | tr '\n' ' '; echo
for f in $(ls /tmp/mig/*.sql | sort); do
  b=$(basename $f)
  out=$(psql -U postgres -d $db -v ON_ERROR_STOP=1 -qAt -f $f 2>&1) ; rc=$?
  if [ $rc -ne 0 ]; then echo "FAIL $b: $(echo "$out" | grep -m2 -i 'error' | cut -c1-220)"; exit 1; fi
done
echo "ALL_OK $(ls /tmp/mig/*.sql | wc -l) files"
