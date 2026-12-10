-- Template consumed by the T3 harness in two real psql sessions released by a
-- barrier. The caller substitutes the same auth user id in both sessions.
SELECT out_outcome
  FROM public.provision_neutral_profile('__PR_SEC_01_USER_ID__'::uuid);
