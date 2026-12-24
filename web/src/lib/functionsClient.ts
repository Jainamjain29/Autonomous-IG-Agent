import { supabase } from './supabase';
import type {
  AgentKey,
  ApiKeyMeta,
  JobRecord,
  ProviderChoice,
  QcReport,
  RunRecord,
  WorkerConfig,
} from './types';

const BASE = '/.netlify/functions';

export class FunctionApiError extends Error {
  status: number;
  code?: string;
  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = 'FunctionApiError';
    this.status = status;
    this.code = code;
  }
}

async function getAccessToken(): Promise<string> {
  const { data, error } = await supabase.auth.getSession();
  if (error || !data.session?.access_token) {
    throw new FunctionApiError('Please log in again to continue.', 401, 'unauthorized');
  }
  return data.session.access_token;
}

async function callFunction<T>(
  path: string,
  options: {
    method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
    body?: unknown;
  } = {},
): Promise<T> {
  const token = await getAccessToken();
  const method = options.method ?? 'GET';
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
  };
  let body: string | undefined;
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(options.body);
  }

  let response: Response;
  try {
    response = await fetch(`${BASE}/${path}`, {
      method,
      headers,
      body,
    });
  } catch {
    throw new FunctionApiError(
      'Could not reach the server. Check your internet connection and try again.',
      0,
      'network_error',
    );
  }

  const contentType = response.headers.get('content-type') || '';
  const isJson = contentType.includes('application/json');
  const payload = isJson ? await response.json().catch(() => null) : null;

  if (!response.ok) {
    const errMsg =
      payload && typeof payload === 'object' && 'error' in payload && payload.error
        ? String(payload.error)
        : payload && typeof payload === 'object' && 'message' in payload && payload.message
          ? String(payload.message)
          : response.status === 404
            ? 'Server function is not available yet.'
            : `Request failed (${response.status}).`;
    const errCode =
      payload && typeof payload === 'object' && 'code' in payload && payload.code
        ? String(payload.code)
        : undefined;
    throw new FunctionApiError(errMsg, response.status, errCode);
  }

  if (!isJson || payload === null) {
    throw new FunctionApiError(
      'Server returned an unexpected response.',
      response.status,
      'invalid_response',
    );
  }

  return payload as T;
}

export async function getWorkerConfig(): Promise<WorkerConfig> {
  return callFunction<WorkerConfig>('worker-config', { method: 'GET' });
}

export async function listApiKeys(): Promise<{ keys: ApiKeyMeta[] }> {
  return callFunction<{ keys: ApiKeyMeta[] }>('api-keys', { method: 'GET' });
}

export async function saveApiKey(input: {
  provider: ProviderChoice;
  agent?: AgentKey | null;
  api_key: string;
  base_url?: string;
}): Promise<{ key: ApiKeyMeta }> {
  return callFunction<{ key: ApiKeyMeta }>('api-keys', {
    method: 'PUT',
    body: {
      provider: input.provider,
      agent: input.agent ?? null,
      api_key: input.api_key,
      base_url: input.base_url?.trim() || undefined,
    },
  });
}

export async function deleteApiKey(id: string): Promise<{ ok: true }> {
  const qs = new URLSearchParams({ id }).toString();
  return callFunction<{ ok: true }>(`api-keys?${qs}`, { method: 'DELETE' });
}

export async function testApiKey(input: {
  provider: ProviderChoice;
  agent?: AgentKey | null;
  api_key?: string;
  base_url?: string;
}): Promise<{ ok: boolean; models: string[]; error?: string }> {
  return callFunction<{ ok: boolean; models: string[]; error?: string }>('api-keys', {
    method: 'POST',
    body: {
      action: 'test',
      provider: input.provider,
      agent: input.agent ?? undefined,
      api_key: input.api_key || undefined,
      base_url: input.base_url?.trim() || undefined,
    },
  });
}

export async function startRun(runId: string): Promise<{ run: RunRecord; job?: JobRecord }> {
  return callFunction<{ run: RunRecord; job?: JobRecord }>('start-run', {
    method: 'POST',
    body: { run_id: runId },
  });
}

export async function resumeRun(runId: string): Promise<{ run: RunRecord; job?: JobRecord }> {
  return callFunction<{ run: RunRecord; job?: JobRecord }>('resume-run', {
    method: 'POST',
    body: { run_id: runId },
  });
}

export async function cancelRun(runId: string): Promise<{ run: RunRecord }> {
  return callFunction<{ run: RunRecord }>('cancel-run', {
    method: 'POST',
    body: { run_id: runId },
  });
}

export async function saveRunEdits(input: {
  run_id: string;
  title: string;
  caption: string;
  hashtags: string[];
  script_result?: string;
}): Promise<{ run: RunRecord; qc_report?: QcReport }> {
  return callFunction<{ run: RunRecord; qc_report?: QcReport }>('save-edits', {
    method: 'POST',
    body: input,
  });
}

export async function approveRun(
  runId: string,
): Promise<{ run: RunRecord; approval_hash?: string }> {
  return callFunction<{ run: RunRecord; approval_hash?: string }>('approve-run', {
    method: 'POST',
    body: { run_id: runId },
  });
}

export async function rejectRun(runId: string, reason: string): Promise<{ run: RunRecord }> {
  return callFunction<{ run: RunRecord }>('reject-run', {
    method: 'POST',
    body: { run_id: runId, reason },
  });
}

export async function triggerStaleCheck(): Promise<{ interrupted_count: number }> {
  return callFunction<{ interrupted_count: number }>('stale-check', {
    method: 'POST',
  });
}
