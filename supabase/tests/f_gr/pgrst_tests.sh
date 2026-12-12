# env: BASE TA TANON TSVC
A=aaaaaaaa-0000-0000-0000-00000000000a; B=aaaaaaaa-0000-0000-0000-00000000000b
c(){ name=$1; tok=$2; meth=$3; path=$4; body=${5:-}; 
  if [ -n "$body" ]; then out=$(curl -s -m 15 -D /tmp/h -o /tmp/o -w "%{http_code}" -X $meth -H "Authorization: Bearer $tok" -H "Content-Type: application/json" -H "Prefer: return=representation" -d "$body" "$BASE$path");
  else out=$(curl -s -m 15 -D /tmp/h -o /tmp/o -w "%{http_code}" -X $meth -H "Authorization: Bearer $tok" -H "Prefer: return=representation" "$BASE$path"); fi
  auth=$(tr -d '\r' < /tmp/h | awk 'tolower($1)=="www-authenticate:" {print $2}')
  echo "R|$name|HTTP $out|$(head -c 110 /tmp/o | tr '\n' ' ')|$auth"; }
c "P01 auth A POST outbox row (attacker destination)" $TA POST /notification_outbox "{\"user_id\":\"$A\",\"status\":\"queued\",\"destination_chat_id\":\"attacker-chat\",\"idempotency_key\":\"forged-pgrst\"}"
c "P02 auth A PATCH own outbox fence/lease/status" $TA PATCH "/notification_outbox?id=eq.bbbbbbbb-0000-0000-0000-0000000000a1" '{"status":"dispatching","dispatch_started_at":null,"lease_until":"2020-01-01T00:00:00Z","destination_chat_id":"attacker-chat"}'
c "P03 auth A POST forged signature_verified event" $TA POST /delivery_failure_events "{\"user_id\":\"$A\",\"esp_provider\":\"synthetic\",\"provider_event_id\":\"forged-pgrst\",\"event_type\":\"bounce\",\"signature_verified\":true,\"processing_status\":\"queued\"}"
c "P04 auth A GET outbox" $TA GET "/notification_outbox?select=id,status"
c "P05 anon GET outbox" $TANON GET "/notification_outbox?select=id"
c "P06 anon POST outbox" $TANON POST /notification_outbox "{\"user_id\":\"$A\",\"status\":\"queued\",\"idempotency_key\":\"anon-pgrst\"}"
c "P07 auth A PATCH tenant B outbox row" $TA PATCH "/notification_outbox?id=eq.bbbbbbbb-0000-0000-0000-0000000000b1" '{"status":"dead_letter"}'
c "P08 auth A RPC claim_notification_outbox" $TA POST /rpc/claim_notification_outbox '{"p_worker_id":"cccccccc-0000-0000-0000-00000000000c","p_limit":1,"p_lease_timeout":"1 minute"}'
c "P09 svc GET outbox" $TSVC GET "/notification_outbox?select=id,status"
c "P10 svc POST outbox (backend enqueue path)" $TSVC POST /notification_outbox "{\"user_id\":\"$A\",\"status\":\"queued\",\"destination_chat_id\":\"svc-chat\",\"idempotency_key\":\"svc-1\"}"
c "P11 svc PATCH delivery_failure_events (backend update path)" $TSVC PATCH "/delivery_failure_events?id=eq.eeeeeeee-0000-0000-0000-0000000000a1" '{"processing_status":"queued"}'
c "P12 svc RPC claim_notification_outbox (worker path)" $TSVC POST /rpc/claim_notification_outbox '{"p_worker_id":"cccccccc-0000-0000-0000-00000000000c","p_limit":1,"p_lease_timeout":"1 minute"}'
c "P13 svc RPC schedule_delivery_failure_retry named args" $TSVC POST /rpc/schedule_delivery_failure_retry '{"p_event_id":"eeeeeeee-0000-0000-0000-0000000000a1","p_worker_id":"cccccccc-0000-0000-0000-00000000000c","p_error":"x","p_next_attempt_at":"2030-01-01T00:00:00Z","p_max_attempts":5}'
c "P14 TRUNCATE verb via API (service_role token)" $TSVC TRUNCATE /notification_outbox
c "P15 auth A unfiltered DELETE outbox" $TA DELETE /notification_outbox
