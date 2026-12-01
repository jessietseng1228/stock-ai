-- Apply before enabling v21.4.1 official scans on this database.
-- Keep the existing table, RLS policies and historical snapshots.
create or replace function public.replace_market_top5_snapshot(
  p_scan_date date,
  p_rows jsonb,
  p_force boolean default false
) returns jsonb
language plpgsql
security invoker
set search_path = ''
as $$
declare
  saved integer;
begin
  if p_scan_date is null or p_rows is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception 'Invalid Top5 snapshot payload';
  end if;

  perform pg_advisory_xact_lock(2141, p_scan_date - date '2000-01-01');
  if not coalesce(p_force, false) and exists (
    select 1 from public.market_top5_results where scan_date = p_scan_date
  ) then
    return jsonb_build_object('applied', false, 'saved_count', 0);
  end if;

  delete from public.market_top5_results where scan_date = p_scan_date;
  if jsonb_array_length(p_rows) = 0 then
    insert into public.market_top5_results (scan_date, rank, symbol, name, score, stars, trend,
      price, change_pct, five_pct, support, resistance, stop_loss, turnover)
    values (p_scan_date, 0, '__EMPTY__', 'NO_ELIGIBLE_RESULT', 0, '', 'V20PLAN:{}',
      0, 0, 0, 0, 0, 0, 0);
    saved := 0;
  else
    insert into public.market_top5_results (scan_date, rank, symbol, name, score, stars, trend,
      price, change_pct, five_pct, support, resistance, stop_loss, turnover, reasons)
    select p_scan_date, entry.rank, entry.symbol, entry.name, entry.score, entry.stars, entry.trend,
      entry.price, entry.change_pct, entry.five_pct, entry.support, entry.resistance,
      entry.stop_loss, entry.turnover, entry.reasons
    from jsonb_populate_recordset(null::public.market_top5_results, p_rows) as entry;
    get diagnostics saved = row_count;
  end if;
  return jsonb_build_object('applied', true, 'saved_count', saved);
end;
$$;

revoke execute on function public.replace_market_top5_snapshot(date, jsonb, boolean) from public, anon, authenticated;
grant execute on function public.replace_market_top5_snapshot(date, jsonb, boolean)
  to service_role;
