ALTER TABLE public.notification_outbox
  ADD COLUMN IF NOT EXISTS notification_type text NOT NULL DEFAULT 'incident_alert',
  ADD COLUMN IF NOT EXISTS order_id text, ADD COLUMN IF NOT EXISTS domain_name text, ADD COLUMN IF NOT EXISTS store_name text,
  ADD COLUMN IF NOT EXISTS trigger_reason text, ADD COLUMN IF NOT EXISTS destination_chat_id text,
  ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE public.failover_logs ADD COLUMN IF NOT EXISTS outbox_id uuid;
DO $$ DECLARE r record; BEGIN
 FOR r IN SELECT polname, polrelid::regclass AS t FROM pg_policy WHERE polrelid IN ('public.notification_outbox'::regclass,'public.delivery_failure_events'::regclass) LOOP
  EXECUTE format('DROP POLICY %I ON %s', r.polname, r.t); END LOOP; END $$;
ALTER TABLE public.notification_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.delivery_failure_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY "Users access own notification outbox" ON public.notification_outbox FOR ALL TO public USING (auth.uid()=user_id) WITH CHECK (auth.uid()=user_id);
CREATE POLICY "Users access own delivery failure events" ON public.delivery_failure_events FOR ALL TO public USING (auth.uid()=user_id) WITH CHECK (auth.uid()=user_id);
DROP FUNCTION IF EXISTS public.mark_delivery_failure_event_processed(uuid,uuid,text,text); DROP FUNCTION IF EXISTS public.mark_delivery_failure_event_failed(uuid,uuid,text); DROP FUNCTION IF EXISTS public.record_delivery_failure_dispatch_intent(uuid,uuid);
-- Synthetic prod-like function layer (bodies copied from production catalog read; no data).
ALTER TABLE public.delivery_failure_events DROP COLUMN IF EXISTS last_retry_at;
DROP FUNCTION IF EXISTS public.schedule_delivery_failure_retry(uuid,uuid,text,timestamptz,integer);
CREATE OR REPLACE FUNCTION public.schedule_delivery_failure_retry(p_event_id uuid,p_worker_id uuid,p_next_attempt_at timestamptz,p_error text,p_max_attempts integer) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_updated INTEGER; v_attempts INTEGER;
BEGIN
  SELECT COALESCE(dispatch_attempt_count, 0) INTO v_attempts FROM public.delivery_failure_events WHERE id = p_event_id AND claimed_by = p_worker_id;
  IF NOT FOUND THEN RETURN FALSE; END IF;
  IF v_attempts >= p_max_attempts THEN
    UPDATE public.delivery_failure_events SET processing_status='dead_letter', processed_at=NOW(), processing_error='DEAD_LETTER: '||COALESCE(p_error,'Max retry attempts exhausted'), claimed_by=NULL, claimed_at=NULL, lease_until=NULL WHERE id=p_event_id AND claimed_by=p_worker_id;
  ELSE
    UPDATE public.delivery_failure_events SET processing_status='queued', next_attempt_at=p_next_attempt_at, processing_error=p_error, claimed_by=NULL, claimed_at=NULL, lease_until=NULL WHERE id=p_event_id AND claimed_by=p_worker_id;
  END IF;
  GET DIAGNOSTICS v_updated = ROW_COUNT; RETURN v_updated > 0;
END; $$;
CREATE OR REPLACE FUNCTION public.mark_delivery_failure_event_failed(p_event_id uuid,p_worker_id uuid,p_error text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_updated INTEGER;
BEGIN
  UPDATE public.delivery_failure_events SET processing_status='failed', processed_at=NOW(), processing_error=p_error WHERE id=p_event_id AND (claimed_by=p_worker_id OR claimed_by IS NULL);
  GET DIAGNOSTICS v_updated = ROW_COUNT; RETURN v_updated > 0;
END; $$;
CREATE OR REPLACE FUNCTION public.mark_delivery_failure_event_processed(p_event_id uuid,p_worker_id uuid,p_outcome text,p_reason text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_updated INTEGER;
BEGIN
  UPDATE public.delivery_failure_events SET processing_status=p_outcome, processed_at=NOW(), processing_error=p_reason WHERE id=p_event_id AND (claimed_by=p_worker_id OR claimed_by IS NULL);
  GET DIAGNOSTICS v_updated = ROW_COUNT; RETURN v_updated > 0;
END; $$;
CREATE OR REPLACE FUNCTION public.record_delivery_failure_dispatch_intent(p_event_id uuid,p_worker_id uuid) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_updated INTEGER;
BEGIN
  UPDATE public.delivery_failure_events SET processing_status='dispatching', dispatch_intent_at=NOW(), dispatch_attempt_count=COALESCE(dispatch_attempt_count,0)+1
  WHERE id=p_event_id AND claimed_by=p_worker_id AND processing_status='queued' AND (lease_until IS NULL OR lease_until > NOW());
  GET DIAGNOSTICS v_updated = ROW_COUNT; RETURN v_updated > 0;
END; $$;
CREATE OR REPLACE FUNCTION public.mark_delivery_failure_dead_letter(p_event_id uuid,p_worker_id uuid,p_error text) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_updated INTEGER;
BEGIN
  UPDATE public.delivery_failure_events SET processing_status='dead_letter', processed_at=NOW(), processing_error='DEAD_LETTER: '||COALESCE(p_error,'Permanent dispatch failure'), claimed_by=NULL, claimed_at=NULL, lease_until=NULL
  WHERE id=p_event_id AND claimed_by=p_worker_id AND processing_status IN ('dispatching','queued');
  GET DIAGNOSTICS v_updated = ROW_COUNT; RETURN v_updated > 0;
END; $$;
CREATE OR REPLACE FUNCTION public.quarantine_expired_notification_outbox(p_limit integer) RETURNS TABLE(outbox_id uuid,user_id uuid,order_id text,resolution text) LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
DECLARE v_limit INTEGER;
BEGIN
  IF p_limit IS NULL OR p_limit <= 0 THEN RETURN; END IF;
  v_limit := LEAST(p_limit, 500);
  RETURN QUERY
  WITH candidates AS (SELECT id FROM public.notification_outbox WHERE status='dispatching' AND lease_until IS NOT NULL AND lease_until < NOW() ORDER BY lease_until ASC FOR UPDATE SKIP LOCKED LIMIT v_limit),
  classified AS (
    SELECT c.id AS cand_id, EXISTS (SELECT 1 FROM public.failover_logs fl WHERE (fl.outbox_id = o.id OR (fl.dispatch_payload IS NOT NULL AND fl.dispatch_payload->>'outbox_id' = o.id::text)) AND fl.user_id = o.user_id AND fl.fallback_channel='telegram' AND fl.status IN ('delivered','dispatched')) AS has_confirmed_log
    FROM candidates c JOIN public.notification_outbox o ON o.id = c.id),
  updated AS (
    UPDATE public.notification_outbox o SET status = CASE WHEN cl.has_confirmed_log THEN 'processed' ELSE 'quarantined' END, processed_at=NOW(), updated_at=NOW(),
      last_error = CASE WHEN cl.has_confirmed_log THEN 'Resolved on lease expiry via exact durable incident log correlation' ELSE 'AMBIGUOUS_EXTERNAL_DISPATCH: worker lease expired during dispatch without durable incident confirmation' END,
      claimed_by=NULL, lease_until=NULL
    FROM classified cl WHERE o.id = cl.cand_id
    RETURNING o.id AS outbox_id, o.user_id, o.order_id, CASE WHEN o.status='processed' THEN 'resolved_processed'::TEXT ELSE 'quarantined_ambiguous'::TEXT END AS resolution)
  SELECT u.outbox_id, u.user_id, u.order_id, u.resolution FROM updated u;
END; $$;
CREATE OR REPLACE FUNCTION public.claim_pending_notification_outbox(p_worker_id uuid,p_limit integer,p_lease_timeout interval) RETURNS SETOF public.notification_outbox LANGUAGE plpgsql SECURITY DEFINER SET search_path=public,pg_temp AS $$
BEGIN
  PERFORM public.quarantine_expired_notification_outbox(p_limit);
  RETURN QUERY
  WITH candidates AS (
    SELECT id FROM public.notification_outbox
    WHERE ((status='queued' AND next_attempt_at <= NOW()) OR (status='dispatching' AND lease_until IS NOT NULL AND lease_until < NOW()))
    ORDER BY created_at ASC FOR UPDATE SKIP LOCKED LIMIT p_limit)
  UPDATE public.notification_outbox o SET status='dispatching', claimed_by=p_worker_id, claimed_at=NOW(), lease_until=NOW()+p_lease_timeout, updated_at=NOW()
  FROM candidates WHERE o.id=candidates.id RETURNING o.*;
END; $$;
-- ACLs as production: only postgres + service_role
DO $$ DECLARE r record; BEGIN
 FOR r IN SELECT p.oid::regprocedure AS sig FROM pg_proc p WHERE p.pronamespace='public'::regnamespace AND p.proname IN ('schedule_delivery_failure_retry','mark_delivery_failure_event_failed','mark_delivery_failure_event_processed','record_delivery_failure_dispatch_intent','mark_delivery_failure_dead_letter','claim_pending_notification_outbox','quarantine_expired_notification_outbox') LOOP
  EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated', r.sig);
  EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO postgres, service_role', r.sig);
 END LOOP; END $$;
-- Table grants as production catalog showed (anon/authenticated: all 7 privileges)
GRANT ALL ON public.notification_outbox, public.delivery_failure_events TO anon, authenticated, service_role;

ALTER TABLE public.delivery_failure_events DROP CONSTRAINT IF EXISTS delivery_failure_events_processing_status_check;
ALTER TABLE public.delivery_failure_events ADD CONSTRAINT delivery_failure_events_processing_status_check CHECK (processing_status = ANY (ARRAY['received','ignored','queued','dispatching','quarantined','processed','failed','dead_letter']));
ALTER TABLE public.notification_outbox DROP CONSTRAINT IF EXISTS notification_outbox_status_check;
ALTER TABLE public.notification_outbox ADD CONSTRAINT notification_outbox_status_check CHECK (status = ANY (ARRAY['queued','dispatching','processed','failed','dead_letter','quarantined']));
