import type { AgentId, ProviderId } from './providerModels';
import type { QcReport } from './textQc';

export interface RunRow {
  id: string;
  user_id: string;
  mode: string;
  topic?: string;
  script?: string;
  character_description?: string;
  platforms: string[];
  video_engine: 'ai_code' | 'google_video' | string;
  voice?: string;
  status: string;
  title?: string;
  caption?: string;
  hashtags?: string[];
  script_result?: unknown;
  qc_report?: QcReport | null;
  video_path?: string | null;
  approval_hash?: string | null;
  approved_at?: string | null;
  rejected_reason?: string | null;
  error_message?: string | null;
  character_snapshot?: unknown;
  input_video_path?: string;
  created_at?: string;
  updated_at?: string;
}

export interface AgentSettingRow {
  user_id: string;
  agent: AgentId;
  provider: ProviderId;
  model: string;
  backup_provider?: ProviderId | null;
  backup_model?: string;
}

export interface ApiKeyRow {
  id: string;
  user_id: string;
  provider: ProviderId;
  agent: AgentId | null;
  ciphertext: string;
  last4: string;
  base_url: string;
  created_at: string;
  updated_at: string;
}

export interface ApiKeyMetadata {
  id: string;
  provider: ProviderId;
  agent: AgentId | null;
  last4: string;
  base_url: string;
  created_at: string;
  updated_at: string;
}

export interface JobRow {
  id: string;
  user_id: string;
  run_id: string;
  type: string;
  status: string;
  attempts?: number;
  max_attempts?: number;
  error?: string;
  created_at: string;
  updated_at?: string;
}

export interface RunCharacterRow {
  run_id: string;
  user_id?: string;
  character_id: string;
  sort_order?: number;
  [key: string]: unknown;
}

export interface CharacterRow {
  id: string;
  user_id: string;
  name?: string;
  description?: string;
  [key: string]: unknown;
}

export interface CharacterImageRow {
  id: string;
  user_id?: string;
  character_id: string;
  storage_path?: string;
  label?: string;
  sort_order?: number;
  [key: string]: unknown;
}

export class SupabaseAdminError extends Error {
  readonly status: number;
  readonly code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'SupabaseAdminError';
    this.status = status;
    this.code = code;
  }
}

export interface UpsertApiKeyInput {
  user_id: string;
  provider: ProviderId;
  agent: AgentId | null;
  ciphertext: string;
  last4: string;
  base_url: string;
}

export interface SupabaseAdminClient {
  listApiKeys(userId: string): Promise<ApiKeyMetadata[]>;
  getApiKeyForTest(
    userId: string,
    provider: ProviderId,
    agent: AgentId | null,
  ): Promise<ApiKeyRow | null>;
  upsertApiKey(input: UpsertApiKeyInput): Promise<ApiKeyMetadata>;
  deleteApiKey(userId: string, keyId: string): Promise<boolean>;

  getRun(runId: string, userId: string): Promise<RunRow | null>;
  updateRun(
    runId: string,
    userId: string,
    patch: Partial<RunRow>,
  ): Promise<RunRow>;
  updateRunIfMatch(
    runId: string,
    userId: string,
    match: { status: string; updated_at?: string },
    patch: Partial<RunRow>,
  ): Promise<RunRow | null>;

  listAgentSettings(userId: string): Promise<AgentSettingRow[]>;

  markStaleJobs(staleMinutes: number): Promise<number>;
  listActiveJobs(userId: string): Promise<JobRow[]>;
  listRecentMakeReelJobs(userId: string, sinceIso: string): Promise<JobRow[]>;
  insertJob(input: {
    user_id: string;
    run_id: string;
    type: string;
    status: string;
  }): Promise<JobRow>;
  updateJob(jobId: string, patch: Partial<JobRow>): Promise<JobRow>;
  cancelActiveJobsForRun(
    runId: string,
    userId: string,
    message: string,
  ): Promise<number>;

  getCharacterSnapshotForRun(
    runId: string,
    userId: string,
  ): Promise<Array<Record<string, unknown>>>;
}

export function isSafeUserPath(path: string, userId: string): boolean {
  if (!path || !userId || path !== path.trim()) {
    return false;
  }
  if (
    path.startsWith('/') ||
    path.includes('..') ||
    path.includes('//') ||
    path.includes('\\') ||
    path.includes('\0')
  ) {
    return false;
  }
  return path.startsWith(`${userId}/`) && path.length > userId.length + 1;
}

export function stripApiKeySecret(row: ApiKeyMetadata | ApiKeyRow): ApiKeyMetadata {
  return {
    id: row.id,
    provider: row.provider,
    agent: row.agent ?? null,
    last4: row.last4,
    base_url: row.base_url ?? '',
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
}

export function createSupabaseAdmin(
  supabaseUrl: string,
  secretKey: string,
  fetchFn: typeof fetch = fetch,
): SupabaseAdminClient {
  const baseUrl = supabaseUrl.replace(/\/+$/, '');

  async function rest<T>(
    path: string,
    init: RequestInit = {},
  ): Promise<T> {
    const res = await fetchFn(`${baseUrl}/rest/v1/${path}`, {
      ...init,
      headers: {
        apikey: secretKey,
        Authorization: `Bearer ${secretKey}`,
        'Content-Type': 'application/json',
        ...(init.headers ?? {}),
      },
      signal: AbortSignal.timeout(10_000),
    });

    if (!res.ok) {
      let message = `Database request failed (HTTP ${res.status})`;
      let code: string | undefined;
      try {
        const body = (await res.json()) as {
          message?: unknown;
          error?: unknown;
          code?: unknown;
        };
        if (typeof body.code === 'string') code = body.code;
        if (typeof body.message === 'string' && body.message.trim()) {
          message = body.message;
        } else if (typeof body.error === 'string' && body.error.trim()) {
          message = body.error;
        }
      } catch {
        // Keep generic message
      }
      throw new SupabaseAdminError(message, res.status, code);
    }

    const text = await res.text();
    if (!text.trim()) return undefined as T;
    return JSON.parse(text) as T;
  }

  return {
    async listApiKeys(userId: string): Promise<ApiKeyMetadata[]> {
      const qs = new URLSearchParams({
        select: 'id,provider,agent,last4,base_url,created_at,updated_at',
        user_id: `eq.${userId}`,
        order: 'provider.asc,agent.asc.nullsfirst',
      });
      const rows = await rest<ApiKeyMetadata[]>(`api_keys?${qs.toString()}`);
      return (rows ?? []).map(stripApiKeySecret);
    },

    async getApiKeyForTest(
      userId: string,
      provider: ProviderId,
      agent: AgentId | null,
    ): Promise<ApiKeyRow | null> {
      const findMatch = async (matchAgent: AgentId | null) => {
        const qs = new URLSearchParams({
          select: 'id,user_id,provider,agent,ciphertext,last4,base_url,created_at,updated_at',
          user_id: `eq.${userId}`,
          provider: `eq.${provider}`,
          agent: matchAgent === null ? 'is.null' : `eq.${matchAgent}`,
          limit: '1',
        });
        const rows = await rest<ApiKeyRow[]>(`api_keys?${qs.toString()}`);
        return rows?.[0] ?? null;
      };

      const exact = await findMatch(agent);
      if (exact) return exact;
      if (agent !== null) {
        return findMatch(null);
      }
      return null;
    },

    async upsertApiKey(input: UpsertApiKeyInput): Promise<ApiKeyMetadata> {
      const qs = new URLSearchParams({
        select: 'id',
        user_id: `eq.${input.user_id}`,
        provider: `eq.${input.provider}`,
        agent: input.agent === null ? 'is.null' : `eq.${input.agent}`,
        limit: '1',
      });
      const existing = await rest<Array<{ id: string }>>(`api_keys?${qs.toString()}`);
      const existingId = existing?.[0]?.id;

      if (existingId) {
        const updated = await rest<ApiKeyMetadata[]>(
          `api_keys?id=eq.${encodeURIComponent(existingId)}&user_id=eq.${encodeURIComponent(input.user_id)}`,
          {
            method: 'PATCH',
            headers: { Prefer: 'return=representation' },
            body: JSON.stringify({
              ciphertext: input.ciphertext,
              last4: input.last4,
              base_url: input.base_url,
              updated_at: new Date().toISOString(),
            }),
          },
        );
        return stripApiKeySecret(updated[0]);
      }

      const inserted = await rest<ApiKeyMetadata[]>('api_keys', {
        method: 'POST',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          user_id: input.user_id,
          provider: input.provider,
          agent: input.agent,
          ciphertext: input.ciphertext,
          last4: input.last4,
          base_url: input.base_url,
        }),
      });
      return stripApiKeySecret(inserted[0]);
    },

    async deleteApiKey(userId: string, keyId: string): Promise<boolean> {
      const qs = new URLSearchParams({
        id: `eq.${keyId}`,
        user_id: `eq.${userId}`,
      });
      const deleted = await rest<Array<{ id: string }>>(
        `api_keys?${qs.toString()}`,
        {
          method: 'DELETE',
          headers: { Prefer: 'return=representation' },
        },
      );
      return Array.isArray(deleted) && deleted.length > 0;
    },

    async getRun(runId: string, userId: string): Promise<RunRow | null> {
      const qs = new URLSearchParams({
        select: '*',
        id: `eq.${runId}`,
        user_id: `eq.${userId}`,
        limit: '1',
      });
      const rows = await rest<RunRow[]>(`runs?${qs.toString()}`);
      return rows?.[0] ?? null;
    },

    async updateRun(
      runId: string,
      userId: string,
      patch: Partial<RunRow>,
    ): Promise<RunRow> {
      const qs = new URLSearchParams({
        id: `eq.${runId}`,
        user_id: `eq.${userId}`,
      });
      const rows = await rest<RunRow[]>(`runs?${qs.toString()}`, {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          ...patch,
          updated_at: new Date().toISOString(),
        }),
      });
      if (!rows?.[0]) {
        throw new SupabaseAdminError('Run not found', 404);
      }
      return rows[0];
    },

    async updateRunIfMatch(
      runId: string,
      userId: string,
      match: { status: string; updated_at?: string },
      patch: Partial<RunRow>,
    ): Promise<RunRow | null> {
      const qs = new URLSearchParams({
        id: `eq.${runId}`,
        user_id: `eq.${userId}`,
        status: `eq.${match.status}`,
      });
      if (typeof match.updated_at === 'string' && match.updated_at.length > 0) {
        qs.set('updated_at', `eq.${match.updated_at}`);
      }
      const rows = await rest<RunRow[]>(`runs?${qs.toString()}`, {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          ...patch,
          updated_at: new Date().toISOString(),
        }),
      });
      return rows?.[0] ?? null;
    },

    async listAgentSettings(userId: string): Promise<AgentSettingRow[]> {
      const qs = new URLSearchParams({
        select: 'user_id,agent,provider,model,backup_provider,backup_model',
        user_id: `eq.${userId}`,
      });
      return (await rest<AgentSettingRow[]>(`agent_settings?${qs.toString()}`)) ?? [];
    },

    async markStaleJobs(staleMinutes: number): Promise<number> {
      const result = await rest<number | Array<Record<string, unknown>> | null>(
        'rpc/mark_stale_jobs',
        {
          method: 'POST',
          body: JSON.stringify({ p_minutes: staleMinutes }),
        },
      );
      if (typeof result === 'number') return result;
      if (Array.isArray(result)) return result.length;
      return 0;
    },

    async listActiveJobs(userId: string): Promise<JobRow[]> {
      const qs = new URLSearchParams({
        select: 'id,user_id,run_id,type,status,attempts,max_attempts,error,created_at,updated_at',
        user_id: `eq.${userId}`,
        status: 'in.(queued,running)',
      });
      return (await rest<JobRow[]>(`jobs?${qs.toString()}`)) ?? [];
    },

    async listRecentMakeReelJobs(userId: string, sinceIso: string): Promise<JobRow[]> {
      const qs = new URLSearchParams({
        select: 'id,user_id,run_id,type,status,created_at',
        user_id: `eq.${userId}`,
        type: 'eq.make_reel',
        status: 'neq.cancelled',
        created_at: `gte.${sinceIso}`,
      });
      return (await rest<JobRow[]>(`jobs?${qs.toString()}`)) ?? [];
    },

    async insertJob(input: {
      user_id: string;
      run_id: string;
      type: string;
      status: string;
    }): Promise<JobRow> {
      const rows = await rest<JobRow[]>('jobs', {
        method: 'POST',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify(input),
      });
      return rows[0];
    },

    async updateJob(jobId: string, patch: Partial<JobRow>): Promise<JobRow> {
      const qs = new URLSearchParams({ id: `eq.${jobId}` });
      const rows = await rest<JobRow[]>(`jobs?${qs.toString()}`, {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          ...patch,
          updated_at: new Date().toISOString(),
        }),
      });
      return rows[0];
    },

    async cancelActiveJobsForRun(
      runId: string,
      userId: string,
      message: string,
    ): Promise<number> {
      const qs = new URLSearchParams({
        run_id: `eq.${runId}`,
        user_id: `eq.${userId}`,
        status: 'in.(queued,running)',
      });
      const updated = await rest<JobRow[]>(`jobs?${qs.toString()}`, {
        method: 'PATCH',
        headers: { Prefer: 'return=representation' },
        body: JSON.stringify({
          status: 'cancelled',
          error: message,
          updated_at: new Date().toISOString(),
        }),
      });
      return Array.isArray(updated) ? updated.length : 0;
    },

    async getCharacterSnapshotForRun(
      runId: string,
      userId: string,
    ): Promise<Array<Record<string, unknown>>> {
      const rcQs = new URLSearchParams({
        select: '*',
        run_id: `eq.${runId}`,
        user_id: `eq.${userId}`,
        order: 'sort_order.asc',
      });
      const rawLinks =
        (await rest<RunCharacterRow[]>(`run_characters?${rcQs.toString()}`)) ?? [];
      const links = rawLinks.filter(
        (l) => l.user_id === undefined || l.user_id === null || l.user_id === userId,
      );
      if (links.length === 0) {
        return [];
      }

      const characterIds = Array.from(
        new Set(links.map((l) => l.character_id).filter(Boolean)),
      );
      if (characterIds.length === 0) {
        return [];
      }

      const inFilter = `in.(${characterIds.join(',')})`;
      const charQs = new URLSearchParams({
        select: '*',
        id: inFilter,
        user_id: `eq.${userId}`,
      });
      const characters = (await rest<CharacterRow[]>(`characters?${charQs.toString()}`)) ?? [];
      const charById = new Map<string, CharacterRow>();
      for (const c of characters) {
        if (c.user_id !== userId) continue;
        charById.set(c.id, c);
      }

      const ownedIds = Array.from(charById.keys());
      let images: CharacterImageRow[] = [];
      if (ownedIds.length > 0) {
        const imgQs = new URLSearchParams({
          select: '*',
          character_id: `in.(${ownedIds.join(',')})`,
          user_id: `eq.${userId}`,
          order: 'sort_order.asc',
        });
        images = (await rest<CharacterImageRow[]>(`character_images?${imgQs.toString()}`)) ?? [];
      }

      const imagesByChar = new Map<string, CharacterImageRow[]>();
      for (const img of images) {
        if (
          img.user_id !== undefined &&
          img.user_id !== null &&
          img.user_id !== userId
        ) {
          continue;
        }
        const storagePath = String(img.storage_path ?? '');
        if (!isSafeUserPath(storagePath, userId)) {
          continue;
        }
        const list = imagesByChar.get(img.character_id) ?? [];
        list.push(img);
        imagesByChar.set(img.character_id, list);
      }

      const snapshot: Array<Record<string, unknown>> = [];
      for (const link of links) {
        const c = charById.get(link.character_id);
        if (!c) continue;
        const charImages = (imagesByChar.get(c.id) ?? []).map((img) => ({
          id: img.id,
          storage_path: String(img.storage_path ?? ''),
          label: img.label ?? '',
          sort_order: img.sort_order ?? 0,
        }));
        snapshot.push({
          id: c.id,
          character_id: c.id,
          name: c.name ?? '',
          description: c.description ?? '',
          sort_order: link.sort_order ?? 0,
          images: charImages,
        });
      }

      return snapshot;
    },
  };
}
