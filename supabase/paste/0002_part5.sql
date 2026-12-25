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
