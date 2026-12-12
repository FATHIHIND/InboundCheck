# Runs INSIDE a disposable supabase/postgres container. Output: machine-checked lines "RES|<key>|<value>". Synthetic fixture only.
set -u
P="psql -U postgres"
sh /tmp/canon.sh canon 2>&1 | tail -1 | sed 's/^/RES|canon|/'
$P -qAtc "create database prodlike template canon" >/dev/null 2>&1
$P -d prodlike -v ON_ERROR_STOP=1 -q -f /tmp/prodlike.sql >/dev/null 2>&1; echo "RES|prodlike_fixture_rc|$?"
echo "RES|server_version_num|$($P -d prodlike -Atc 'show server_version_num')"
M=/tmp/fgr_migration.sql
cnt() { $P -d "$1" -Atc "select count(*) from (values ('anon'),('authenticated')) x(r),(values ('public.notification_outbox'),('public.delivery_failure_events')) t(tbl), aclexplode(acldefault('r',10::oid)) p where has_table_privilege(x.r,t.tbl::regclass,p.privilege_type)"; }
svc() { $P -d "$1" -Atc "select count(*) from (values ('public.notification_outbox'),('public.delivery_failure_events')) t(tbl),(values ('SELECT'),('INSERT'),('UPDATE')) p(priv) where has_table_privilege('service_role',t.tbl::regclass,p.priv)"; }
mk() { $P -qAtc "create database $1 template prodlike" >/dev/null 2>&1 || exit 1; }
apply() { if [ "${F_GR_SKIP_APPLY:-0}" = 1 ]; then echo 0; else $P -d "$1" -v ON_ERROR_STOP=1 -qAt -f $M >/dev/null 2>&1; echo $?; fi; }
echo "RES|before_client_privileges|$(cnt prodlike)"
mk s_pos; echo "RES|apply_rc|$(apply s_pos)"
echo "RES|after_client_privileges|$(cnt s_pos)"
echo "RES|after_service_role_required_privileges|$(svc s_pos)"
echo "RES|after_anon_any_column_select|$($P -d s_pos -Atc "select has_any_column_privilege('anon','public.notification_outbox','SELECT') or has_any_column_privilege('authenticated','public.delivery_failure_events','SELECT')")"
echo "RES|reapply_rc|$(apply s_pos)"
echo "RES|after_reapply_client_privileges|$(cnt s_pos)"
mk s_col; $P -d s_col -v ON_ERROR_STOP=1 -q -v column=1 -f /tmp/negative_cases.sql >/dev/null 2>&1 || exit 1
echo "RES|col_before_anon_any_column_select|$($P -d s_col -Atc "select has_any_column_privilege('anon','public.notification_outbox','SELECT')")"
echo "RES|col_apply_rc|$(apply s_col)"
echo "RES|col_after_anon_any_column_select|$($P -d s_col -Atc "select has_any_column_privilege('anon','public.notification_outbox','SELECT')")"
for n in "ins|missing_insert" "upd|missing_update" "sel|missing_select"; do
  k=${n%%|*}; flag=${n#*|}; mk s_neg_$k; $P -d s_neg_$k -v ON_ERROR_STOP=1 -q -v "$flag=1" -f /tmp/negative_cases.sql >/dev/null 2>&1 || exit 1
  rc=$(apply s_neg_$k); [ "$rc" -ne 0 ] && v=nonzero || v=zero
  echo "RES|neg_${k}_apply_rc|$v"
  echo "RES|neg_${k}_rolled_back_anon_select|$($P -d s_neg_$k -Atc "select has_table_privilege('anon','public.notification_outbox','SELECT')")"
done
if [ "$($P -d prodlike -Atc 'show server_version_num')" -ge 170000 ]; then
  mk s_mt; $P -d s_mt -v ON_ERROR_STOP=1 -q -v maintain=1 -f /tmp/negative_cases.sql >/dev/null 2>&1 || exit 1
  echo "RES|maintain_before|$($P -d s_mt -Atc "select has_table_privilege('anon','public.notification_outbox','MAINTAIN')")"
  echo "RES|maintain_apply_rc|$(apply s_mt)"
  echo "RES|maintain_after|$($P -d s_mt -Atc "select has_table_privilege('anon','public.notification_outbox','MAINTAIN')")"
  mk s_pc; $P -d s_pc -v ON_ERROR_STOP=1 -q -v maintain_probe=1 -f /tmp/negative_cases.sql >/dev/null 2>&1 || exit 1
  echo "RES|postcondition_detects_maintain|$(cnt s_pc)"
fi
emit_identity() {
  db=$1; prefix=$2
  out=$($P -d "$db" -v ON_ERROR_STOP=1 -q -f /tmp/identity.sql 2>&1) || { echo 'RES|identity_error|identity SQL failed'; exit 1; }
  printf '%s\n' "$out" | grep -E 'R\|G[0-9]+' | sed 's/^.*R|/R|/' | awk -F'|' -v p="$prefix" '{split($2,a," "); print "RES|"p"_"a[1]"|"$3}' | cut -c1-150
  out=$($P -d "$db" -v ON_ERROR_STOP=1 -q -f /tmp/fence.sql 2>&1) || { echo 'RES|identity_error|fence SQL failed'; exit 1; }
  printf '%s\n' "$out" | grep -E 'R\|F[0-9]+' | sed 's/^.*R|/R|/' | awk -F'|' -v p="$prefix" '{split($2,a," "); print "RES|"p"_"a[1]"|"$2}' | cut -c1-150
}
mk s_pre
emit_identity s_pre pre_identity
mk s_fgr
[ "${F_GR_SKIP_APPLY:-0}" = 1 ] || $P -d s_fgr -v ON_ERROR_STOP=1 -qAt -f $M >/dev/null 2>&1
emit_identity s_fgr identity
