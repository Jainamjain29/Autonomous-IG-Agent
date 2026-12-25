-- StreamOvate Studio: Engine & Multi-Character schema (idempotent)
-- Paste into the Supabase SQL Editor after 0001_init.sql.
-- Every line is strictly under 90 characters for mobile pasting.

-- ---------------------------------------------------------------------------
-- 1. Service role grants for existing 0001_init tables
-- ---------------------------------------------------------------------------

grant all on table public.profiles to service_role;
grant all on table public.agent_settings to service_role;
grant all on table public.runs to service_role;

-- ---------------------------------------------------------------------------
-- 2. Path safety helper & run update rules
-- ---------------------------------------------------------------------------

create or replace function public.is_safe_user_path(
  p_path text,
  p_user_id uuid
)
returns boolean
language sql
immutable
as $$
  select case
    when p_path is null or p_user_id is null then false
    when p_path = '' or p_path <> trim(p_path) then false
    when left(p_path, 1) = '/' then false
    when p_path like '%..%'
      or p_path like '%//%'
      or position(chr(92) in p_path) > 0 then false
    when p_path like p_user_id::text || '/%'
      and length(p_path) > length(p_user_id::text) + 1 then true
    else false
  end;
$$;

create or replace function public.enforce_run_update_rules()
returns trigger
language plpgsql
set search_path = public
as $$
declare
  v_is_service boolean;
begin
  if new.user_id is distinct from old.user_id then
    raise exception 'user_id cannot be changed';
  end if;

  v_is_service := (
    coalesce(auth.jwt() ->> 'role', '') = 'service_role'
    or current_user = 'service_role'
  );

  if v_is_service then
    new.updated_at := now();
    return new;
  end if;

  if new.status is distinct from old.status then
    raise exception 'status cannot be changed by users';
  end if;

  if old.status <> 'DRAFT' then
    raise exception 'only DRAFT runs can be edited';
  end if;

  if new.approval_hash is distinct from old.approval_hash
    or new.approved_at is distinct from old.approved_at
    or new.qc_report is distinct from old.qc_report
    or new.stages is distinct from old.stages
    or new.video_path is distinct from old.video_path
    or new.thumbnail_path is distinct from old.thumbnail_path
    or new.work_path is distinct from old.work_path
    or new.quota_reset_at is distinct from old.quota_reset_at
    or new.error_message is distinct from old.error_message
    or new.finished_at is distinct from old.finished_at
    or new.work_expires_at is distinct from old.work_expires_at
    or new.video_expires_at is distinct from old.video_expires_at
    or new.character_snapshot is distinct from old.character_snapshot
    or new.rejected_reason is distinct from old.rejected_reason
    or new.run_folder_id is distinct from old.run_folder_id then
    raise exception 'server-managed run fields cannot be changed';
  end if;

  if new.input_video_path <> ''
    and not public.is_safe_user_path(new.input_video_path, new.user_id)
  then
    raise exception 'invalid input_video_path';
  end if;

  new.updated_at := now();
  return new;
end;
$$;

-- ---------------------------------------------------------------------------
-- 3. Extend agent_settings (NO API key columns)
-- ---------------------------------------------------------------------------

alter table public.agent_settings
  add column if not exists base_url text not null default '';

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

-- ---------------------------------------------------------------------------
-- 7. llm_usage (token/cost tracking, service_role writes, owner reads)
-- ---------------------------------------------------------------------------

create table if not exists public.llm_usage (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  run_id uuid references public.runs (id) on delete set null,
  agent text not null default '',
  provider text not null default '',
  model text not null default '',
  tokens_in int not null default 0,
  tokens_out int not null default 0,
  cost_usd numeric(12, 6),
  latency_ms int not null default 0,
  success boolean not null default true,
  backup_used boolean not null default false,
  error text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists idx_llm_usage_user_created
  on public.llm_usage (user_id, created_at desc);

alter table public.llm_usage enable row level security;

revoke all on table public.llm_usage from anon, authenticated;
grant select on table public.llm_usage to authenticated;
grant all on table public.llm_usage to service_role;

drop policy if exists "llm_usage_select_own" on public.llm_usage;
create policy "llm_usage_select_own"
  on public.llm_usage
  for select
  to authenticated
  using (auth.uid() = user_id);

-- ---------------------------------------------------------------------------
-- 8. Multi-character library tables
-- ---------------------------------------------------------------------------

create table if not exists public.characters (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  name text not null check (length(trim(name)) between 1 and 80),
  description text not null default '' check (length(description) <= 1000),
  consent_confirmed boolean not null default false,
  consent_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists idx_characters_user_created
  on public.characters (user_id, created_at desc);

drop trigger if exists trg_characters_immutable_user on public.characters;
create trigger trg_characters_immutable_user
  before update on public.characters
  for each row execute function public.enforce_immutable_user_id();

drop trigger if exists trg_characters_updated_at on public.characters;
create trigger trg_characters_updated_at
  before update on public.characters
  for each row execute function public.set_updated_at();

alter table public.characters enable row level security;

revoke all on table public.characters from anon;
grant select, insert, update, delete on table public.characters to authenticated;
grant all on table public.characters to service_role;

drop policy if exists "characters_select_own" on public.characters;
create policy "characters_select_own"
  on public.characters
  for select
  to authenticated
  using (auth.uid() = user_id);

drop policy if exists "characters_insert_own" on public.characters;
create policy "characters_insert_own"
  on public.characters
  for insert
  to authenticated
  with check (auth.uid() = user_id);

drop policy if exists "characters_update_own" on public.characters;
create policy "characters_update_own"
  on public.characters
  for update
  to authenticated
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);

drop policy if exists "characters_delete_own" on public.characters;
create policy "characters_delete_own"
  on public.characters
  for delete
  to authenticated
  using (auth.uid() = user_id);

create table if not exists public.character_images (
  id uuid primary key default gen_random_uuid(),
  character_id uuid not null references public.characters (id) on delete cascade,
  user_id uuid not null references auth.users (id) on delete cascade,
  storage_path text not null,
  label text not null default 'Front' check (
    length(trim(label)) between 1 and 40
  ),
  sort_order int not null default 0,
  mime_type text not null check (
    mime_type in ('image/png', 'image/jpeg', 'image/webp')
  ),
  size_bytes int not null check (size_bytes > 0 and size_bytes <= 5242880),
  width int,
  height int,
  created_at timestamptz not null default now()
);

create index if not exists idx_character_images_char
  on public.character_images (character_id, sort_order);

create or replace function public.enforce_character_image_rules()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
declare
  v_char_user uuid;
  v_count int;
begin
  select c.user_id
  into v_char_user
  from public.characters c
  where c.id = new.character_id
  for update;

  if v_char_user is null or v_char_user is distinct from new.user_id then
    raise exception 'character belongs to another user';
  end if;

  if not public.is_safe_user_path(new.storage_path, new.user_id) then
    raise exception 'invalid storage_path';
  end if;

  if tg_op = 'INSERT'
    or (tg_op = 'UPDATE' and new.character_id is distinct from old.character_id)
  then
    select count(*)::int
    into v_count
    from public.character_images ci
    where ci.character_id = new.character_id;

    if v_count >= 6 then
      raise exception 'maximum 6 images per character';
    end if;
  end if;

  return new;
end;
$$;

drop trigger if exists trg_char_images_immutable_user
  on public.character_images;
create trigger trg_char_images_immutable_user
  before update on public.character_images
  for each row execute function public.enforce_immutable_user_id();

drop trigger if exists trg_char_images_rules on public.character_images;
create trigger trg_char_images_rules
  before insert or update on public.character_images
  for each row execute function public.enforce_character_image_rules();

alter table public.character_images enable row level security;

revoke all on table public.character_images from anon;
grant select, insert, update, delete
  on table public.character_images to authenticated;
grant all on table public.character_images to service_role;

drop policy if exists "character_images_select_own" on public.character_images;
create policy "character_images_select_own"
  on public.character_images
  for select
  to authenticated
  using (auth.uid() = user_id);

drop policy if exists "character_images_insert_own" on public.character_images;
create policy "character_images_insert_own"
  on public.character_images
  for insert
  to authenticated
  with check (auth.uid() = user_id);

drop policy if exists "character_images_update_own" on public.character_images;
create policy "character_images_update_own"
  on public.character_images
  for update
  to authenticated
  using (auth.uid() = user_id)
  with check (auth.uid() = user_id);

drop policy if exists "character_images_delete_own" on public.character_images;
create policy "character_images_delete_own"
  on public.character_images
  for delete
  to authenticated
  using (auth.uid() = user_id);

create table if not exists public.run_characters (
  run_id uuid not null references public.runs (id) on delete cascade,
  character_id uuid not null references public.characters (id) on delete cascade,
  user_id uuid not null references auth.users (id) on delete cascade,
  sort_order int not null default 0,
  primary key (run_id, character_id)
);

create or replace function public.enforce_run_character_rules()
returns trigger
language plpgsql
set search_path = public
as $$
declare
  v_is_service boolean;
  v_run_user uuid;
  v_run_status text;
  v_old_status text;
  v_char_user uuid;
  v_count int;
begin
  v_is_service := (
    coalesce(auth.jwt() ->> 'role', '') = 'service_role'
    or current_user = 'service_role'
  );

  if tg_op = 'DELETE' then
    if not v_is_service then
      select r.status
      into v_run_status
      from public.runs r
      where r.id = old.run_id;

      if v_run_status is not null and v_run_status <> 'DRAFT' then
        raise exception 'run characters editable only on DRAFT runs';
      end if;
    end if;
    return old;
  end if;

  if tg_op = 'UPDATE' and new.user_id is distinct from old.user_id then
    raise exception 'user_id cannot be changed';
  end if;

  select r.user_id, r.status
  into v_run_user, v_run_status
  from public.runs r
  where r.id = new.run_id;

  if v_run_user is null or v_run_user is distinct from new.user_id then
    raise exception 'run belongs to another user';
  end if;

  if not v_is_service and v_run_status <> 'DRAFT' then
    raise exception 'run characters editable only on DRAFT runs';
  end if;

  perform 1 from public.runs where id = new.run_id for update;
  if not found and not v_is_service then
    raise exception 'run characters editable only on DRAFT runs';
  end if;

  if tg_op = 'UPDATE'
    and not v_is_service
    and new.run_id is distinct from old.run_id
  then
    select r.status
    into v_old_status
    from public.runs r
    where r.id = old.run_id;

    if v_old_status is not null and v_old_status <> 'DRAFT' then
      raise exception 'run characters editable only on DRAFT runs';
    end if;
  end if;

  select c.user_id
  into v_char_user
  from public.characters c
  where c.id = new.character_id;

  if v_char_user is null or v_char_user is distinct from new.user_id then
    raise exception 'character belongs to another user';
  end if;

  if tg_op = 'INSERT'
    or (tg_op = 'UPDATE' and new.run_id is distinct from old.run_id)
  then
    select count(*)::int
    into v_count
    from public.run_characters rc
    where rc.run_id = new.run_id;

    if v_count >= 3 then
      raise exception 'maximum 3 characters per run';
    end if;
  end if;

  return new;
end;
$$;

drop trigger if exists trg_run_characters_rules on public.run_characters;
create trigger trg_run_characters_rules
  before insert or update or delete on public.run_characters
  for each row execute function public.enforce_run_character_rules();

alter table public.run_characters enable row level security;

revoke all on table public.run_characters from anon;
grant select, insert, update, delete
  on table public.run_characters to authenticated;
grant all on table public.run_characters to service_role;

drop policy if exists "run_characters_select_own" on public.run_characters;
create policy "run_characters_select_own"
  on public.run_characters
  for select
  to authenticated
  using (auth.uid() = user_id);

drop policy if exists "run_characters_insert_own_draft"
  on public.run_characters;
create policy "run_characters_insert_own_draft"
  on public.run_characters
  for insert
  to authenticated
  with check (
    auth.uid() = user_id
    and exists (
      select 1
      from public.runs r
      where r.id = run_id
        and r.user_id = auth.uid()
        and r.status = 'DRAFT'
    )
  );

drop policy if exists "run_characters_update_own_draft"
  on public.run_characters;
create policy "run_characters_update_own_draft"
  on public.run_characters
  for update
  to authenticated
  using (
    auth.uid() = user_id
    and exists (
      select 1
      from public.runs r
      where r.id = run_id
        and r.user_id = auth.uid()
        and r.status = 'DRAFT'
    )
  )
  with check (
    auth.uid() = user_id
    and exists (
      select 1
      from public.runs r
      where r.id = run_id
        and r.user_id = auth.uid()
        and r.status = 'DRAFT'
    )
  );

drop policy if exists "run_characters_delete_own_draft"
  on public.run_characters;
create policy "run_characters_delete_own_draft"
  on public.run_characters
  for delete
  to authenticated
  using (
    auth.uid() = user_id
    and exists (
      select 1
      from public.runs r
      where r.id = run_id
        and r.user_id = auth.uid()
        and r.status = 'DRAFT'
    )
  );

-- ---------------------------------------------------------------------------
-- 9. Private storage buckets & folder-scoped policies
-- ---------------------------------------------------------------------------

do $$
begin
  if exists (
    select 1
    from information_schema.tables
    where table_schema = 'storage'
      and table_name = 'buckets'
  ) then
    insert into storage.buckets (
      id, name, public, file_size_limit, allowed_mime_types
    )
    values
      (
        'reels',
        'reels',
        false,
        52428800,
        array['video/mp4', 'image/jpeg', 'image/png', 'image/webp']
      ),
      (
        'uploads',
        'uploads',
        false,
        52428800,
        array[
          'video/mp4',
          'video/quicktime',
          'video/webm',
          'image/png',
          'image/jpeg',
          'image/webp'
        ]
      ),
      (
        'work',
        'work',
        false,
        52428800,
        null
      )
    on conflict (id) do update
    set
      public = excluded.public,
      file_size_limit = excluded.file_size_limit,
      allowed_mime_types = excluded.allowed_mime_types;
  end if;
end $$;

do $$
begin
  if exists (
    select 1
    from information_schema.tables
    where table_schema = 'storage'
      and table_name = 'objects'
  ) then
    execute 'drop policy if exists "reels_select_own" on storage.objects';
    execute $p$
      create policy "reels_select_own"
        on storage.objects
        for select
        to authenticated
        using (
          bucket_id = 'reels'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
    $p$;

    execute 'drop policy if exists "uploads_select_own" on storage.objects';
    execute $p$
      create policy "uploads_select_own"
        on storage.objects
        for select
        to authenticated
        using (
          bucket_id = 'uploads'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
    $p$;

    execute 'drop policy if exists "uploads_insert_own" on storage.objects';
    execute $p$
      create policy "uploads_insert_own"
        on storage.objects
        for insert
        to authenticated
        with check (
          bucket_id = 'uploads'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
    $p$;

    execute 'drop policy if exists "uploads_update_own" on storage.objects';
    execute $p$
      create policy "uploads_update_own"
        on storage.objects
        for update
        to authenticated
        using (
          bucket_id = 'uploads'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
        with check (
          bucket_id = 'uploads'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
    $p$;

    execute 'drop policy if exists "uploads_delete_own" on storage.objects';
    execute $p$
      create policy "uploads_delete_own"
        on storage.objects
        for delete
        to authenticated
        using (
          bucket_id = 'uploads'
          and (storage.foldername(name))[1] = auth.uid()::text
        )
    $p$;
  end if;
end $$;
