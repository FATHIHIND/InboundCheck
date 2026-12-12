#!/bin/sh
# Run from inside the disposable PostgreSQL container, on the internal network.
set -eu
for i in $(seq 1 30); do
  if curl -s -m 2 -o /dev/null "$BASE/"; then break; fi
  sleep 1
done
sh /tmp/pgrst_tests.sh
