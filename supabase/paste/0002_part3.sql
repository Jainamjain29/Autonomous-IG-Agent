-- ---------------------------------------------------------------------------
-- 6. jobs (background queue with atomic claim & stale recovery)
-- ---------------------------------------------------------------------------

create table if not exists public.jobs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  run_id uuid not null references public.runs (id) on delete cascade,
  type text not null check (type in ('make_reel', 'cleanup')),
  status text not null default 'queued' check (
    status in (
      'queued',
      'running',
      'succeeded',
      'failed',
      'cancelled',
      'interrupted',
      'waiting_for_quota'
    )
  ),
  attempts int not null default 0,
  max_attempts int not null default 3,
  heartbeat_at timestamptz,
  started_at timestamptz,
  finished_at timestamptz,
  error text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create unique index if not exists idx_jobs_one_active_per_run
  on public.jobs (run_id)
  where status in ('queued', 'running');

create unique index if not exists idx_jobs_one_active_per_user
  on public.jobs (user_id)
  where status in ('queued', 'running');

drop trigger if exists trg_jobs_immutable_user on public.jobs;
create trigger trg_jobs_immutable_user
  before update on public.jobs
  for each row execute function public.enforce_immutable_user_id();

drop trigger if exists trg_jobs_updated_at on public.jobs;
create trigger trg_jobs_updated_at
  before update on public.jobs
  for each row execute function public.set_updated_at();

alter table public.jobs enable row level security;

revoke all on table public.jobs from anon, authenticated;
grant select on table public.jobs to authenticated;
grant all on table public.jobs to service_role;

drop policy if exists "jobs_select_own" on public.jobs;
create policy "jobs_select_own"
  on public.jobs
  for select
  to authenticated
  using (auth.uid() = user_id);

-- Security invoker: only service_role has execute + table DML grants.
create or replace function public.claim_job(p_job_id uuid default null)
returns setof public.jobs
language plpgsql
set search_path = public
as $$
declare
  v_job_id uuid;
begin
  select j.id
  into v_job_id
  from public.jobs j
  where j.status = 'queued'
    and j.attempts < j.max_attempts
    and j.created_at >= now() - interval '15 minutes'
    and (p_job_id is null or j.id = p_job_id)
  order by j.created_at asc
  limit 1
  for update skip locked;

  if v_job_id is null then
    return;
  end if;

  return query
  update public.jobs
  set
    status = 'running',
    attempts = attempts + 1,
    started_at = coalesce(started_at, now()),
    heartbeat_at = now(),
    updated_at = now()
  where id = v_job_id
  returning *;
end;
$$;

revoke execute on function public.claim_job(uuid)
  from public, anon, authenticated;
grant execute on function public.claim_job(uuid)
  to service_role;

drop function if exists public.mark_stale_jobs(int);

-- Security invoker so enforce_run_update_rules() sees service_role.
create or replace function public.mark_stale_jobs(
  p_minutes int default 10,
  p_queued_minutes int default 15
)
returns int
language plpgsql
set search_path = public
as $$
declare
  v_count int;
begin
  with stale as (
    update public.jobs j
    set
      status = 'interrupted',
      finished_at = now(),
      updated_at = now(),
      error = case
        when j.error <> '' then j.error
        when j.status = 'queued' then 'Job stayed queued too long.'
        else 'Job stopped sending heartbeats.'
      end
    where (
      j.status = 'running'
      and coalesce(j.heartbeat_at, j.started_at, j.updated_at)
        < now() - make_interval(mins => greatest(p_minutes, 1))
    ) or (
      j.status = 'queued'
      and coalesce(j.created_at, j.updated_at)
        < now() - make_interval(mins => greatest(p_queued_minutes, 1))
    )
    returning j.run_id
  ),
  updated_runs as (
    update public.runs r
    set
      status = 'INTERRUPTED',
      error_message = case
        when r.error_message = '' then
          'The run was interrupted. Please try again.'
        else r.error_message
      end,
      updated_at = now()
    where r.id in (select run_id from stale)
      and r.status not in ('CANCELLED', 'APPROVED', 'PENDING_APPROVAL')
    returning r.id
  )
  select count(*)::int into v_count from stale;

  return v_count;
end;
$$;

revoke execute on function public.mark_stale_jobs(int, int)
  from public, anon, authenticated;
grant execute on function public.mark_stale_jobs(int, int)
  to service_role;

