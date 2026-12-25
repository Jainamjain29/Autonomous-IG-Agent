-- 0003_publish.sql: social accounts, OAuth state, publications,
-- insights metrics, daily quota events, profile consents, admin stats.
-- Idempotent (safe to run twice). Lines kept under 90 characters.

-- 1. jobs: allow 'publish' job type and add payload jsonb
alter table public.jobs
  add column if not exists payload jsonb not null default '{}'::jsonb;

do $$
declare
  c_rec record;
begin
  for c_rec in
    select c.conname
    from pg_constraint c
    join pg_class t on t.oid = c.conrelid
    join pg_namespace n on n.oid = t.relnamespace
    where n.nspname = 'public'
      and t.relname = 'jobs'
      and c.contype = 'c'
      and pg_get_constraintdef(c.oid) ~* 'make_reel'
  loop
    execute format(
      'alter table public.jobs drop constraint %I',
      c_rec.conname
    );
  end loop;
end $$;

alter table public.jobs
  add constraint jobs_type_check
  check (type in ('make_reel', 'publish', 'cleanup'));

-- 2. social_accounts: one row per (user_id, platform).
-- Encrypted tokens readable by service_role only.
create table if not exists public.social_accounts (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  platform text not null check (platform in ('instagram', 'youtube')),
  external_id text not null default '',
  username text not null default '',
  access_token_ciphertext text not null default '',
  refresh_token_ciphertext text not null default '',
  token_expires_at timestamptz,
  token_refreshed_at timestamptz,
  scopes text[] not null default array[]::text[],
  status text not null default 'connected' check (
    status in ('connected', 'reconnect_needed', 'disconnected')
  ),
  privacy_default text not null default 'private' check (
    privacy_default in ('private', 'unlisted', 'public')
  ),
  last_error text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, platform)
);

create index if not exists social_accounts_user_idx
  on public.social_accounts (user_id);

alter table public.social_accounts enable row level security;

revoke all on public.social_accounts from anon, authenticated;
grant select (
  id, user_id, platform, external_id, username,
  token_expires_at, token_refreshed_at, scopes,
  status, privacy_default, last_error, created_at, updated_at
) on public.social_accounts to authenticated;
grant all on public.social_accounts to service_role;

drop policy if exists "social_accounts_select_own"
  on public.social_accounts;
create policy "social_accounts_select_own"
  on public.social_accounts
  for select
  to authenticated
  using (auth.uid() = user_id);

-- 3. oauth_states: random, single-use, 10-min expiry, service_role only.
create table if not exists public.oauth_states (
  state_hash text primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  platform text not null check (platform in ('instagram', 'youtube')),
  code_verifier text not null default '',
  redirect_path text not null default '/accounts',
  expires_at timestamptz not null,
  used_at timestamptz,
  created_at timestamptz not null default now()
);

create index if not exists oauth_states_expires_idx
  on public.oauth_states (expires_at);

alter table public.oauth_states enable row level security;
revoke all on public.oauth_states from anon, authenticated;
grant all on public.oauth_states to service_role;

create or replace function public.consume_oauth_state(
  p_state_hash text,
  p_platform text
)
returns table (
  user_id uuid,
  code_verifier text,
  redirect_path text
)
language plpgsql
security definer
set search_path = public
as $$
begin
  return query
  update public.oauth_states s
  set used_at = now()
  where s.state_hash = p_state_hash
    and s.platform = p_platform
    and s.used_at is null
    and s.expires_at > now()
  returning s.user_id, s.code_verifier, s.redirect_path;
end;
$$;

revoke all on function public.consume_oauth_state(text, text)
  from public, anon, authenticated;
grant execute on function public.consume_oauth_state(text, text)
  to service_role;

-- 4. publications: unique (run_id, platform) prevents double publish.
create table if not exists public.publications (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references public.runs (id) on delete cascade,
  user_id uuid not null references auth.users (id) on delete cascade,
  platform text not null check (platform in ('instagram', 'youtube')),
  status text not null default 'pending' check (
    status in ('pending', 'publishing', 'published', 'failed', 'unknown')
  ),
  external_post_id text not null default '',
  permalink text not null default '',
  privacy text not null default 'private',
  error_message text not null default '',
  attempt_count int not null default 0,
  published_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (run_id, platform)
);

create index if not exists publications_user_idx
  on public.publications (user_id, created_at desc);

alter table public.publications enable row level security;
revoke all on public.publications from anon, authenticated;
grant select on public.publications to authenticated;
grant all on public.publications to service_role;

drop policy if exists "publications_select_own" on public.publications;
create policy "publications_select_own"
  on public.publications
  for select
  to authenticated
  using (auth.uid() = user_id);

-- 5. post_metrics: missing values are NULL, never 0.
create table if not exists public.post_metrics (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  publication_id uuid references public.publications (id)
    on delete set null,
  run_id uuid references public.runs (id) on delete set null,
  platform text not null check (platform in ('instagram', 'youtube')),
  external_post_id text not null,
  caption text not null default '',
  permalink text not null default '',
  posted_at timestamptz,
  views bigint,
  likes bigint,
  comments bigint,
  shares bigint,
  saves bigint,
  reach bigint,
  fetched_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, platform, external_post_id)
);

create index if not exists post_metrics_user_idx
  on public.post_metrics (user_id, posted_at desc);

alter table public.post_metrics enable row level security;
revoke all on public.post_metrics from anon, authenticated;
grant select on public.post_metrics to authenticated;
grant all on public.post_metrics to service_role;

drop policy if exists "post_metrics_select_own" on public.post_metrics;
create policy "post_metrics_select_own"
  on public.post_metrics
  for select
  to authenticated
  using (auth.uid() = user_id);

-- 6. account_metrics_daily: missing values are NULL, never 0.
create table if not exists public.account_metrics_daily (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  platform text not null check (platform in ('instagram', 'youtube')),
  metric_date date not null,
  followers_count bigint,
  reach bigint,
  views bigint,
  profile_views bigint,
  fetched_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, platform, metric_date)
);

create index if not exists account_metrics_user_idx
  on public.account_metrics_daily (user_id, metric_date desc);

alter table public.account_metrics_daily enable row level security;
revoke all on public.account_metrics_daily from anon, authenticated;
grant select on public.account_metrics_daily to authenticated;
grant all on public.account_metrics_daily to service_role;

drop policy if exists "account_metrics_select_own"
  on public.account_metrics_daily;
create policy "account_metrics_select_own"
  on public.account_metrics_daily
  for select
  to authenticated
  using (auth.uid() = user_id);

-- 7. insight_suggestions: once-a-day AI explanation log per user.
create table if not exists public.insight_suggestions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  summary text not null default '',
  suggestions jsonb not null default '[]'::jsonb,
  metrics_snapshot jsonb not null default '{}'::jsonb,
  model_used text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists insight_suggestions_user_idx
  on public.insight_suggestions (user_id, created_at desc);

alter table public.insight_suggestions enable row level security;
revoke all on public.insight_suggestions from anon, authenticated;
grant select on public.insight_suggestions to authenticated;
grant all on public.insight_suggestions to service_role;

drop policy if exists "insight_suggestions_select_own"
  on public.insight_suggestions;
create policy "insight_suggestions_select_own"
  on public.insight_suggestions
  for select
  to authenticated
  using (auth.uid() = user_id);

-- 8. profiles: record signup consent (terms, 18+, region).
alter table public.profiles
  add column if not exists terms_accepted_at timestamptz,
  add column if not exists age_confirmed boolean not null default false,
  add column if not exists region_confirmed boolean
    not null default false;

create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
declare
  v_meta jsonb := coalesce(new.raw_user_meta_data, '{}'::jsonb);
  v_terms boolean := coalesce(
    (v_meta ->> 'terms_accepted')::boolean, false
  );
begin
  insert into public.profiles (
    id, display_name, terms_accepted_at, age_confirmed, region_confirmed
  )
  values (
    new.id,
    coalesce(v_meta ->> 'display_name', split_part(new.email, '@', 1)),
    case when v_terms then now() else null end,
    coalesce((v_meta ->> 'age_confirmed')::boolean, false),
    coalesce((v_meta ->> 'region_confirmed')::boolean, false)
  )
  on conflict (id) do nothing;
  return new;
end;
$$;

-- 9. quota_events: cancelling/deleting never bypasses daily limits.
create table if not exists public.quota_events (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null,
  kind text not null check (
    kind in ('reel_created', 'publish_started')
  ),
  ref_id text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists quota_events_user_kind_idx
  on public.quota_events (user_id, kind, created_at desc);

alter table public.quota_events enable row level security;
revoke all on public.quota_events from anon, authenticated;
grant select on public.quota_events to authenticated;
grant all on public.quota_events to service_role;

drop policy if exists "quota_events_select_own" on public.quota_events;
create policy "quota_events_select_own"
  on public.quota_events
  for select
  to authenticated
  using (auth.uid() = user_id);

-- Enforce max 20 characters per user on insert.
create or replace function public.enforce_character_limit()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
declare
  v_count int;
begin
  select count(*) into v_count
  from public.characters
  where user_id = new.user_id;
  if v_count >= 20 then
    raise exception 'Character limit reached (max 20 per account).'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;

drop trigger if exists trg_characters_limit on public.characters;
create trigger trg_characters_limit
  before insert on public.characters
  for each row
  execute function public.enforce_character_limit();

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
