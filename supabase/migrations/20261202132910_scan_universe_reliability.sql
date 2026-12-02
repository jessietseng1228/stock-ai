-- Apply after v21.4.1. Existing snapshots and AI history are independent.
begin;

create table if not exists public.top5_universe_cache (
  trade_date date primary key,
  captured_at timestamptz not null default now(),
  complete boolean not null check (complete),
  sources jsonb not null check (jsonb_typeof(sources) = 'object'),
  candidates jsonb not null check (
    jsonb_typeof(candidates) = 'array' and jsonb_array_length(candidates) between 1 and 300
  )
);

create table if not exists public.top5_scan_runs (
  run_id uuid primary key,
  scan_date date not null,
  force boolean not null,
  status text not null default 'running' check (status in (
    'running', 'published', 'zero_eligible', 'already_locked',
    'insufficient_data', 'write_failed', 'failed'
  )),
  started_at timestamptz not null default clock_timestamp(),
  finished_at timestamptz,
  expected_trade_date date,
  elapsed_ms integer check (elapsed_ms >= 0),
  reason text,
  sources jsonb not null default '{}'::jsonb,
  check ((status = 'running') = (finished_at is null))
);

create index if not exists top5_scan_runs_date_started
  on public.top5_scan_runs (scan_date, started_at desc, run_id desc);
create unique index if not exists top5_scan_runs_active_date
  on public.top5_scan_runs (scan_date) where status = 'running';

alter table public.top5_scan_runs enable row level security;
alter table public.top5_universe_cache enable row level security;
revoke all on public.top5_scan_runs, public.top5_universe_cache
  from public, anon, authenticated, service_role;
grant select, insert, update on public.top5_scan_runs, public.top5_universe_cache to service_role;

create or replace function public.start_top5_scan_run(p_run_id uuid, p_scan_date date, p_force boolean)
returns jsonb
language plpgsql security invoker set search_path = ''
as $$
declare
  existing public.top5_scan_runs%rowtype;
begin
  perform pg_advisory_xact_lock(2142, p_scan_date - date '2000-01-01');

  update public.top5_scan_runs
  set status = 'failed', finished_at = clock_timestamp(),
      elapsed_ms = (extract(epoch from (clock_timestamp() - started_at)) * 1000)::integer,
      reason = 'lease_expired'
  where scan_date = p_scan_date and status = 'running'
    and started_at <= clock_timestamp() - interval '5 minutes';

  select * into existing from public.top5_scan_runs where run_id = p_run_id;
  if found then
    if existing.scan_date <> p_scan_date or existing.force <> p_force then
      return jsonb_build_object('started', false, 'status', 'idempotency_conflict');
    end if;
    return jsonb_build_object('started', false, 'run_id', existing.run_id, 'status', existing.status);
  end if;

  select * into existing from public.top5_scan_runs where scan_date = p_scan_date and status = 'running';
  if found then
    return jsonb_build_object('started', false, 'run_id', existing.run_id, 'status', 'running');
  end if;

  insert into public.top5_scan_runs (run_id, scan_date, force) values (p_run_id, p_scan_date, p_force)
    on conflict (run_id) do nothing;
  if not found then
    return jsonb_build_object('started', false, 'status', 'idempotency_conflict');
  end if;
  return jsonb_build_object('started', true, 'run_id', p_run_id, 'status', 'running');
end;
$$;

revoke execute on function public.start_top5_scan_run(uuid, date, boolean) from public, anon, authenticated;
grant execute on function public.start_top5_scan_run(uuid, date, boolean) to service_role;
notify pgrst, 'reload schema';
commit;
