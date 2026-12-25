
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

