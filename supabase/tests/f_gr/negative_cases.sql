-- Deliberately unsafe fixture mutations. Invoke one named psql flag at a time.
-- Every test database is disposable; no statement reaches a real database.
\if :{?column}
REVOKE ALL ON public.notification_outbox FROM anon;
GRANT SELECT (id,status) ON public.notification_outbox TO anon;
\endif
\if :{?missing_insert}
REVOKE INSERT ON public.delivery_failure_events FROM service_role;
\endif
\if :{?missing_update}
REVOKE UPDATE ON public.notification_outbox FROM service_role;
\endif
\if :{?missing_select}
REVOKE SELECT ON public.notification_outbox FROM service_role;
\endif
\if :{?maintain}
GRANT MAINTAIN ON public.notification_outbox TO anon;
\endif
\if :{?maintain_probe}
REVOKE ALL ON public.notification_outbox, public.delivery_failure_events FROM anon, authenticated;
GRANT MAINTAIN ON public.delivery_failure_events TO authenticated;
\endif
