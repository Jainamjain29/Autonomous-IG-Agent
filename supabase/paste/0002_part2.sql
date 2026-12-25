-- ---------------------------------------------------------------------------
-- 4. Extend runs (video mode + engine output columns)
-- ---------------------------------------------------------------------------

do $$
declare
  v_conname text;
begin
  for v_conname in
    select c.conname
    from pg_constraint c
    where c.conrelid = 'public.runs'::regclass
      and c.contype = 'c'
      and (
        c.conname = 'runs_mode_check'
        or pg_get_constraintdef(c.oid) ~* '\ymode\y'
      )
  loop
    execute format(
      'alter table public.runs drop constraint %I',
      v_conname
    );
  end loop;
end $$;

alter table public.runs
  add constraint runs_mode_check
  check (mode in ('topic', 'script', 'character', 'video'));

alter table public.runs
  add column if not exists input_video_path text not null default '',
  add column if not exists video_path text not null default '',
  add column if not exists thumbnail_path text not null default '',
  add column if not exists work_path text not null default '',
  add column if not exists stages jsonb not null default '{}'::jsonb,
  add column if not exists title text not null default '',
  add column if not exists caption text not null default '',
  add column if not exists hashtags text[] not null default '{}'::text[],
  add column if not exists script_result text not null default '',
  add column if not exists qc_report jsonb,
  add column if not exists quota_reset_at timestamptz,
  add column if not exists error_message text not null default '',
  add column if not exists approval_hash text not null default '',
  add column if not exists approved_at timestamptz,
  add column if not exists rejected_reason text not null default '',
  add column if not exists finished_at timestamptz,
  add column if not exists work_expires_at timestamptz,
  add column if not exists video_expires_at timestamptz,
  add column if not exists character_snapshot jsonb
    not null default '[]'::jsonb,
  add column if not exists run_folder_id text not null default '';

create or replace function public.enforce_run_insert_rules()
returns trigger
language plpgsql
set search_path = public
as $$
declare
  v_is_service boolean;
begin
  v_is_service := (
    coalesce(auth.jwt() ->> 'role', '') = 'service_role'
    or current_user = 'service_role'
  );

  if v_is_service then
    return new;
  end if;

  if new.status is distinct from 'DRAFT' then
    raise exception 'new runs must start as DRAFT';
  end if;

  if new.approval_hash <> ''
    or new.approved_at is not null
    or new.qc_report is not null
    or new.stages <> '{}'::jsonb
    or new.video_path <> ''
    or new.thumbnail_path <> ''
    or new.work_path <> ''
    or new.quota_reset_at is not null
    or new.error_message <> ''
    or new.finished_at is not null
    or new.work_expires_at is not null
    or new.video_expires_at is not null
    or new.character_snapshot <> '[]'::jsonb
    or new.rejected_reason <> ''
    or new.run_folder_id <> ''
    or new.title <> ''
    or new.caption <> ''
    or new.hashtags <> '{}'::text[]
    or new.script_result <> '' then
    raise exception 'server-managed run fields must be default on insert';
  end if;

  if new.input_video_path <> ''
    and not public.is_safe_user_path(new.input_video_path, new.user_id)
  then
    raise exception 'invalid input_video_path';
  end if;

  return new;
end;
$$;

drop trigger if exists trg_runs_insert_rules on public.runs;
create trigger trg_runs_insert_rules
  before insert on public.runs
  for each row execute function public.enforce_run_insert_rules();

-- ---------------------------------------------------------------------------
-- 5. api_keys (ciphertext is service_role only)
-- ---------------------------------------------------------------------------

create table if not exists public.api_keys (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  provider text not null check (
    provider in ('gemini', 'openai', 'deepseek', 'claude', 'groq', 'custom')
  ),
  agent text check (
    agent is null
    or agent in ('content', 'video_gen', 'qc', 'insight')
  ),
  ciphertext text not null,
  last4 text not null,
  base_url text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create unique index if not exists idx_api_keys_user_provider
  on public.api_keys (user_id, provider)
  where agent is null;

create unique index if not exists idx_api_keys_user_provider_agent
  on public.api_keys (user_id, provider, agent)
  where agent is not null;

drop trigger if exists trg_api_keys_immutable_user on public.api_keys;
create trigger trg_api_keys_immutable_user
  before update on public.api_keys
  for each row execute function public.enforce_immutable_user_id();

drop trigger if exists trg_api_keys_updated_at on public.api_keys;
create trigger trg_api_keys_updated_at
  before update on public.api_keys
  for each row execute function public.set_updated_at();

alter table public.api_keys enable row level security;

revoke all on table public.api_keys from anon, authenticated;
grant select (
  id, user_id, provider, agent, last4, base_url, created_at, updated_at
) on table public.api_keys to authenticated;
grant all on table public.api_keys to service_role;

drop policy if exists "api_keys_select_own" on public.api_keys;
create policy "api_keys_select_own"
  on public.api_keys
  for select
  to authenticated
  using (auth.uid() = user_id);

