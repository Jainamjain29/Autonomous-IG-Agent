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
