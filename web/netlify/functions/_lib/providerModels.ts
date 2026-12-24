import { defaultDnsLookup, type DnsLookupFn, safeFetch } from './urlSafety';

export type ProviderId =
  | 'gemini'
  | 'openai'
  | 'deepseek'
  | 'claude'
  | 'groq'
  | 'custom';

export const VALID_PROVIDERS: readonly ProviderId[] = [
  'gemini',
  'openai',
  'deepseek',
  'claude',
  'groq',
  'custom',
];

export const VALID_AGENTS = ['content', 'video_gen', 'qc', 'insight'] as const;
export type AgentId = (typeof VALID_AGENTS)[number];

export interface ListProviderModelsInput {
  provider: ProviderId;
  apiKey: string;
  baseUrl?: string | null;
  lookupFn?: DnsLookupFn;
  fetchFn?: typeof fetch;
}

export interface ListProviderModelsResult {
  ok: boolean;
  models: string[];
  error?: string;
  /** True when the failure was a client/SSRF validation error (HTTP 400). */
  validationError?: boolean;
}

export function isValidProvider(value: unknown): value is ProviderId {
  return (
    typeof value === 'string' &&
    (VALID_PROVIDERS as readonly string[]).includes(value)
  );
}

export function isValidAgent(value: unknown): value is AgentId {
  return (
    typeof value === 'string' &&
    (VALID_AGENTS as readonly string[]).includes(value)
  );
}

export function redactSecret(message: string, secret: string): string {
  if (!message) return message;
  let out = message;
  if (secret) {
    out = out.split(secret).join('[REDACTED]');
    const trimmed = secret.trim();
    if (trimmed && trimmed !== secret) {
      out = out.split(trimmed).join('[REDACTED]');
    }
    const encoded = encodeURIComponent(trimmed || secret);
    if (encoded && encoded !== secret && encoded !== trimmed) {
      out = out.split(encoded).join('[REDACTED]');
    }
  }
  return out;
}

function extractModels(provider: ProviderId, payload: unknown): string[] {
  if (!payload || typeof payload !== 'object') return [];
  const obj = payload as Record<string, unknown>;
  const rawList: string[] = [];

  if (provider === 'gemini' && Array.isArray(obj.models)) {
    for (const item of obj.models) {
      if (item && typeof item === 'object' && typeof (item as { name?: unknown }).name === 'string') {
        const name = (item as { name: string }).name.replace(/^models\//, '').trim();
        if (name) rawList.push(name);
      }
    }
  } else if (Array.isArray(obj.data)) {
    for (const item of obj.data) {
      if (item && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string') {
        const id = (item as { id: string }).id.trim();
        if (id) rawList.push(id);
      }
    }
  } else if (Array.isArray(obj.models)) {
    for (const item of obj.models) {
      if (item && typeof item === 'object') {
        const rec = item as { id?: unknown; name?: unknown };
        const id =
          typeof rec.id === 'string'
            ? rec.id.trim()
            : typeof rec.name === 'string'
              ? rec.name.replace(/^models\//, '').trim()
              : '';
        if (id) rawList.push(id);
      }
    }
  }

  return Array.from(new Set(rawList)).sort((a, b) => a.localeCompare(b));
}

function buildCustomModelsUrl(baseUrl: string): string {
  const trimmed = baseUrl.trim().replace(/\/+$/, '');
  return `${trimmed}/models`;
}

/**
 * Make ONE free model-list call to validate an API key and return available model IDs.
 * API keys are always redacted from error strings.
 */
export async function listProviderModels(
  input: ListProviderModelsInput,
): Promise<ListProviderModelsResult> {
  const { provider, apiKey, baseUrl } = input;
  const fetchFn = input.fetchFn ?? fetch;
  const lookupFn = input.lookupFn ?? defaultDnsLookup;

  if (!apiKey || !apiKey.trim()) {
    return { ok: false, models: [], error: 'API key is required.', validationError: true };
  }
  const key = apiKey.trim();

  let res: Response;
  try {
    switch (provider) {
      case 'gemini':
        res = await fetchFn(
          'https://generativelanguage.googleapis.com/v1beta/models?pageSize=200',
          {
            method: 'GET',
            headers: { 'x-goog-api-key': key },
            signal: AbortSignal.timeout(10_000),
          },
        );
        break;
      case 'openai':
        res = await fetchFn('https://api.openai.com/v1/models', {
          method: 'GET',
          headers: { Authorization: `Bearer ${key}` },
          signal: AbortSignal.timeout(10_000),
        });
        break;
      case 'deepseek':
        res = await fetchFn('https://api.deepseek.com/v1/models', {
          method: 'GET',
          headers: { Authorization: `Bearer ${key}` },
          signal: AbortSignal.timeout(10_000),
        });
        break;
      case 'claude':
        res = await fetchFn('https://api.anthropic.com/v1/models', {
          method: 'GET',
          headers: {
            'x-api-key': key,
            'anthropic-version': '2023-06-01',
          },
          signal: AbortSignal.timeout(10_000),
        });
        break;
      case 'groq':
        res = await fetchFn('https://api.groq.com/openai/v1/models', {
          method: 'GET',
          headers: { Authorization: `Bearer ${key}` },
          signal: AbortSignal.timeout(10_000),
        });
        break;
      case 'custom': {
        if (!baseUrl || !baseUrl.trim()) {
          return {
            ok: false,
            models: [],
            error: 'Base URL is required for custom providers.',
            validationError: true,
          };
        }
        try {
          res = await safeFetch(
            buildCustomModelsUrl(baseUrl),
            {
              method: 'GET',
              headers: { Authorization: `Bearer ${key}` },
            },
            lookupFn,
            fetchFn,
          );
        } catch (err) {
          const msg = err instanceof Error ? err.message : 'Invalid custom base URL.';
          const isRedirect = msg.toLowerCase().includes('redirect');
          return {
            ok: false,
            models: [],
            error: redactSecret(msg, key),
            validationError: !isRedirect,
          };
        }
        break;
      }
      default:
        return {
          ok: false,
          models: [],
          error: 'Unsupported provider.',
          validationError: true,
        };
    }
  } catch (err) {
    const raw = err instanceof Error ? err.message : 'Network error';
    return {
      ok: false,
      models: [],
      error: redactSecret(`Could not reach ${provider}: ${raw}`, key),
    };
  }

  if (!res.ok) {
    let bodyText = '';
    try {
      bodyText = (await res.text()).slice(0, 240);
    } catch {
      bodyText = '';
    }
    const safeBody = redactSecret(bodyText, key);
    if (res.status === 401 || res.status === 403) {
      return {
        ok: false,
        models: [],
        error: safeBody
          ? `Provider rejected the API key (HTTP ${res.status}): ${safeBody}`
          : `Provider rejected the API key (HTTP ${res.status}).`,
      };
    }
    return {
      ok: false,
      models: [],
      error: safeBody
        ? `Provider returned HTTP ${res.status}: ${safeBody}`
        : `Provider returned HTTP ${res.status}.`,
    };
  }

  try {
    const payload: unknown = await res.json();
    const models = extractModels(provider, payload);
    return { ok: true, models };
  } catch (err) {
    const raw = err instanceof Error ? err.message : 'Invalid JSON response';
    return {
      ok: false,
      models: [],
      error: redactSecret(`Could not parse model list from ${provider}: ${raw}`, key),
    };
  }
}
