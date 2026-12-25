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
