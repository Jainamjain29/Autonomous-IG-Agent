import { supabase } from './supabase';
import type { AgentKey, AgentSetting, DraftRunInput, ProviderChoice, RunRecord } from './types';

export async function listRuns(userId: string): Promise<RunRecord[]> {
  const { data, error } = await supabase
    .from('runs')
    .select(
      'id, user_id, mode, topic, script, character_description, platforms, video_engine, voice, status, created_at, updated_at',
    )
    .eq('user_id', userId)
    .order('created_at', { ascending: false });

  if (error) throw error;
  return (data ?? []) as RunRecord[];
}

export async function getRun(runId: string, userId: string): Promise<RunRecord | null> {
  const { data, error } = await supabase
    .from('runs')
    .select(
      'id, user_id, mode, topic, script, character_description, platforms, video_engine, voice, status, created_at, updated_at',
    )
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
      status: 'DRAFT',
    })
    .select(
      'id, user_id, mode, topic, script, character_description, platforms, video_engine, voice, status, created_at, updated_at',
    )
    .single();

  if (error) throw error;
  return data as RunRecord;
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
    })
    .eq('id', runId)
    .eq('user_id', userId)
    .eq('status', 'DRAFT')
    .select(
      'id, user_id, mode, topic, script, character_description, platforms, video_engine, voice, status, created_at, updated_at',
    )
    .single();

  if (error) throw error;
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

export async function listAgentSettings(userId: string): Promise<AgentSetting[]> {
  const { data, error } = await supabase
    .from('agent_settings')
    .select('user_id, agent, provider, model, backup_provider, backup_model, updated_at')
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
      },
      { onConflict: 'user_id,agent' },
    )
    .select('user_id, agent, provider, model, backup_provider, backup_model, updated_at')
    .single();

  if (error) throw error;
  return data as AgentSetting;
}
