
-- 10. admin_stats RPC: aggregates only (no user content), service_role.
create or replace function public.get_admin_stats()
returns jsonb
language plpgsql
security definer
set search_path = public, storage
as $$
declare
  v_users bigint;
  v_jobs jsonb;
  v_failures jsonb;
  v_storage_bytes bigint;
  v_user_storage jsonb;
begin
  select count(*) into v_users from public.profiles;

  select coalesce(jsonb_object_agg(status, cnt), '{}'::jsonb)
  into v_jobs
  from (
    select status, count(*) as cnt
    from public.jobs
    group by status
  ) j;

  select coalesce(jsonb_agg(row_to_json(f)), '[]'::jsonb)
  into v_failures
  from (
    select id, type, status, created_at, finished_at
    from public.jobs
    where status in ('failed', 'interrupted')
    order by created_at desc
    limit 20
  ) f;

  select coalesce(
    sum(coalesce((metadata ->> 'size')::bigint, 0)), 0
  )
  into v_storage_bytes
  from storage.objects
  where bucket_id in ('reels', 'uploads', 'work');

  select coalesce(jsonb_agg(row_to_json(u)), '[]'::jsonb)
  into v_user_storage
  from (
    select
      split_part(name, '/', 1) as owner_prefix,
      sum(coalesce((metadata ->> 'size')::bigint, 0)) as bytes
    from storage.objects
    where bucket_id in ('reels', 'uploads', 'work')
    group by split_part(name, '/', 1)
    order by bytes desc
    limit 20
  ) u;

  return jsonb_build_object(
    'user_count', v_users,
    'jobs_by_status', v_jobs,
    'recent_failures', v_failures,
    'total_storage_bytes', v_storage_bytes,
    'top_storage_owners', v_user_storage
  );
end;
$$;

revoke all on function public.get_admin_stats()
  from public, anon, authenticated;
grant execute on function public.get_admin_stats() to service_role;

-- 11. Helper: get total storage bytes (for 900 MB pause) and per-user.
create or replace function public.get_storage_usage(
  p_user_id uuid default null
)
returns bigint
language plpgsql
security definer
set search_path = public, storage
as $$
declare
  v_bytes bigint;
begin
  if p_user_id is null then
    select coalesce(
      sum(coalesce((metadata ->> 'size')::bigint, 0)), 0
    )
    into v_bytes
    from storage.objects
    where bucket_id in ('reels', 'uploads', 'work');
  else
    select coalesce(
      sum(coalesce((metadata ->> 'size')::bigint, 0)), 0
    )
    into v_bytes
    from storage.objects
    where bucket_id in ('reels', 'uploads', 'work')
      and name like (p_user_id::text || '/%');
  end if;
  return v_bytes;
end;
$$;

revoke all on function public.get_storage_usage(uuid)
  from public, anon, authenticated;
grant execute on function public.get_storage_usage(uuid)
  to service_role;
