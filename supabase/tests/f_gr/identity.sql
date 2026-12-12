create schema if not exists zz;
create or replace function zz.t(p_name text, p_role text, p_uid uuid, p_stmt text, p_after text default null) returns void language plpgsql as $$
declare n bigint; a text;
begin
  begin
    perform set_config('request.jwt.claim.sub', coalesce(p_uid::text,''), true);
    perform set_config('request.jwt.claims', case when p_uid is null then '' else json_build_object('sub',p_uid,'role',p_role)::text end, true);
    execute 'set local role '||quote_ident(p_role);
    execute p_stmt; get diagnostics n = row_count;
    reset role;
    if p_after is not null then execute p_after into a; end if;
    raise notice 'R|%|ALLOWED rows=% %', p_name, n, coalesce('after='||a,'');
    raise exception 'rollback_marker';
  exception when others then
    if sqlerrm <> 'rollback_marker' then raise notice 'R|%|DENIED %', p_name, sqlstate; end if;
  end;
end $$;
insert into auth.users(id,email) values ('aaaaaaaa-0000-0000-0000-00000000000a','tenant-a@synthetic.invalid'),('aaaaaaaa-0000-0000-0000-00000000000b','tenant-b@synthetic.invalid') on conflict do nothing;
insert into public.profiles(id,email) values ('aaaaaaaa-0000-0000-0000-00000000000a','tenant-a@synthetic.invalid'),('aaaaaaaa-0000-0000-0000-00000000000b','tenant-b@synthetic.invalid') on conflict do nothing;
delete from public.notification_outbox;
delete from public.delivery_failure_events;
insert into public.notification_outbox(id,user_id,status,destination_chat_id,idempotency_key) values
 ('bbbbbbbb-0000-0000-0000-0000000000a1','aaaaaaaa-0000-0000-0000-00000000000a','queued','chat-a','ia1'),
 ('bbbbbbbb-0000-0000-0000-0000000000b1','aaaaaaaa-0000-0000-0000-00000000000b','queued','chat-b','ib1');
insert into public.delivery_failure_events(id,user_id,esp_provider,provider_event_id,event_type) values
 ('eeeeeeee-0000-0000-0000-0000000000a1','aaaaaaaa-0000-0000-0000-00000000000a','synthetic','pa1','bounce'),
 ('eeeeeeee-0000-0000-0000-0000000000b1','aaaaaaaa-0000-0000-0000-00000000000b','synthetic','pb1','bounce');

-- F-GR identity probes follow setup.
\set A '\'aaaaaaaa-0000-0000-0000-00000000000a\''
select zz.t('G01 auth A INSERT own outbox row (attacker destination)','authenticated',:A::uuid,$q$insert into public.notification_outbox(user_id,status,destination_chat_id,idempotency_key) values ('aaaaaaaa-0000-0000-0000-00000000000a','queued','attacker-chat','forged-1')$q$);
select zz.t('G02 auth A UPDATE own outbox status/lease/claimed_by/dispatch_started_at','authenticated',:A::uuid,$q$update public.notification_outbox set status='dispatching', claimed_by=gen_random_uuid(), lease_until=now()-interval '1 second', dispatch_started_at=NULL, destination_chat_id='attacker-chat' where id='bbbbbbbb-0000-0000-0000-0000000000a1'$q$);
select zz.t('G03 auth A UPDATE tenant B outbox row','authenticated',:A::uuid,$q$update public.notification_outbox set status='dead_letter' where id='bbbbbbbb-0000-0000-0000-0000000000b1'$q$);
select zz.t('G04 auth A INSERT outbox row for tenant B','authenticated',:A::uuid,$q$insert into public.notification_outbox(user_id,status,idempotency_key) values ('aaaaaaaa-0000-0000-0000-00000000000b','queued','x-b')$q$);
select zz.t('G05 auth A SELECT outbox (expect own row only)','authenticated',:A::uuid,$q$select * from public.notification_outbox$q$);
select zz.t('G06 auth A INSERT forged signature_verified delivery_failure_event','authenticated',:A::uuid,$q$insert into public.delivery_failure_events(user_id,esp_provider,provider_event_id,event_type,signature_verified,processing_status) values ('aaaaaaaa-0000-0000-0000-00000000000a','synthetic','forged-1','bounce',true,'queued')$q$);
select zz.t('G07 auth A UPDATE own event to processed/dead_letter','authenticated',:A::uuid,$q$update public.delivery_failure_events set processing_status='processed', claimed_by=NULL where id='eeeeeeee-0000-0000-0000-0000000000a1'$q$);
select zz.t('G08 auth A UPDATE tenant B event','authenticated',:A::uuid,$q$update public.delivery_failure_events set processing_status='failed' where id='eeeeeeee-0000-0000-0000-0000000000b1'$q$);
select zz.t('G09 anon SELECT outbox','anon',null,$q$select * from public.notification_outbox$q$);
select zz.t('G10 anon INSERT outbox','anon',null,$q$insert into public.notification_outbox(user_id,status,idempotency_key) values ('aaaaaaaa-0000-0000-0000-00000000000a','queued','anon-1')$q$);
select zz.t('G11 anon TRUNCATE outbox (rows left after)','anon',null,'truncate public.notification_outbox','select count(*) from public.notification_outbox');
select zz.t('G12 auth A TRUNCATE outbox (cross-tenant, rows left after)','authenticated',:A::uuid,'truncate public.notification_outbox','select count(*) from public.notification_outbox');
select zz.t('G13 auth A TRUNCATE delivery_failure_events (rows left after)','authenticated',:A::uuid,'truncate public.delivery_failure_events','select count(*) from public.delivery_failure_events');
select zz.t('G14 auth A DELETE outbox','authenticated',:A::uuid,'delete from public.notification_outbox');
select zz.t('G15 auth A EXECUTE claim_notification_outbox','authenticated',:A::uuid,$q$select * from public.claim_notification_outbox(gen_random_uuid(),5,interval '1 minute')$q$);
select zz.t('G16 anon EXECUTE claim_pending_notification_outbox (legacy)','anon',null,$q$select * from public.claim_pending_notification_outbox(gen_random_uuid(),5,interval '1 minute')$q$);
select zz.t('G17 service_role claim_notification_outbox','service_role',null,$q$select * from public.claim_notification_outbox(gen_random_uuid(),5,interval '1 minute')$q$);
select zz.t('G18 service_role SELECT outbox','service_role',null,$q$select * from public.notification_outbox$q$);
select 'R|G19 table privileges anon/auth outbox|'||(select string_agg(r||'='||(select string_agg(p,',') from unnest(array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','TRIGGER','REFERENCES']) p where has_table_privilege(r,'public.notification_outbox',p)), ' ; ') from unnest(array['anon','authenticated']) r);
