-- Test database only. Run after the v21.4.2 migration.
begin;
do $$
begin
  assert not has_table_privilege('anon', 'public.top5_scan_runs', 'select');
  assert not has_table_privilege('authenticated', 'public.top5_universe_cache', 'insert');
  assert not has_function_privilege('anon', 'public.start_top5_scan_run(uuid,date,boolean)', 'execute');
  assert not has_function_privilege('authenticated', 'public.start_top5_scan_run(uuid,date,boolean)', 'execute');
end;
$$;

set local role service_role;
do $$
declare
  scan_day constant date := '2099-12-02';
  first_id constant uuid := 'ce741ee6-2b16-450f-8826-7d3b9bba28d1';
  second_id constant uuid := '52ada59f-d8a8-4f9b-85ac-d9f8fb927c25';
  third_id constant uuid := '14366e4c-da79-4c27-b49b-1eecc649e7b8';
begin
  insert into public.top5_universe_cache(trade_date, complete, sources, candidates)
    values (scan_day, true, '{"twse":"2099-12-02","tpex":"2099-12-02"}', '[{"symbol":"TEST"}]');
  assert (select complete from public.top5_universe_cache where trade_date = scan_day);
  assert (public.start_top5_scan_run(first_id, scan_day, false)->>'started')::boolean;
  assert not (public.start_top5_scan_run(first_id, scan_day, false)->>'started')::boolean;
  assert public.start_top5_scan_run(first_id, scan_day, true)->>'status' = 'idempotency_conflict';
  assert public.start_top5_scan_run(second_id, scan_day, false)->>'run_id' = first_id::text;

  update public.top5_scan_runs set status = 'write_failed', finished_at = clock_timestamp()
  where run_id = first_id and status = 'running';
  assert public.start_top5_scan_run(first_id, scan_day, false)->>'status' = 'write_failed';
  assert (public.start_top5_scan_run(second_id, scan_day, true)->>'started')::boolean;
  update public.top5_scan_runs set started_at = clock_timestamp() - interval '6 minutes'
  where run_id = second_id;
  assert (public.start_top5_scan_run(third_id, scan_day, false)->>'started')::boolean;
  assert (select reason from public.top5_scan_runs where run_id = second_id) = 'lease_expired';
  assert (select count(*) from public.top5_scan_runs where scan_date = scan_day and status = 'running') = 1;
end;
$$;
rollback;
