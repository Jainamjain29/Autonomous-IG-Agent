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

