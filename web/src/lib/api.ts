import { supabase } from './supabase';
import type {
  AgentKey,
  AgentSetting,
  CharacterImageRecord,
  CharacterRecord,
  DraftRunInput,
  JobRecord,
  ProviderChoice,
  RunRecord,
} from './types';

const RUN_SELECT_COLUMNS =
  'id, user_id, mode, topic, script, character_description, platforms, video_engine, voice, status, created_at, updated_at, input_video_path, video_path, thumbnail_path, work_path, stages, title, caption, hashtags, script_result, qc_report, quota_reset_at, error_message, approval_hash, approved_at, rejected_reason, finished_at, work_expires_at, video_expires_at, character_snapshot, run_folder_id';

export async function listRuns(userId: string): Promise<RunRecord[]> {
  const { data, error } = await supabase
    .from('runs')
    .select(RUN_SELECT_COLUMNS)
    .eq('user_id', userId)
    .order('created_at', { ascending: false });

  if (error) throw error;
  return (data ?? []) as RunRecord[];
}

export async function getRun(runId: string, userId: string): Promise<RunRecord | null> {
  const { data, error } = await supabase
    .from('runs')
    .select(RUN_SELECT_COLUMNS)
    .eq('id', runId)
    .eq('user_id', userId)
    .maybeSingle();

  if (error) throw error;
  return (data as RunRecord | null) ?? null;
}

export async function createDraftRun(
  userId: string,
  input: DraftRunInput,
): Promise<RunRecord> {
  const { data, error } = await supabase
    .from('runs')
    .insert({
      user_id: userId,
      mode: input.mode,
      topic: input.topic.trim(),
      script: input.script.trim(),
      character_description: input.character_description.trim(),
      platforms: input.platforms,
      video_engine: input.video_engine,
      voice: input.voice,
      input_video_path: input.input_video_path ?? '',
      status: 'DRAFT',
    })
    .select(RUN_SELECT_COLUMNS)
    .single();

  if (error) throw error;
  const run = data as RunRecord;

  if (input.character_ids && input.character_ids.length > 0 && input.mode !== 'video') {
    await setRunCharacters(run.id, userId, input.character_ids);
  }

  return run;
}

export async function updateDraftRun(
  runId: string,
  userId: string,
  input: DraftRunInput,
): Promise<RunRecord> {
  const { data, error } = await supabase
    .from('runs')
    .update({
      mode: input.mode,
      topic: input.topic.trim(),
      script: input.script.trim(),
      character_description: input.character_description.trim(),
      platforms: input.platforms,
      video_engine: input.video_engine,
      voice: input.voice,
      input_video_path: input.input_video_path ?? '',
    })
    .eq('id', runId)
    .eq('user_id', userId)
    .eq('status', 'DRAFT')
    .select(RUN_SELECT_COLUMNS)
    .single();

  if (error) throw error;

  if (input.character_ids !== undefined) {
    await setRunCharacters(
      runId,
      userId,
      input.mode === 'video' ? [] : input.character_ids,
    );
  }

  return data as RunRecord;
}

export async function deleteDraftRun(runId: string, userId: string): Promise<void> {
  const { error } = await supabase
    .from('runs')
    .delete()
    .eq('id', runId)
    .eq('user_id', userId)
    .eq('status', 'DRAFT');

  if (error) throw error;
}

export async function getLatestJobForRun(
  runId: string,
  userId: string,
): Promise<JobRecord | null> {
  const { data, error } = await supabase
    .from('jobs')
    .select(
      'id, user_id, run_id, type, status, attempts, max_attempts, heartbeat_at, started_at, finished_at, error, created_at, updated_at',
    )
    .eq('run_id', runId)
    .eq('user_id', userId)
    .order('created_at', { ascending: false })
    .limit(1)
    .maybeSingle();

  if (error) throw error;
  return (data as JobRecord | null) ?? null;
}

export async function listAgentSettings(userId: string): Promise<AgentSetting[]> {
  const { data, error } = await supabase
    .from('agent_settings')
    .select('user_id, agent, provider, model, backup_provider, backup_model, base_url, updated_at')
    .eq('user_id', userId);

  if (error) throw error;
  return (data ?? []) as AgentSetting[];
}

export interface SaveAgentSettingInput {
  agent: AgentKey;
  provider: ProviderChoice;
  model: string;
  backup_provider: ProviderChoice | null;
  backup_model: string;
  base_url?: string;
}

export async function saveAgentSetting(
  userId: string,
  input: SaveAgentSettingInput,
): Promise<AgentSetting> {
  const { data, error } = await supabase
    .from('agent_settings')
    .upsert(
      {
        user_id: userId,
        agent: input.agent,
        provider: input.provider,
        model: input.model.trim(),
        backup_provider: input.backup_provider,
        backup_model: input.backup_model.trim(),
        base_url: (input.base_url ?? '').trim(),
      },
      { onConflict: 'user_id,agent' },
    )
    .select('user_id, agent, provider, model, backup_provider, backup_model, base_url, updated_at')
    .single();

  if (error) throw error;
  return data as AgentSetting;
}

// ---------------------------------------------------------------------------
// Characters & character images
// ---------------------------------------------------------------------------

export async function listCharacters(userId: string): Promise<CharacterRecord[]> {
  const { data: chars, error: charError } = await supabase
    .from('characters')
    .select('id, user_id, name, description, consent_confirmed, consent_at, created_at, updated_at')
    .eq('user_id', userId)
    .order('created_at', { ascending: false });

  if (charError) throw charError;
  const rows = (chars ?? []) as CharacterRecord[];
  if (rows.length === 0) return [];

  const { data: imgs, error: imgError } = await supabase
    .from('character_images')
    .select(
      'id, character_id, user_id, storage_path, label, sort_order, mime_type, size_bytes, width, height, created_at',
    )
    .eq('user_id', userId)
    .order('sort_order', { ascending: true });

  if (imgError) throw imgError;
  const byChar = new Map<string, CharacterImageRecord[]>();
  for (const img of (imgs ?? []) as CharacterImageRecord[]) {
    const list = byChar.get(img.character_id) ?? [];
    list.push(img);
    byChar.set(img.character_id, list);
  }

  return rows.map((c) => ({
    ...c,
    images: byChar.get(c.id) ?? [],
  }));
}

export async function createCharacter(
  userId: string,
  input: { name: string; description: string; consent_confirmed: boolean },
): Promise<CharacterRecord> {
  const nowIso = new Date().toISOString();
  const { data, error } = await supabase
    .from('characters')
    .insert({
      user_id: userId,
      name: input.name.trim(),
      description: input.description.trim(),
      consent_confirmed: input.consent_confirmed,
      consent_at: input.consent_confirmed ? nowIso : null,
    })
    .select('id, user_id, name, description, consent_confirmed, consent_at, created_at, updated_at')
    .single();

  if (error) throw error;
  return { ...(data as CharacterRecord), images: [] };
}

export async function updateCharacter(
  characterId: string,
  userId: string,
  input: { name: string; description: string; consent_confirmed: boolean },
): Promise<CharacterRecord> {
  const { data, error } = await supabase
    .from('characters')
    .update({
      name: input.name.trim(),
      description: input.description.trim(),
      consent_confirmed: input.consent_confirmed,
      consent_at: input.consent_confirmed ? new Date().toISOString() : null,
    })
    .eq('id', characterId)
    .eq('user_id', userId)
    .select('id, user_id, name, description, consent_confirmed, consent_at, created_at, updated_at')
    .single();

  if (error) throw error;
  return data as CharacterRecord;
}

export async function deleteCharacter(characterId: string, userId: string): Promise<void> {
  const { error } = await supabase
    .from('characters')
    .delete()
    .eq('id', characterId)
    .eq('user_id', userId);

  if (error) throw error;
}

export async function addCharacterImage(
  userId: string,
  input: {
    character_id: string;
    storage_path: string;
    label: string;
    sort_order: number;
    mime_type: 'image/png' | 'image/jpeg' | 'image/webp';
    size_bytes: number;
    width?: number | null;
    height?: number | null;
  },
): Promise<CharacterImageRecord> {
  const { data, error } = await supabase
    .from('character_images')
    .insert({
      user_id: userId,
      character_id: input.character_id,
      storage_path: input.storage_path,
      label: input.label.trim() || 'Front',
      sort_order: input.sort_order,
      mime_type: input.mime_type,
      size_bytes: input.size_bytes,
      width: input.width ?? null,
      height: input.height ?? null,
    })
    .select(
      'id, character_id, user_id, storage_path, label, sort_order, mime_type, size_bytes, width, height, created_at',
    )
    .single();

  if (error) throw error;
  return data as CharacterImageRecord;
}

export async function updateCharacterImage(
  imageId: string,
  userId: string,
  input: { label?: string; sort_order?: number },
): Promise<CharacterImageRecord> {
  const payload: Record<string, unknown> = {};
  if (input.label !== undefined) payload.label = input.label.trim() || 'Front';
  if (input.sort_order !== undefined) payload.sort_order = input.sort_order;

  const { data, error } = await supabase
    .from('character_images')
    .update(payload)
    .eq('id', imageId)
    .eq('user_id', userId)
    .select(
      'id, character_id, user_id, storage_path, label, sort_order, mime_type, size_bytes, width, height, created_at',
    )
    .single();

  if (error) throw error;
  return data as CharacterImageRecord;
}

export async function deleteCharacterImage(imageId: string, userId: string): Promise<void> {
  const { error } = await supabase
    .from('character_images')
    .delete()
    .eq('id', imageId)
    .eq('user_id', userId);

  if (error) throw error;
}

export async function listRunCharacterIds(runId: string, userId: string): Promise<string[]> {
  const { data, error } = await supabase
    .from('run_characters')
    .select('character_id, sort_order')
    .eq('run_id', runId)
    .eq('user_id', userId)
    .order('sort_order', { ascending: true });

  if (error) throw error;
  return ((data ?? []) as Array<{ character_id: string }>).map((r) => r.character_id);
}

export async function setRunCharacters(
  runId: string,
  userId: string,
  characterIds: string[],
): Promise<void> {
  const uniqueIds = Array.from(new Set(characterIds)).slice(0, 3);
  const { error: delError } = await supabase
    .from('run_characters')
    .delete()
    .eq('run_id', runId)
    .eq('user_id', userId);

  if (delError) throw delError;
  if (uniqueIds.length === 0) return;

  const rows = uniqueIds.map((characterId, index) => ({
    run_id: runId,
    character_id: characterId,
    user_id: userId,
    sort_order: index,
  }));

  const { error: insError } = await supabase.from('run_characters').insert(rows);
  if (insError) throw insError;
}

// ---------------------------------------------------------------------------
// Storage helpers (private buckets: uploads, reels)
// ---------------------------------------------------------------------------

export async function uploadToUploadsBucket(
  path: string,
  file: Blob | File,
  contentType: string,
): Promise<string> {
  const { error } = await supabase.storage.from('uploads').upload(path, file, {
    contentType,
    upsert: false,
  });
  if (error) throw error;
  return path;
}

export async function removeFromUploadsBucket(paths: string[]): Promise<void> {
  const clean = paths.filter(Boolean);
  if (clean.length === 0) return;
  try {
    await supabase.storage.from('uploads').remove(clean);
  } catch {
    // Best-effort storage cleanup; DB delete already succeeded.
  }
}

export async function createSignedUrl(
  bucket: 'uploads' | 'reels',
  path: string,
  expiresInSeconds = 3600,
  options?: { download?: string | boolean },
): Promise<string | null> {
  if (!path) return null;
  try {
    const { data, error } = await supabase.storage
      .from(bucket)
      .createSignedUrl(path, expiresInSeconds, options);
    if (error || !data?.signedUrl) return null;
    return data.signedUrl;
  } catch {
    return null;
  }
}

export async function createSignedUrlMap(
  bucket: 'uploads' | 'reels',
  paths: string[],
  expiresInSeconds = 3600,
): Promise<Record<string, string>> {
  const unique = Array.from(new Set(paths.filter(Boolean)));
  if (unique.length === 0) return {};

  const map: Record<string, string> = {};
  try {
    const storageBucket = supabase.storage.from(bucket);
    if (typeof storageBucket.createSignedUrls === 'function') {
      const { data, error } = await storageBucket.createSignedUrls(unique, expiresInSeconds);
      if (!error && Array.isArray(data)) {
        for (const item of data) {
          if (item.path && item.signedUrl) {
            map[item.path] = item.signedUrl;
          }
        }
        return map;
      }
    }
  } catch {
    // Fall back to individual signed URL requests.
  }

  await Promise.all(
    unique.map(async (p) => {
      const url = await createSignedUrl(bucket, p, expiresInSeconds);
      if (url) map[p] = url;
    }),
  );
  return map;
}
