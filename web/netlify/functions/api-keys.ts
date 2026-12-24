import { type AuthenticateFn, authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import { decryptFernet, encryptFernet } from './_lib/fernet';
import {
  type AgentId,
  isValidAgent,
  isValidProvider,
  listProviderModels,
  redactSecret,
} from './_lib/providerModels';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import {
  createSupabaseAdmin,
  stripApiKeySecret,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';
import { defaultDnsLookup, type DnsLookupFn, validateCustomBaseUrl } from './_lib/urlSafety';

export interface ApiKeysDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  lookupFn?: DnsLookupFn;
  fetchFn?: typeof fetch;
}

function normalizeAgent(raw: unknown): { ok: true; agent: AgentId | null } | { ok: false } {
  if (raw === undefined || raw === null || raw === '') {
    return { ok: true, agent: null };
  }
  if (isValidAgent(raw)) {
    return { ok: true, agent: raw };
  }
  return { ok: false };
}

export function createApiKeysHandler(deps: ApiKeysDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));
  const lookupFn = deps.lookupFn ?? defaultDnsLookup;
  const fetchFn = deps.fetchFn ?? fetch;

  return async (req: Request): Promise<Response> => {
    const method = req.method.toUpperCase();
    if (!['GET', 'PUT', 'DELETE', 'POST'].includes(method)) {
      return methodNotAllowed(['GET', 'PUT', 'DELETE', 'POST']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(
      ['SUPABASE_SECRET_KEY', 'SETTINGS_MASTER_KEY'],
      env,
    );
    if (missing.length > 0) {
      return configMissingResponse(missing);
    }

    const config = getConfig(env);
    const supabaseSecretKey = config.supabaseSecretKey!;
    const settingsMasterKey = config.settingsMasterKey!;

    const authenticate =
      deps.authenticate ??
      ((r: Request) =>
        authenticateRequest(r, {
          supabaseUrl: config.supabaseUrl,
          apiKey: supabaseSecretKey,
          fetchFn,
          env,
        }));

    const auth = await authenticate(req);
    if (!auth.ok) return auth.response;

    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);
    const userId = auth.user.id;

    try {
      if (method === 'GET') {
        const rows = await admin.listApiKeys(userId);
        return jsonResponse({ keys: rows.map(stripApiKeySecret) });
      }

      if (method === 'PUT') {
        const body = await readJsonBody<{
          provider?: unknown;
          agent?: unknown;
          api_key?: unknown;
          base_url?: unknown;
        }>(req);
        if (!body) {
          return errorResponse('Invalid JSON request body.', 400);
        }

        if (!isValidProvider(body.provider)) {
          return errorResponse('Please choose a valid AI provider.', 400);
        }
        const provider = body.provider;

        const agentRes = normalizeAgent(body.agent);
        if (!agentRes.ok) {
          return errorResponse('Invalid agent name.', 400);
        }

        if (typeof body.api_key !== 'string' || !body.api_key.trim()) {
          return errorResponse('API key is required.', 400);
        }
        const trimmedKey = body.api_key.trim();

        let normalizedBaseUrl = '';
        if (provider === 'custom') {
          if (typeof body.base_url !== 'string' || !body.base_url.trim()) {
            return errorResponse('Base URL is required for custom providers.', 400);
          }
          try {
            const validated = await validateCustomBaseUrl(body.base_url, lookupFn);
            normalizedBaseUrl = validated.toString().replace(/\/+$/, '');
          } catch (err) {
            const msg = err instanceof Error ? err.message : 'Invalid custom base URL.';
            return errorResponse(msg, 400);
          }
        }

        const ciphertext = encryptFernet(trimmedKey, settingsMasterKey);
        const last4 = trimmedKey.slice(-4);

        const saved = await admin.upsertApiKey({
          user_id: userId,
          provider,
          agent: agentRes.agent,
          ciphertext,
          last4,
          base_url: normalizedBaseUrl,
        });

        return jsonResponse({ key: stripApiKeySecret(saved) }, 200);
      }

      if (method === 'DELETE') {
        let keyId: string | null = null;
        try {
          const url = new URL(req.url);
          const qId = url.searchParams.get('id');
          if (qId && qId.trim()) keyId = qId.trim();
        } catch {
          // Ignore invalid URL parse
        }

        if (!keyId) {
          const body = await readJsonBody<{ id?: unknown }>(req);
          if (body && typeof body.id === 'string' && body.id.trim()) {
            keyId = body.id.trim();
          }
        }

        if (!keyId) {
          return errorResponse('API key id is required.', 400);
        }

        const deleted = await admin.deleteApiKey(userId, keyId);
        if (!deleted) {
          return errorResponse('API key not found.', 404);
        }

        return jsonResponse({ ok: true, deleted: true, id: keyId }, 200);
      }

      // POST: test action
      const body = await readJsonBody<{
        action?: unknown;
        provider?: unknown;
        agent?: unknown;
        api_key?: unknown;
        base_url?: unknown;
      }>(req);
      if (!body) {
        return errorResponse('Invalid JSON request body.', 400);
      }
      if (body.action !== 'test') {
        return errorResponse('Unsupported action.', 400);
      }
      if (!isValidProvider(body.provider)) {
        return errorResponse('Please choose a valid AI provider.', 400);
      }
      const provider = body.provider;

      const agentRes = normalizeAgent(body.agent);
      if (!agentRes.ok) {
        return errorResponse('Invalid agent name.', 400);
      }

      let apiKeyToTest = '';
      let baseUrlToTest: string | null =
        typeof body.base_url === 'string' && body.base_url.trim()
          ? body.base_url.trim()
          : null;

      if (typeof body.api_key === 'string' && body.api_key.trim()) {
        apiKeyToTest = body.api_key.trim();
      } else {
        const stored = await admin.getApiKeyForTest(userId, provider, agentRes.agent);
        if (!stored) {
          return jsonResponse(
            {
              ok: false,
              models: [],
              error: 'No saved API key found for this provider.',
            },
            404,
          );
        }
        try {
          apiKeyToTest = decryptFernet(stored.ciphertext, settingsMasterKey);
        } catch {
          return jsonResponse(
            {
              ok: false,
              models: [],
              error: 'Saved API key could not be decrypted. Please re-enter and save it.',
            },
            500,
          );
        }
        if (!baseUrlToTest && stored.base_url) {
          baseUrlToTest = stored.base_url;
        }
      }

      const result = await listProviderModels({
        provider,
        apiKey: apiKeyToTest,
        baseUrl: baseUrlToTest,
        lookupFn,
        fetchFn,
      });

      const safeError = result.error
        ? redactSecret(result.error, apiKeyToTest)
        : undefined;

      if (!result.ok) {
        return jsonResponse(
          {
            ok: false,
            models: [],
            error: safeError ?? 'Could not verify API key.',
          },
          result.validationError ? 400 : 200,
        );
      }

      return jsonResponse({ ok: true, models: result.models }, 200);
    } catch {
      return errorResponse('Could not process API key request right now.', 500);
    }
  };
}

export default createApiKeysHandler();
