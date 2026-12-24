export type RunMode = 'topic' | 'script' | 'character' | 'video';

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
  base_url?: string;
  updated_at?: string;
}

export interface ApiKeyMeta {
  id: string;
  provider: ProviderChoice;
  agent: AgentKey | null;
  last4: string;
  base_url: string;
  created_at: string;
  updated_at: string;
}

export interface WorkerConfig {
  configured: boolean;
  missing: string[];
}

export interface CharacterImageRecord {
  id: string;
  character_id: string;
  user_id: string;
  storage_path: string;
  label: string;
  sort_order: number;
  mime_type: 'image/png' | 'image/jpeg' | 'image/webp';
  size_bytes: number;
  width?: number | null;
  height?: number | null;
  created_at: string;
}

export interface CharacterRecord {
  id: string;
  user_id: string;
  name: string;
  description: string;
  consent_confirmed: boolean;
  consent_at: string | null;
  created_at: string;
  updated_at: string;
  images?: CharacterImageRecord[];
}

export interface CharacterSnapshotImage {
  id?: string;
  storage_path: string;
  label: string;
  sort_order?: number;
}

export interface CharacterSnapshotItem {
  id?: string;
  character_id?: string;
  name: string;
  description?: string;
  images?: CharacterSnapshotImage[];
}

export interface QcIssue {
  code?: string;
  field?: string;
  message: string;
  severity?: string;
}

export interface QcReport {
  passed?: boolean;
  blockers?: Array<string | QcIssue>;
  warnings?: Array<string | QcIssue>;
  checked_at?: string;
  [key: string]: unknown;
}

export interface StageEntry {
  key?: string;
  status: string;
  label?: string;
  detail?: string;
  error?: string;
  updated_at?: string;
}

export interface JobRecord {
  id: string;
  user_id: string;
  run_id: string;
  type: 'make_reel' | 'cleanup';
  status: string;
  attempts: number;
  max_attempts: number;
  heartbeat_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  error?: string;
  created_at: string;
  updated_at: string;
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
  input_video_path?: string;
  video_path?: string;
  thumbnail_path?: string;
  work_path?: string;
  stages?: Record<string, string | StageEntry> | null;
  title?: string;
  caption?: string;
  hashtags?: string[];
  script_result?: string;
  qc_report?: QcReport | null;
  quota_reset_at?: string | null;
  error_message?: string;
  approval_hash?: string;
  approved_at?: string | null;
  rejected_reason?: string;
  finished_at?: string | null;
  work_expires_at?: string | null;
  video_expires_at?: string | null;
  character_snapshot?: CharacterSnapshotItem[] | null;
  run_folder_id?: string;
}

export interface DraftRunInput {
  mode: RunMode;
  topic: string;
  script: string;
  character_description: string;
  platforms: Platform[];
  video_engine: VideoEngine;
  voice: string;
  input_video_path?: string;
  character_ids?: string[];
}
