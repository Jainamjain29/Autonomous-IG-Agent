-- StreamOvate Studio: Initial schema (idempotent / safe to run twice)
-- Paste into the Supabase SQL Editor. No secret keys are stored here.

create extension if not exists pgcrypto;

-- ---------------------------------------------------------------------------
-- 1. Helper trigger functions
-- ---------------------------------------------------------------------------

create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

create or replace function public.enforce_immutable_user_id()
returns trigger
language plpgsql
as $$
begin
  if new.user_id is distinct from old.user_id then
    raise exception 'user_id cannot be changed';
  end if;
  return new;
end;
$$;

create or replace function public.enforce_run_update_rules()
returns trigger
language plpgsql
as $$
begin
  if new.user_id is distinct from old.user_id then
    raise exception 'user_id cannot be changed';
  end if;
  if new.status is distinct from old.status then
    raise exception 'status cannot be changed by users';
  end if;
  if old.status <> 'DRAFT' then
    raise exception 'only DRAFT runs can be edited';
  end if;
  new.updated_at := now();
  return new;
end;
$$;

-- ---------------------------------------------------------------------------
-- 2. profiles (auto-created on auth.users sign-up)
-- ---------------------------------------------------------------------------

create table if not exists public.profiles (
  id uuid primary key references auth.users (id) on delete cascade,
  display_name text not null default '',
  created_at timestamptz not null default now()
);

create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  insert into public.profiles (id, display_name)
  values (
    new.id,
    coalesce(nullif(trim(new.raw_user_meta_data ->> 'display_name'), ''), split_part(coalesce(new.email, ''), '@', 1), '')
  )
  on conflict (id) do nothing;
  return new;
end;
$$;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created
  after insert on auth.users
  for each row execute function public.handle_new_user();

alter table public.profiles enable row level security;

revoke all on table public.profiles from anon;
grant select, insert, update on table public.profiles to authenticated;

drop policy if exists "profiles_select_own" on public.profiles;
create policy "profiles_select_own"
  on public.profiles
  for select
  to authenticated
  using (auth.uid() = id);

drop policy if exists "profiles_insert_own" on public.profiles;
create policy "profiles_insert_own"
  on public.profiles
  for insert
  to authenticated
  with check (auth.uid() = id);

drop policy if exists "profiles_update_own" on public.profiles;
create policy "profiles_update_own"
  on public.profiles
  for update
  to authenticated
  using (auth.uid() = id)
  with check (auth.uid() = id);

-- Prevent changing profiles.id
create or replace function public.enforce_immutable_profile_id()
returns trigger
language plpgsql
as $$
begin
  if new.id is distinct from old.id then
    raise exception 'profile id cannot be changed';
  end if;
  return new;
end;
$$;

drop trigger if exists trg_profiles_immutable_id on public.profiles;
create trigger trg_profiles_immutable_id
  before update on public.profiles
  for each row execute function public.enforce_immutable_profile_id();

-- ---------------------------------------------------------------------------
-- 3. agent_settings (NO API key columns)
-- ---------------------------------------------------------------------------

create table if not exists public.agent_settings (
  user_id uuid not null references auth.users (id) on delete cascade,
  agent text not null check (agent in ('content', 'video_gen', 'qc', 'insight')),
  provider text not null check (provider in ('gemini', 'openai', 'deepseek', 'claude', 'groq', 'custom')),
  model text not null default '',
  backup_provider text check (backup_provider is null or backup_provider in ('gemini', 'openai', 'deepseek', 'claude', 'groq', 'custom')),
  backup_model text not null default '',
  updated_at timestamptz not null default now(),
  primary key (user_id, agent)
);

drop trigger if exists trg_agent_settings_immutable_user on public.agent_settings;
create trigger trg_agent_settings_immutable_user
  before update on public.agent_settings
  for each row execute function public.enforce_immutable_user_id();

drop trigger if exists trg_agent_settings_updated_at on public.agent_settings;
create trigger trg_agent_settings_updated_at
  before update on public.agent_settings
  for each row execute function public.set_updated_at();

alter table public.agent_settings enable row level security;

revoke all on table public.agent_settings from anon;
grant select, insert, update, delete on table public.agent_settings to authenticated;

drop policy if exists "agent_settings_select_own" on public.agent_settings;
create policy "agent_settings_select_own"
  on public.agent_settings
  for select
  to authenticated
  using (auth.uid() = user_id);

drop policy if exists "agent_settings_insert_own" on public.agent_settings;
create policy "agent_settings_insert_own"
  on public.agent_settings
  for insert
  to authenticated
  with check (auth.uid() = user_id);

drop policy if exists "agent_settings_update_own" on public.agent_settings;
create policy "agent_settings_update_own"
  on public.agent_settings
  for update
  to authenticated
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);

drop policy if exists "agent_settings_delete_own" on public.agent_settings;
create policy "agent_settings_delete_own"
  on public.agent_settings
  for delete
  to authenticated
  using (auth.uid() = user_id);

-- ---------------------------------------------------------------------------
-- 4. runs (users manage only their own DRAFT runs; cannot change status/user_id)
-- ---------------------------------------------------------------------------

create table if not exists public.runs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  mode text not null check (mode in ('topic', 'script', 'character')),
  topic text not null default '',
  script text not null default '',
  character_description text not null default '',
  platforms text[] not null default array['instagram']::text[] check (cardinality(platforms) >= 1),
  video_engine text not null default 'ai_code' check (video_engine in ('ai_code', 'google_video')),
  voice text not null default 'en-IN-PrabhatNeural',
  status text not null default 'DRAFT',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists idx_runs_user_created on public.runs (user_id, created_at desc);

drop trigger if exists trg_runs_update_rules on public.runs;
create trigger trg_runs_update_rules
  before update on public.runs
  for each row execute function public.enforce_run_update_rules();

alter table public.runs enable row level security;

revoke all on table public.runs from anon;
grant select, insert, update, delete on table public.runs to authenticated;

drop policy if exists "runs_select_own" on public.runs;
create policy "runs_select_own"
  on public.runs
  for select
  to authenticated
  using (auth.uid() = user_id);

drop policy if exists "runs_insert_own_draft" on public.runs;
create policy "runs_insert_own_draft"
  on public.runs
  for insert
  to authenticated
  with check (auth.uid() = user_id and status = 'DRAFT');

drop policy if exists "runs_update_own_draft" on public.runs;
create policy "runs_update_own_draft"
  on public.runs
  for update
  to authenticated
  using (auth.uid() = user_id and status = 'DRAFT')
  with check (auth.uid() = user_id and status = 'DRAFT');

drop policy if exists "runs_delete_own_draft" on public.runs;
create policy "runs_delete_own_draft"
  on public.runs
  for delete
  to authenticated
  using (auth.uid() = user_id and status = 'DRAFT');
