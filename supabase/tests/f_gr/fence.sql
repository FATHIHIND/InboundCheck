begin;
set local role service_role;
select 'R|F1 worker claims A1 rows='||count(*) from public.claim_notification_outbox('cccccccc-0000-0000-0000-00000000000c',1,interval '1 minute');
select 'R|F2 dispatch intent recorded='||public.record_notification_outbox_dispatch_intent('bbbbbbbb-0000-0000-0000-0000000000a1','cccccccc-0000-0000-0000-00000000000c');
reset role;
select set_config('request.jwt.claim.sub','aaaaaaaa-0000-0000-0000-00000000000a',true);
select set_config('request.jwt.claims','{"sub":"aaaaaaaa-0000-0000-0000-00000000000a","role":"authenticated"}',true);
set local role authenticated;
do $$ declare n int; begin
 update public.notification_outbox set dispatch_started_at=NULL, lease_until=now()-interval '1 second' where id='bbbbbbbb-0000-0000-0000-0000000000a1'; get diagnostics n = row_count;
 raise notice 'R|F3 tenant cleared fence: rows=%', n;
exception when others then raise notice 'R|F3 tenant clear fence DENIED %', sqlstate; end $$;
reset role;
set local role service_role;
select 'R|F4 second worker re-claims A1 (duplicate send) = '||(count(*) filter (where id='bbbbbbbb-0000-0000-0000-0000000000a1')>0) from public.claim_notification_outbox('dddddddd-0000-0000-0000-00000000000d',5,interval '1 minute');
rollback;
