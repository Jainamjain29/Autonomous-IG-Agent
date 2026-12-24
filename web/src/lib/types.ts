export type RunMode = 'topic' | 'script' | 'character';

export type Platform = 'instagram' | 'youtube';

export type VideoEngine = 'ai_code' | 'google_video';

export type AgentKey = 'content' | 'video_gen' | 'qc' | 'insight';

export type ProviderChoice =
  | 'gemini'
  | 'openai'
  | 'deepseek'
  | 'claude'
  | 'groq'
  | 'custom';

export interface Profile {
  id: string;
  display_name: string;
  created_at: string;
}

export interface AgentSetting {
  user_id: string;
  agent: AgentKey;
  provider: ProviderChoice;
  model: string;
  backup_provider: ProviderChoice | null;
  backup_model: string;
  updated_at?: string;
}

export interface RunRecord {
  id: string;
  user_id: string;
  mode: RunMode;
  topic: string;
  script: string;
  character_description: string;
  platforms: Platform[];
  video_engine: VideoEngine;
  voice: string;
  status: string;
  created_at: string;
  updated_at: string;
}

export interface DraftRunInput {
  mode: RunMode;
  topic: string;
  script: string;
  character_description: string;
  platforms: Platform[];
  video_engine: VideoEngine;
  voice: string;
}
