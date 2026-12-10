-- Read-only M2 catalog snapshot; the Python harness compares these properties
-- against the approved M2 contract after applying the migration.
SELECT json_build_object(
  'functions', json_build_object(
    'internal_owner', (SELECT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
      WHERE p.oid = 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)'::regprocedure),
    'internal_security_definer', (SELECT p.prosecdef FROM pg_proc p
      WHERE p.oid = 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)'::regprocedure),
    'internal_config', (SELECT p.proconfig FROM pg_proc p
      WHERE p.oid = 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)'::regprocedure),
    'rpc_owner', (SELECT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
      WHERE p.oid = 'public.provision_neutral_profile(uuid)'::regprocedure),
    'rpc_security_definer', (SELECT p.prosecdef FROM pg_proc p
      WHERE p.oid = 'public.provision_neutral_profile(uuid)'::regprocedure),
    'rpc_config', (SELECT p.proconfig FROM pg_proc p
      WHERE p.oid = 'public.provision_neutral_profile(uuid)'::regprocedure),
    'trigger_owner', (SELECT r.rolname FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner
      WHERE p.oid = 'public.handle_new_user()'::regprocedure),
    'trigger_security_definer', (SELECT p.prosecdef FROM pg_proc p
      WHERE p.oid = 'public.handle_new_user()'::regprocedure),
    'trigger_config', (SELECT p.proconfig FROM pg_proc p
      WHERE p.oid = 'public.handle_new_user()'::regprocedure),
    'trigger_source', (SELECT pg_get_functiondef('public.handle_new_user()'::regprocedure))
  ),
  'execute', json_build_object(
    'rpc', json_build_object(
      'anon', has_function_privilege('anon', 'public.provision_neutral_profile(uuid)', 'EXECUTE'),
      'authenticated', has_function_privilege('authenticated', 'public.provision_neutral_profile(uuid)', 'EXECUTE'),
      'service_role', has_function_privilege('service_role', 'public.provision_neutral_profile(uuid)', 'EXECUTE')
    ),
    'internal', json_build_object(
      'anon', has_function_privilege('anon', 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)', 'EXECUTE'),
      'authenticated', has_function_privilege('authenticated', 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)', 'EXECUTE'),
      'service_role', has_function_privilege('service_role', 'public.provision_neutral_profile_internal(uuid,text,jsonb,timestamp with time zone)', 'EXECUTE')
    ),
    'trigger', json_build_object(
      'anon', has_function_privilege('anon', 'public.handle_new_user()', 'EXECUTE'),
      'authenticated', has_function_privilege('authenticated', 'public.handle_new_user()', 'EXECUTE'),
      'service_role', has_function_privilege('service_role', 'public.handle_new_user()', 'EXECUTE')
    )
  ),
  'profiles', json_build_object(
    'tier_default', (SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d
      WHERE d.adrelid = 'public.profiles'::regclass AND d.adnum = (SELECT attnum FROM pg_attribute WHERE attrelid = 'public.profiles'::regclass AND attname = 'tier')),
    'subscription_status_default', (SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d
      WHERE d.adrelid = 'public.profiles'::regclass AND d.adnum = (SELECT attnum FROM pg_attribute WHERE attrelid = 'public.profiles'::regclass AND attname = 'subscription_status')),
    'api_key_default', (SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d
      WHERE d.adrelid = 'public.profiles'::regclass AND d.adnum = (SELECT attnum FROM pg_attribute WHERE attrelid = 'public.profiles'::regclass AND attname = 'api_key'))
  )
);
