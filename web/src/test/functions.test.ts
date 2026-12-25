// @vitest-environment node
import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';

import { authenticateRequest } from '../../netlify/functions/_lib/auth';
import { decryptFernet, encryptFernet } from '../../netlify/functions/_lib/fernet';
import { dispatchMakeReelWorkflow } from '../../netlify/functions/_lib/github';
import {
  listProviderModels,
  type ProviderId,
  redactSecret,
} from '../../netlify/functions/_lib/providerModels';
import {
  type AgentSettingRow,
  type ApiKeyRow,
  createSupabaseAdmin,
  isSafeUserPath,
  type JobRow,
  type RunRow,
  stripApiKeySecret,
  SupabaseAdminError,
  type SupabaseAdminClient,
} from '../../netlify/functions/_lib/supabaseAdmin';
import {
  checkTextCompliance,
  extractDedupedHashtags,
  mergeTextChecksIntoQcReport,
  runTextQc,
} from '../../netlify/functions/_lib/textQc';
import {
  type DnsLookupFn,
  isBlockedIp,
  safeFetch,
  validateCustomBaseUrl,
} from '../../netlify/functions/_lib/urlSafety';
import { createApiKeysHandler } from '../../netlify/functions/api-keys';
import {
  computeApprovalHash,
  createApproveRunHandler,
} from '../../netlify/functions/approve-run';
import { createCancelRunHandler } from '../../netlify/functions/cancel-run';
import { createRejectRunHandler } from '../../netlify/functions/reject-run';
import { createResumeRunHandler } from '../../netlify/functions/resume-run';
import { createSaveEditsHandler } from '../../netlify/functions/save-edits';
import { createStaleCheckHandler } from '../../netlify/functions/stale-check';
import { createStartRunHandler } from '../../netlify/functions/start-run';
import { createWorkerConfigHandler } from '../../netlify/functions/worker-config';

const REPO_ROOT = path.resolve(process.cwd(), '..');

function makeMasterKey(): string {
  return randomBytes(32)
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_');
}

function makeEnv(overrides: Partial<NodeJS.ProcessEnv> = {}): NodeJS.ProcessEnv {
  return {
    SUPABASE_URL: 'https://mbfjfyesgcaobsupgecf.supabase.co',
    SUPABASE_SECRET_KEY: 'test-supabase-secret-value',
    SETTINGS_MASTER_KEY: makeMasterKey(),
    GITHUB_DISPATCH_TOKEN: 'ghp_test_dispatch_token_value',
    GITHUB_REPO: 'Jainamjain29/Autonomous-IG-Agent',
    GITHUB_WORKFLOW_FILE: 'make-reel.yml',
    GITHUB_REF: 'main',
    ...overrides,
  };
}

function authedAs(userId: string, email = 'user@example.com') {
  return vi.fn(async (req: Request) => {
    const header = req.headers.get('authorization');
    if (!header || !header.startsWith('Bearer ')) {
      return {
        ok: false as const,
        response: new Response(JSON.stringify({ error: 'Unauthorized' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        }),
      };
    }
    return {
      ok: true as const,
      user: { id: userId, email },
    };
  });
}

function jsonReq(
  url: string,
  method: string,
  body?: unknown,
  token = 'valid-token',
): Request {
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  return new Request(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
}

interface MockStore {
  apiKeys: ApiKeyRow[];
  runs: RunRow[];
  agentSettings: AgentSettingRow[];
  jobs: JobRow[];
  characterSnapshots: Record<string, Array<Record<string, unknown>>>;
  staleCount: number;
  insertJobError?: Error;
}

function createMockAdmin(store: MockStore): SupabaseAdminClient & {
  markStaleCalls: number[];
} {
  let seq = 1;
  const markStaleCalls: number[] = [];

  return {
    markStaleCalls,
    async listApiKeys(userId) {
      return store.apiKeys
        .filter((k) => k.user_id === userId)
        .map(stripApiKeySecret);
    },
    async getApiKeyForTest(userId, provider, agent) {
      const exact = store.apiKeys.find(
        (k) => k.user_id === userId && k.provider === provider && k.agent === agent,
      );
      if (exact) return exact;
      if (agent !== null) {
        return (
          store.apiKeys.find(
            (k) => k.user_id === userId && k.provider === provider && k.agent === null,
          ) ?? null
        );
      }
      return null;
    },
    async upsertApiKey(input) {
      const idx = store.apiKeys.findIndex(
        (k) =>
          k.user_id === input.user_id &&
          k.provider === input.provider &&
          k.agent === input.agent,
      );
      const now = new Date().toISOString();
      if (idx >= 0) {
        store.apiKeys[idx] = {
          ...store.apiKeys[idx],
          ciphertext: input.ciphertext,
          last4: input.last4,
          base_url: input.base_url,
          updated_at: now,
        };
        return stripApiKeySecret(store.apiKeys[idx]);
      }
      const row: ApiKeyRow = {
        id: `key-${seq++}`,
        user_id: input.user_id,
        provider: input.provider,
        agent: input.agent,
        ciphertext: input.ciphertext,
        last4: input.last4,
        base_url: input.base_url,
        created_at: now,
        updated_at: now,
      };
      store.apiKeys.push(row);
      return stripApiKeySecret(row);
    },
    async deleteApiKey(userId, keyId) {
      const idx = store.apiKeys.findIndex(
        (k) => k.id === keyId && k.user_id === userId,
      );
      if (idx < 0) return false;
      store.apiKeys.splice(idx, 1);
      return true;
    },
    async getRun(runId, userId) {
      const found = store.runs.find((r) => r.id === runId && r.user_id === userId);
      return found ? { ...found } : null;
    },
    async updateRun(runId, userId, patch) {
      const idx = store.runs.findIndex((r) => r.id === runId && r.user_id === userId);
      if (idx < 0) throw new SupabaseAdminError('Run not found', 404);
      store.runs[idx] = {
        ...store.runs[idx],
        ...patch,
        updated_at: new Date().toISOString(),
      };
      return { ...store.runs[idx] };
    },
    async updateRunIfMatch(runId, userId, match, patch) {
      const idx = store.runs.findIndex((r) => {
        if (r.id !== runId || r.user_id !== userId) return false;
        if (r.status !== match.status) return false;
        if (
          typeof match.updated_at === 'string' &&
          match.updated_at.length > 0 &&
          r.updated_at !== match.updated_at
        ) {
          return false;
        }
        return true;
      });
      if (idx < 0) return null;
      store.runs[idx] = {
        ...store.runs[idx],
        ...patch,
        updated_at: new Date().toISOString(),
      };
      return { ...store.runs[idx] };
    },
    async listAgentSettings(userId) {
      return store.agentSettings.filter((s) => s.user_id === userId);
    },
    async markStaleJobs(staleMinutes) {
      markStaleCalls.push(staleMinutes);
      return store.staleCount;
    },
    async listActiveJobs(userId) {
      return store.jobs.filter(
        (j) => j.user_id === userId && (j.status === 'queued' || j.status === 'running'),
      );
    },
    async listRecentMakeReelJobs(userId, sinceIso) {
      const sinceMs = Date.parse(sinceIso);
      return store.jobs.filter(
        (j) =>
          j.user_id === userId &&
          j.type === 'make_reel' &&
          j.status !== 'cancelled' &&
          Date.parse(j.created_at) >= sinceMs,
      );
    },
    async insertJob(input) {
      if (store.insertJobError) throw store.insertJobError;
      const now = new Date().toISOString();
      const job: JobRow = {
        id: `job-${seq++}`,
        user_id: input.user_id,
        run_id: input.run_id,
        type: input.type,
        status: input.status,
        created_at: now,
        updated_at: now,
      };
      store.jobs.push(job);
      return { ...job };
    },
    async updateJob(jobId, patch) {
      const idx = store.jobs.findIndex((j) => j.id === jobId);
      if (idx < 0) throw new SupabaseAdminError('Job not found', 404);
      store.jobs[idx] = { ...store.jobs[idx], ...patch };
      return { ...store.jobs[idx] };
    },
    async cancelActiveJobsForRun(runId, userId, message) {
      let count = 0;
      for (const job of store.jobs) {
        if (
          job.run_id === runId &&
          job.user_id === userId &&
          (job.status === 'queued' || job.status === 'running')
        ) {
          job.status = 'cancelled';
          job.error = message;
          count++;
        }
      }
      return count;
    },
    async getCharacterSnapshotForRun(runId, userId) {
      const entries = store.characterSnapshots[runId];
      if (!Array.isArray(entries)) return [];
      return entries
        .filter(
          (c) =>
            c.user_id === undefined || c.user_id === null || c.user_id === userId,
        )
        .map((c) => {
          const rawImages = Array.isArray(c.images)
            ? (c.images as Array<Record<string, unknown>>)
            : [];
          const safeImages = rawImages.filter((img) => {
            if (
              img.user_id !== undefined &&
              img.user_id !== null &&
              img.user_id !== userId
            ) {
              return false;
            }
            return isSafeUserPath(String(img.storage_path ?? ''), userId);
          });
          return { ...c, images: safeImages };
        });
    },
  };
}

const publicDns: DnsLookupFn = async () => [{ address: '93.184.216.34', family: 4 }];

describe('Fernet crypto (spec + Python interop)', () => {
  it('round-trips ASCII, UTF-8, and empty strings', () => {
    const key = makeMasterKey();
    for (const msg of ['', 'sk-test-123456', 'hello 🌍 namaste नमस्ते']) {
      const token = encryptFernet(msg, key, 1700000000);
      expect(token.endsWith('=') || token.length % 4 === 0).toBe(true);
      expect(decryptFernet(token, key)).toBe(msg);
    }
  });

  it('rejects tampered tokens, wrong version, wrong key, and expired TTL', () => {
    const key1 = makeMasterKey();
    const key2 = makeMasterKey();
    const iv = randomBytes(16);
    const token = encryptFernet('secret-value', key1, 1700000000, iv);

    expect(() => decryptFernet(token, key2)).toThrow();

    const raw = Buffer.from(token.replace(/-/g, '+').replace(/_/g, '/'), 'base64');
    // Flip a byte in ciphertext/HMAC
    const badHmac = Buffer.from(raw);
    badHmac[badHmac.length - 1] ^= 0xff;
    const badHmacToken = badHmac.toString('base64').replace(/\+/g, '-').replace(/\//g, '_');
    expect(() => decryptFernet(badHmacToken, key1)).toThrow();

    // Wrong version
    const badVer = Buffer.from(raw);
    badVer[0] = 0x81;
    const badVerToken = badVer.toString('base64').replace(/\+/g, '-').replace(/\//g, '_');
    expect(() => decryptFernet(badVerToken, key1)).toThrow();

    // Truncated
    expect(() => decryptFernet('AAAA', key1)).toThrow();

    // Expired TTL
    expect(() => decryptFernet(token, key1, 60, 1700000061)).toThrow();
    expect(decryptFernet(token, key1, 60, 1700000030)).toBe('secret-value');
    // Far future clock skew (>60s)
    expect(() => decryptFernet(token, key1, 60, 1699999900)).toThrow();
  });

  it('interoperates byte-for-byte with Python core/settings/crypto.py', () => {
    const key = makeMasterKey();
    const secret = 'AIzaSy_cross_lang_test_key_🔥_9876';
    const tsToken = encryptFernet(secret, key);

    const pyDecrypt = execFileSync(
      'python3',
      [
        '-c',
        `import sys; sys.path.insert(0, ${JSON.stringify(REPO_ROOT)}); from core.settings.crypto import decrypt; print(decrypt(sys.argv[1], master_key=sys.argv[2]), end="")`,
        tsToken,
        key,
      ],
      { encoding: 'utf8' },
    );
    expect(pyDecrypt).toBe(secret);

    const pyToken = execFileSync(
      'python3',
      [
        '-c',
        `import sys; sys.path.insert(0, ${JSON.stringify(REPO_ROOT)}); from core.settings.crypto import encrypt; print(encrypt(sys.argv[1], master_key=sys.argv[2]), end="")`,
        'py_secret_key_✓_4321',
        key,
      ],
      { encoding: 'utf8' },
    );
    expect(decryptFernet(pyToken, key)).toBe('py_secret_key_✓_4321');
  });
});

describe('URL safety & SSRF defenses', () => {
  it('blocks private, loopback, metadata, multicast, CGNAT, and IPv4-mapped IPv6 addresses', () => {
    const blocked = [
      '0.0.0.0',
      '10.0.0.1',
      '10.255.255.255',
      '100.64.0.1',
      '100.127.255.254',
      '127.0.0.1',
      '127.1.2.3',
      '169.254.169.254',
      '172.16.0.1',
      '172.31.255.255',
      '192.168.1.10',
      '224.0.0.1',
      '255.255.255.255',
      '::',
      '::1',
      'fe80::1',
      'fd00:ec2::254',
      'fc00::1',
      'ff02::1',
      '::ffff:127.0.0.1',
      '::ffff:169.254.169.254',
      '::ffff:10.0.0.5',
      '::ffff:7f00:1',
    ];
    for (const ip of blocked) {
      expect(isBlockedIp(ip), `expected ${ip} to be blocked`).toBe(true);
    }
    expect(isBlockedIp('93.184.216.34')).toBe(false);
    expect(isBlockedIp('2606:2800:220:1:248:1893:25c8:1946')).toBe(false);
  });

  it('validates custom base URLs and blocks DNS rebinding', async () => {
    await expect(validateCustomBaseUrl('http://api.example.com/v1', publicDns)).rejects.toThrow(/https/);
    await expect(
      validateCustomBaseUrl('https://user:pass@api.example.com/v1', publicDns),
    ).rejects.toThrow(/credentials/);
    await expect(validateCustomBaseUrl('https://localhost/v1', publicDns)).rejects.toThrow();
    await expect(
      validateCustomBaseUrl('https://metadata.google.internal/computeMetadata/v1', publicDns),
    ).rejects.toThrow();
    await expect(validateCustomBaseUrl('https://127.0.0.1/v1', publicDns)).rejects.toThrow();
    await expect(validateCustomBaseUrl('https://[::1]/v1', publicDns)).rejects.toThrow();
    await expect(
      validateCustomBaseUrl('https://[::ffff:127.0.0.1]/v1', publicDns),
    ).rejects.toThrow();

    // Mixed DNS record (public + private) must be rejected
    const mixedDns: DnsLookupFn = async () => [
      { address: '93.184.216.34', family: 4 },
      { address: '10.0.0.8', family: 4 },
    ];
    await expect(validateCustomBaseUrl('https://rebind.example.com/v1', mixedDns)).rejects.toThrow();

    const ok = await validateCustomBaseUrl('https://api.example.com/v1', publicDns);
    expect(ok.hostname).toBe('api.example.com');
  });

  it('safeFetch enforces manual redirects and blocks 3xx responses', async () => {
    const redirectFetch = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
      expect(init?.redirect).toBe('manual');
      return new Response('', {
        status: 302,
        headers: { Location: 'http://169.254.169.254/latest/meta-data' },
      });
    }) as unknown as typeof fetch;

    await expect(
      safeFetch('https://api.example.com/v1/models', {}, publicDns, redirectFetch),
    ).rejects.toThrow(/redirect/i);

    const okFetch = vi.fn(async () => new Response(JSON.stringify({ data: [] }), { status: 200 })) as unknown as typeof fetch;
    const res = await safeFetch('https://api.example.com/v1/models', {}, publicDns, okFetch);
    expect(res.status).toBe(200);
  });
});

describe('auth & providerModels & textQc & github helpers', () => {
  it('authenticateRequest verifies bearer token with Supabase /auth/v1/user', async () => {
    const mockFetch = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      expect(String(url)).toBe('https://mbfjfyesgcaobsupgecf.supabase.co/auth/v1/user');
      expect((init?.headers as Record<string, string>).Authorization).toBe('Bearer jwt-123');
      return new Response(JSON.stringify({ id: 'user-abc', email: 'a@b.com' }), { status: 200 });
    }) as unknown as typeof fetch;

    const missing = await authenticateRequest(new Request('https://x.test/api'), { fetchFn: mockFetch });
    expect(missing.ok).toBe(false);

    const ok = await authenticateRequest(
      new Request('https://x.test/api', { headers: { Authorization: 'Bearer jwt-123' } }),
      { fetchFn: mockFetch, env: makeEnv() },
    );
    expect(ok.ok).toBe(true);
    if (ok.ok) {
      expect(ok.user).toEqual({ id: 'user-abc', email: 'a@b.com' });
    }
  });

  it('providerModels calls the right endpoint per provider and redacts secrets on error', async () => {
    const cases: Array<{ provider: ProviderId; expectedUrl: string; payload: unknown; expectedModels: string[] }> = [
      {
        provider: 'gemini',
        expectedUrl: 'https://generativelanguage.googleapis.com/v1beta/models?pageSize=200',
        payload: { models: [{ name: 'models/gemini-2.5-flash' }] },
        expectedModels: ['gemini-2.5-flash'],
      },
      {
        provider: 'openai',
        expectedUrl: 'https://api.openai.com/v1/models',
        payload: { data: [{ id: 'gpt-4o-mini' }] },
        expectedModels: ['gpt-4o-mini'],
      },
      {
        provider: 'deepseek',
        expectedUrl: 'https://api.deepseek.com/v1/models',
        payload: { data: [{ id: 'deepseek-chat' }] },
        expectedModels: ['deepseek-chat'],
      },
      {
        provider: 'claude',
        expectedUrl: 'https://api.anthropic.com/v1/models',
        payload: { data: [{ id: 'claude-sonnet-4-5' }] },
        expectedModels: ['claude-sonnet-4-5'],
      },
      {
        provider: 'groq',
        expectedUrl: 'https://api.groq.com/openai/v1/models',
        payload: { data: [{ id: 'llama-3.3-70b-versatile' }] },
        expectedModels: ['llama-3.3-70b-versatile'],
      },
      {
        provider: 'custom',
        expectedUrl: 'https://llm.example.com/v1/models',
        payload: { data: [{ id: 'custom-model' }] },
        expectedModels: ['custom-model'],
      },
    ];

    for (const c of cases) {
      const fetchFn = vi.fn(async (url: string | URL | Request) => {
        expect(String(url)).toBe(c.expectedUrl);
        return new Response(JSON.stringify(c.payload), { status: 200 });
      }) as unknown as typeof fetch;

      const res = await listProviderModels({
        provider: c.provider,
        apiKey: 'secret-key-xyz',
        baseUrl: c.provider === 'custom' ? 'https://llm.example.com/v1/' : undefined,
        lookupFn: publicDns,
        fetchFn,
      });
      expect(res.ok).toBe(true);
      expect(res.models).toEqual(c.expectedModels);
    }

    const secret = 'sk-super-secret-leak-me';
    const failFetch = vi.fn(
      async () => new Response(`Invalid API key: ${secret}`, { status: 401 }),
    ) as unknown as typeof fetch;
    const errRes = await listProviderModels({
      provider: 'openai',
      apiKey: secret,
      fetchFn: failFetch,
    });
    expect(errRes.ok).toBe(false);
    expect(errRes.error).not.toContain(secret);
    expect(errRes.error).toContain('[REDACTED]');
    expect(redactSecret(`boom ${secret}`, secret)).toBe('boom [REDACTED]');
  });

  it('textQc mirrors Python rules and merges while preserving video checks', () => {
    expect(extractDedupedHashtags('Nice #Reel #ai', ['#AI', 'tech'])).toEqual([
      '#AI',
      '#tech',
      '#Reel',
    ]);

    const okReport = runTextQc(
      {
        title: 'Great Short',
        caption: 'Short hook\nBody text.',
        hashtags: ['#one', '#two', '#three'],
      },
      ['instagram', 'youtube'],
    );
    expect(okReport.passed).toBe(true);
    expect(okReport.blockers).toEqual([]);
    expect(okReport.warnings).toEqual([]);

    const badReport = runTextQc(
      {
        title: 'A'.repeat(101),
        caption: 'H'.repeat(130) + '\n' + 'B'.repeat(2200),
        hashtags: ['#1', '#2', '#3', '#4', '#5', '#6'],
      },
      ['instagram', 'youtube'],
    );
    expect(badReport.passed).toBe(false);
    expect(badReport.blockers.length).toBe(3); // ig cap len, ig max hashtags, yt title len
    expect(badReport.warnings.length).toBe(1); // hook length

    const merged = mergeTextChecksIntoQcReport(
      {
        passed: false,
        video_sha256: 'abc123',
        checks: [
          { name: 'video_aspect_ratio', passed: true, severity: 'blocker', detail: '9:16 ok' },
          { name: 'text_instagram_caption_present', passed: false, severity: 'blocker', detail: 'old' },
        ],
      },
      checkTextCompliance({ caption: 'Fixed caption #a #b #c' }, ['instagram']),
    );
    expect(merged.passed).toBe(true);
    expect(merged.video_sha256).toBe('abc123');
    expect(merged.checks.some((c) => c.name === 'video_aspect_ratio')).toBe(true);
    expect(
      merged.checks.filter((c) => c.name === 'text_instagram_caption_present').length,
    ).toBe(1);
  });

  it('dispatchMakeReelWorkflow sends only job_id and redacts dispatch token', async () => {
    const fetchFn = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      expect(String(url)).toBe(
        'https://api.github.com/repos/Jainamjain29/Autonomous-IG-Agent/actions/workflows/make-reel.yml/dispatches',
      );
      const parsed = JSON.parse(String(init?.body));
      expect(parsed).toEqual({ ref: 'main', inputs: { job_id: 'job-99' } });
      return new Response(null, { status: 204 });
    }) as unknown as typeof fetch;

    const ok = await dispatchMakeReelWorkflow(
      'job-99',
      {
        githubDispatchToken: 'ghp_secret',
        githubRepo: 'Jainamjain29/Autonomous-IG-Agent',
        githubWorkflowFile: 'make-reel.yml',
        githubRef: 'main',
      },
      fetchFn,
    );
    expect(ok).toEqual({ ok: true });
  });
});

describe('worker-config endpoint', () => {
  it('returns missing secret names only, never values', async () => {
    const secretVal = 'TOP_SECRET_VALUE_SHOULD_NEVER_APPEAR';
    const handler = createWorkerConfigHandler({
      env: { SUPABASE_SECRET_KEY: secretVal },
    });
    const res = await handler(new Request('https://studio.test/.netlify/functions/worker-config'));
    expect(res.status).toBe(200);
    const text = await res.text();
    expect(text).not.toContain(secretVal);
    expect(JSON.parse(text)).toEqual({
      configured: false,
      missing: ['SETTINGS_MASTER_KEY', 'GITHUB_DISPATCH_TOKEN'],
    });

    const fullHandler = createWorkerConfigHandler({ env: makeEnv() });
    const fullRes = await fullHandler(
      new Request('https://studio.test/.netlify/functions/worker-config'),
    );
    expect(await fullRes.json()).toEqual({ configured: true, missing: [] });
  });
});

describe('api-keys endpoint', () => {
  it('returns 503 when required secrets are missing', async () => {
    const handler = createApiKeysHandler({ env: {} });
    const res = await handler(jsonReq('https://studio.test/api-keys', 'GET'));
    expect(res.status).toBe(503);
    const json = (await res.json()) as { error: string; missing: string[] };
    expect(json.error).toBe('Server configuration missing');
    expect(json.missing).toEqual(['SUPABASE_SECRET_KEY', 'SETTINGS_MASTER_KEY']);
  });

  it('requires auth, encrypts on PUT, never leaks ciphertext, enforces ownership & SSRF', async () => {
    const env = makeEnv();
    const store: MockStore = {
      apiKeys: [],
      runs: [],
      agentSettings: [],
      jobs: [],
      characterSnapshots: {},
      staleCount: 0,
    };
    const admin = createMockAdmin(store);
    const userAHandler = createApiKeysHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => admin,
      lookupFn: publicDns,
    });

    // Unauthenticated
    const unauth = await userAHandler(jsonReq('https://studio.test/api-keys', 'GET', undefined, ''));
    expect(unauth.status).toBe(401);

    // PUT valid Gemini key
    const putRes = await userAHandler(
      jsonReq('https://studio.test/api-keys', 'PUT', {
        provider: 'gemini',
        agent: 'content',
        api_key: 'AIzaTestKey1234',
      }),
    );
    expect(putRes.status).toBe(200);
    const putText = await putRes.text();
    expect(putText).not.toContain('AIzaTestKey1234');
    expect(putText).not.toContain('ciphertext');
    const putJson = JSON.parse(putText);
    expect(putJson.key.last4).toBe('1234');
    expect(store.apiKeys).toHaveLength(1);
    expect(decryptFernet(store.apiKeys[0].ciphertext, env.SETTINGS_MASTER_KEY!)).toBe(
      'AIzaTestKey1234',
    );

    // GET lists metadata only for authenticated user
    const getRes = await userAHandler(jsonReq('https://studio.test/api-keys', 'GET'));
    const getText = await getRes.text();
    expect(getText).not.toContain('ciphertext');
    expect(getText).not.toContain('AIzaTestKey1234');
    expect(JSON.parse(getText).keys).toHaveLength(1);

    // Custom SSRF URL blocked
    const ssrfRes = await userAHandler(
      jsonReq('https://studio.test/api-keys', 'PUT', {
        provider: 'custom',
        api_key: 'sk-custom',
        base_url: 'https://169.254.169.254/latest',
      }),
    );
    expect(ssrfRes.status).toBe(400);

    // Cross-user DELETE denied
    const userBHandler = createApiKeysHandler({
      env,
      authenticate: authedAs('user-b'),
      createAdmin: () => admin,
      lookupFn: publicDns,
    });
    const delOther = await userBHandler(
      jsonReq(`https://studio.test/api-keys?id=${putJson.key.id}`, 'DELETE'),
    );
    expect(delOther.status).toBe(404);
    expect(store.apiKeys).toHaveLength(1);

    // POST test using stored encrypted key
    const mockFetch = vi.fn(async () =>
      new Response(JSON.stringify({ models: [{ name: 'models/gemini-2.5-pro' }] }), {
        status: 200,
      }),
    ) as unknown as typeof fetch;
    const testHandler = createApiKeysHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => admin,
      lookupFn: publicDns,
      fetchFn: mockFetch,
    });
    const testRes = await testHandler(
      jsonReq('https://studio.test/api-keys', 'POST', {
        action: 'test',
        provider: 'gemini',
        agent: 'content',
      }),
    );
    expect(testRes.status).toBe(200);
    expect(await testRes.json()).toEqual({ ok: true, models: ['gemini-2.5-pro'] });

    // Owner DELETE succeeds
    const delOwn = await userAHandler(
      jsonReq(`https://studio.test/api-keys?id=${putJson.key.id}`, 'DELETE'),
    );
    expect(delOwn.status).toBe(200);
    expect(store.apiKeys).toHaveLength(0);
  });
});

describe('run lifecycle endpoints', () => {
  function baseStore(overrides: Partial<MockStore> = {}): MockStore {
    return {
      apiKeys: [
        {
          id: 'k1',
          user_id: 'user-a',
          provider: 'gemini',
          agent: null,
          ciphertext: 'enc',
          last4: '1111',
          base_url: '',
          created_at: '2026-12-24T00:00:00.000Z',
          updated_at: '2026-12-24T00:00:00.000Z',
        },
      ],
      runs: [
        {
          id: 'run-1',
          user_id: 'user-a',
          mode: 'topic',
          topic: 'AI trends',
          platforms: ['instagram', 'youtube'],
          video_engine: 'ai_code',
          status: 'DRAFT',
        },
      ],
      agentSettings: [],
      jobs: [],
      characterSnapshots: {
        'run-1': [{ id: 'char-1', name: 'Ava', description: '', images: [] }],
      },
      staleCount: 0,
      ...overrides,
    };
  }

  it('start-run enforces missing keys, active job limit, 3/day limit, double-tap race, freezes snapshot, dispatches job_id only', async () => {
    const env = makeEnv();

    // Missing API key -> 400
    const noKeyStore = baseStore({ apiKeys: [] });
    const noKeyHandler = createStartRunHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(noKeyStore),
      dispatchWorkflow: vi.fn(),
    });
    const noKeyRes = await noKeyHandler(
      jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
    );
    expect(noKeyRes.status).toBe(400);
    expect(((await noKeyRes.json()) as { error: string }).error).toMatch(/gemini/i);

    // 1 active job -> 409
    const activeStore = baseStore({
      jobs: [
        {
          id: 'job-active',
          user_id: 'user-a',
          run_id: 'run-other',
          type: 'make_reel',
          status: 'running',
          created_at: new Date().toISOString(),
        },
      ],
    });
    const activeHandler = createStartRunHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(activeStore),
      dispatchWorkflow: vi.fn(),
    });
    expect(
      (await activeHandler(jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }))).status,
    ).toBe(409);

    // 3 new Reels/day -> 429
    const nowIso = new Date().toISOString();
    const limitStore = baseStore({
      jobs: [
        { id: 'j1', user_id: 'user-a', run_id: 'r1', type: 'make_reel', status: 'succeeded', created_at: nowIso },
        { id: 'j2', user_id: 'user-a', run_id: 'r2', type: 'make_reel', status: 'failed', created_at: nowIso },
        { id: 'j3', user_id: 'user-a', run_id: 'r3', type: 'make_reel', status: 'succeeded', created_at: nowIso },
      ],
    });
    const limitHandler = createStartRunHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(limitStore),
      dispatchWorkflow: vi.fn(),
    });
    expect(
      (await limitHandler(jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }))).status,
    ).toBe(429);

    // Double-tap 23505 race -> 409
    const raceStore = baseStore({
      insertJobError: new SupabaseAdminError('duplicate key', 409, '23505'),
    });
    const raceHandler = createStartRunHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(raceStore),
      dispatchWorkflow: vi.fn(),
    });
    expect(
      (await raceHandler(jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }))).status,
    ).toBe(409);

    // Happy path freezes character_snapshot and calls dispatch
    const happyStore = baseStore();
    const happyAdmin = createMockAdmin(happyStore);
    const dispatch = vi.fn(async () => ({ ok: true as const }));
    const happyHandler = createStartRunHandler({
      env,
      authenticate: authedAs('user-a'),
      createAdmin: () => happyAdmin,
      dispatchWorkflow: dispatch,
    });
    const okRes = await happyHandler(
      jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
    );
    expect(okRes.status).toBe(200);
    const okJson = (await okRes.json()) as { status: string; run: { status: string }; job: { id: string }; job_id: string };
    expect(okJson.status).toBe('QUEUED');
    expect(okJson.run.status).toBe('QUEUED');
    expect(okJson.job.id).toBe(okJson.job_id);
    expect(happyAdmin.markStaleCalls).toEqual([10]);
    expect(happyStore.runs[0].status).toBe('QUEUED');
    expect(happyStore.runs[0].character_snapshot).toEqual([
      { id: 'char-1', name: 'Ava', description: '', images: [] },
    ]);
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(dispatch).toHaveBeenCalledWith(okJson.job_id, expect.any(Object));
  });

  it('start-run marks job and run FAILED if GitHub dispatch fails', async () => {
    const store = baseStore();
    const handler = createStartRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
      dispatchWorkflow: async () => ({ ok: false, status: 500, error: 'GitHub unavailable' }),
    });
    const res = await handler(
      jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
    );
    expect(res.status).toBe(502);
    expect(store.runs[0].status).toBe('FAILED');
    expect(store.jobs[0].status).toBe('failed');
  });

  it('resume-run bypasses daily 3-Reel limit', async () => {
    const nowIso = new Date().toISOString();
    const store = baseStore({
      runs: [
        {
          id: 'run-failed',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'FAILED',
        },
      ],
      jobs: [
        { id: 'j1', user_id: 'user-a', run_id: 'r1', type: 'make_reel', status: 'completed', created_at: nowIso },
        { id: 'j2', user_id: 'user-a', run_id: 'r2', type: 'make_reel', status: 'completed', created_at: nowIso },
        { id: 'j3', user_id: 'user-a', run_id: 'r3', type: 'make_reel', status: 'failed', created_at: nowIso },
      ],
    });
    const handler = createResumeRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
      dispatchWorkflow: async () => ({ ok: true }),
    });
    const res = await handler(
      jsonReq('https://studio.test/resume-run', 'POST', { run_id: 'run-failed' }),
    );
    expect(res.status).toBe(200);
    expect(store.runs[0].status).toBe('QUEUED');
  });

  it('cancel-run marks active job and run cancelled', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-q',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'RUNNING',
        },
      ],
      jobs: [
        {
          id: 'job-q',
          user_id: 'user-a',
          run_id: 'run-q',
          type: 'make_reel',
          status: 'running',
          created_at: new Date().toISOString(),
        },
      ],
    });
    const handler = createCancelRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
    });
    const res = await handler(
      jsonReq('https://studio.test/cancel-run', 'POST', { run_id: 'run-q' }),
    );
    expect(res.status).toBe(200);
    expect(store.jobs[0].status).toBe('cancelled');
    expect(store.runs[0].status).toBe('CANCELLED');
  });

  it('save-edits re-runs text QC, preserves video checks, and revokes prior approval', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-edit',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram', 'youtube'],
          video_engine: 'ai_code',
          status: 'APPROVED',
          approval_hash: 'old-hash',
          approved_at: '2026-12-24T01:00:00.000Z',
          qc_report: {
            passed: true,
            blockers: [],
            warnings: [],
            video_sha256: 'vid-sha-1',
            checks: [
              { name: 'video_duration', passed: true, severity: 'blocker', detail: '30s ok' },
            ],
          },
        },
      ],
    });
    const handler = createSaveEditsHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
    });
    const res = await handler(
      jsonReq('https://studio.test/save-edits', 'POST', {
        run_id: 'run-edit',
        title: 'Updated title',
        caption: 'Updated hook line',
        hashtags: ['#AI', 'ai', '#Reels', '#Tech'],
      }),
    );
    expect(res.status).toBe(200);
    const json = (await res.json()) as { approval_revoked: boolean };
    expect(json.approval_revoked).toBe(true);
    expect(store.runs[0].status).toBe('PENDING_APPROVAL');
    expect(store.runs[0].approval_hash).toBe('');
    expect(store.runs[0].approved_at).toBeNull();
    expect(store.runs[0].hashtags).toEqual(['#AI', '#Reels', '#Tech']);
    expect(store.runs[0].qc_report?.passed).toBe(true);
    expect(store.runs[0].qc_report?.video_sha256).toBe('vid-sha-1');
    expect(
      store.runs[0].qc_report?.checks.some((c) => c.name === 'video_duration'),
    ).toBe(true);
  });

  it('approve-run computes deterministic hash and rejects failed QC', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-ok',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'PENDING_APPROVAL',
          video_path: 'user-a/run-ok/final.mp4',
          title: 'My Reel',
          caption: 'Hook #a #b #c',
          hashtags: ['#a', '#b', '#c'],
          script_result: { scenes: [] },
          qc_report: {
            passed: true,
            blockers: [],
            warnings: [],
            video_sha256: 'deadbeef',
            checks: [],
          },
        },
        {
          id: 'run-bad',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'PENDING_APPROVAL',
          qc_report: {
            passed: false,
            blockers: ['Missing caption'],
            warnings: [],
            checks: [
              { name: 'text_instagram_caption_present', passed: false, severity: 'blocker', detail: 'Missing caption' },
            ],
          },
        },
      ],
    });
    const handler = createApproveRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
      now: () => new Date('2026-12-24T10:00:00.000Z'),
    });

    const badRes = await handler(
      jsonReq('https://studio.test/approve-run', 'POST', { run_id: 'run-bad' }),
    );
    expect(badRes.status).toBe(400);

    const okRes = await handler(
      jsonReq('https://studio.test/approve-run', 'POST', { run_id: 'run-ok' }),
    );
    expect(okRes.status).toBe(200);
    const json = (await okRes.json()) as { approval_hash: string };
    const expectedHash = computeApprovalHash({
      video_path: 'user-a/run-ok/final.mp4',
      video_sha256: 'deadbeef',
      title: 'My Reel',
      caption: 'Hook #a #b #c',
      hashtags: ['#a', '#b', '#c'],
      script_result: { scenes: [] },
    });
    expect(json.approval_hash).toBe(expectedHash);
    expect(store.runs[0].status).toBe('APPROVED');
    expect(store.runs[0].approved_at).toBe('2026-12-24T10:00:00.000Z');
  });

  it('reject-run requires a reason and clears approval', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-rej',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'APPROVED',
          approval_hash: 'some-hash',
          approved_at: '2026-12-24T01:00:00.000Z',
        },
      ],
    });
    const handler = createRejectRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(store),
    });

    expect(
      (await handler(jsonReq('https://studio.test/reject-run', 'POST', { run_id: 'run-rej', reason: '   ' }))).status,
    ).toBe(400);

    const res = await handler(
      jsonReq('https://studio.test/reject-run', 'POST', {
        run_id: 'run-rej',
        reason: 'Hook needs work',
      }),
    );
    expect(res.status).toBe(200);
    expect(store.runs[0].status).toBe('REJECTED');
    expect(store.runs[0].rejected_reason).toBe('Hook needs work');
    expect(store.runs[0].approval_hash).toBe('');
    expect(store.runs[0].approved_at).toBeNull();
  });

  it('stale-check requires auth and returns interrupted_count', async () => {
    const store = baseStore({ staleCount: 2 });
    const admin = createMockAdmin(store);
    const handler = createStaleCheckHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => admin,
    });

    expect(
      (await handler(jsonReq('https://studio.test/stale-check', 'POST', {}, ''))).status,
    ).toBe(401);

    const res = await handler(jsonReq('https://studio.test/stale-check', 'POST', {}));
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ interrupted_count: 2 });
    expect(admin.markStaleCalls).toEqual([10]);
  });
});

describe('PROMPT 6B security & optimistic concurrency hardening', () => {
  function baseStore(overrides: Partial<MockStore> = {}): MockStore {
    return {
      apiKeys: [
        {
          id: 'k1',
          user_id: 'user-a',
          provider: 'gemini',
          agent: null,
          ciphertext: 'enc',
          last4: '1111',
          base_url: '',
          created_at: '2026-12-24T00:00:00.000Z',
          updated_at: '2026-12-24T00:00:00.000Z',
        },
      ],
      runs: [
        {
          id: 'run-1',
          user_id: 'user-a',
          mode: 'topic',
          topic: 'AI trends',
          platforms: ['instagram', 'youtube'],
          video_engine: 'ai_code',
          status: 'DRAFT',
          updated_at: '2026-12-24T09:00:00.000Z',
        },
      ],
      agentSettings: [],
      jobs: [],
      characterSnapshots: {},
      staleCount: 0,
      ...overrides,
    };
  }

  it('isSafeUserPath enforces strict per-user prefix and rejects traversal/control chars', () => {
    expect(isSafeUserPath('user-1/video.mp4', 'user-1')).toBe(true);
    expect(isSafeUserPath('user-1/sub/img.png', 'user-1')).toBe(true);

    expect(isSafeUserPath('', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1/video.mp4', '')).toBe(false);
    expect(isSafeUserPath(' user-1/video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1/video.mp4 ', 'user-1')).toBe(false);
    expect(isSafeUserPath('/user-1/video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1/../user-2/video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1//video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1\\video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1/video\0.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-1/', 'user-1')).toBe(false);
    expect(isSafeUserPath('user-10/video.mp4', 'user-1')).toBe(false);
    expect(isSafeUserPath('other-user/video.mp4', 'user-1')).toBe(false);
  });

  it('createSupabaseAdmin.updateRunIfMatch sends status/updated_at filters and returns null on 0 rows', async () => {
    const urls: string[] = [];
    const fetchFn = vi.fn(async (url: string | URL | Request) => {
      urls.push(String(url));
      return new Response(JSON.stringify([]), { status: 200 });
    }) as unknown as typeof fetch;

    const admin = createSupabaseAdmin(
      'https://example.supabase.co',
      'secret',
      fetchFn,
    );
    const res1 = await admin.updateRunIfMatch(
      'run-1',
      'user-a',
      { status: 'PENDING_APPROVAL', updated_at: '2026-12-24T09:00:00+00:00' },
      { status: 'APPROVED' },
    );
    expect(res1).toBeNull();
    const u1 = new URL(urls[0]);
    expect(u1.pathname).toBe('/rest/v1/runs');
    expect(u1.searchParams.get('id')).toBe('eq.run-1');
    expect(u1.searchParams.get('user_id')).toBe('eq.user-a');
    expect(u1.searchParams.get('status')).toBe('eq.PENDING_APPROVAL');
    expect(u1.searchParams.get('updated_at')).toBe('eq.2026-12-24T09:00:00+00:00');

    const res2 = await admin.updateRunIfMatch(
      'run-1',
      'user-a',
      { status: 'DRAFT' },
      { status: 'QUEUED' },
    );
    expect(res2).toBeNull();
    const u2 = new URL(urls[1]);
    expect(u2.searchParams.get('status')).toBe('eq.DRAFT');
    expect(u2.searchParams.has('updated_at')).toBe(false);
  });

  it('getCharacterSnapshotForRun filters by user_id in queries and JS and drops unsafe image paths', async () => {
    const urls: string[] = [];
    const fetchFn = vi.fn(async (url: string | URL | Request) => {
      const s = String(url);
      urls.push(s);
      if (s.includes('/rest/v1/run_characters?')) {
        return new Response(
          JSON.stringify([
            { run_id: 'run-1', user_id: 'user-a', character_id: 'char-a', sort_order: 1 },
            { run_id: 'run-1', user_id: 'user-b', character_id: 'char-b', sort_order: 2 },
            { run_id: 'run-1', character_id: 'char-legacy', sort_order: 3 },
          ]),
          { status: 200 },
        );
      }
      if (s.includes('/rest/v1/characters?')) {
        return new Response(
          JSON.stringify([
            { id: 'char-a', user_id: 'user-a', name: 'Alice', description: 'Owner' },
            { id: 'char-b', user_id: 'user-b', name: 'Bob', description: 'Foreign' },
            { id: 'char-legacy', user_id: 'user-a', name: 'Legacy', description: 'OK' },
          ]),
          { status: 200 },
        );
      }
      if (s.includes('/rest/v1/character_images?')) {
        return new Response(
          JSON.stringify([
            { id: 'img-ok', user_id: 'user-a', character_id: 'char-a', storage_path: 'user-a/chars/a.png', label: 'ok', sort_order: 1 },
            { id: 'img-foreign-user', user_id: 'user-b', character_id: 'char-a', storage_path: 'user-a/chars/sneaky.png', label: 'bad', sort_order: 2 },
            { id: 'img-foreign-path', user_id: 'user-a', character_id: 'char-a', storage_path: 'user-b/chars/b.png', label: 'bad', sort_order: 3 },
            { id: 'img-traversal', user_id: 'user-a', character_id: 'char-a', storage_path: 'user-a/../user-b/x.png', label: 'bad', sort_order: 4 },
            { id: 'img-abs', user_id: 'user-a', character_id: 'char-a', storage_path: '/etc/passwd', label: 'bad', sort_order: 5 },
            { id: 'img-empty', user_id: 'user-a', character_id: 'char-a', storage_path: '', label: 'bad', sort_order: 6 },
            { id: 'img-legacy-ok', character_id: 'char-legacy', storage_path: 'user-a/legacy/1.png', label: 'ok', sort_order: 1 },
          ]),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify([]), { status: 200 });
    }) as unknown as typeof fetch;

    const admin = createSupabaseAdmin(
      'https://example.supabase.co',
      'secret',
      fetchFn,
    );
    const snapshot = await admin.getCharacterSnapshotForRun('run-1', 'user-a');

    // Verify user_id query filters are present on all three tables
    expect(new URL(urls[0]).searchParams.get('user_id')).toBe('eq.user-a');
    expect(new URL(urls[1]).searchParams.get('user_id')).toBe('eq.user-a');
    expect(new URL(urls[2]).searchParams.get('user_id')).toBe('eq.user-a');

    // Foreign link char-b excluded; legacy link without user_id allowed for owned character
    expect(snapshot.map((c) => c.id)).toEqual(['char-a', 'char-legacy']);
    expect(snapshot[0].images).toEqual([
      { id: 'img-ok', storage_path: 'user-a/chars/a.png', label: 'ok', sort_order: 1 },
    ]);
    expect(snapshot[1].images).toEqual([
      { id: 'img-legacy-ok', storage_path: 'user-a/legacy/1.png', label: 'ok', sort_order: 1 },
    ]);
  });

  it('start-run rejects cross-user or traversal input_video_path with 400 before inserting any job', async () => {
    const badPaths = [
      'other-user/video.mp4',
      'user-a/../other/v.mp4',
      '/abs.mp4',
      'user-a//video.mp4',
      'user-a\\video.mp4',
      '   ',
    ];
    for (const badPath of badPaths) {
      const store = baseStore({
        runs: [
          {
            id: 'run-1',
            user_id: 'user-a',
            mode: 'video',
            platforms: ['instagram'],
            video_engine: 'ai_code',
            status: 'DRAFT',
            input_video_path: badPath,
          },
        ],
      });
      const dispatch = vi.fn(async () => ({ ok: true as const }));
      const handler = createStartRunHandler({
        env: makeEnv(),
        authenticate: authedAs('user-a'),
        createAdmin: () => createMockAdmin(store),
        dispatchWorkflow: dispatch,
      });
      const res = await handler(
        jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
      );
      expect(res.status, `expected 400 for ${JSON.stringify(badPath)}`).toBe(400);
      expect(((await res.json()) as { error: string }).error).toBe('Invalid input video path.');
      expect(store.jobs).toHaveLength(0);
      expect(dispatch).not.toHaveBeenCalled();
    }

    // Valid user-scoped path succeeds
    const okStore = baseStore({
      runs: [
        {
          id: 'run-1',
          user_id: 'user-a',
          mode: 'video',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'DRAFT',
          input_video_path: 'user-a/uploads/clip.mp4',
        },
      ],
    });
    const okHandler = createStartRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(okStore),
      dispatchWorkflow: async () => ({ ok: true }),
    });
    const okRes = await okHandler(
      jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
    );
    expect(okRes.status).toBe(200);
    expect(okStore.jobs).toHaveLength(1);
  });

  it('approve-run returns 409 if run updated_at changes between getRun and updateRunIfMatch', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-appr',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'PENDING_APPROVAL',
          updated_at: '2026-12-24T09:00:00.000Z',
          title: 'Original',
          caption: 'Original caption',
          hashtags: ['#a', '#b', '#c'],
          qc_report: { passed: true, blockers: [], warnings: [], checks: [] },
        },
      ],
    });
    const baseAdmin = createMockAdmin(store);
    const racingAdmin: SupabaseAdminClient = {
      ...baseAdmin,
      async updateRunIfMatch(runId, userId, match, patch) {
        // Simulate concurrent edit updating updated_at before PATCH executes
        store.runs[0].updated_at = '2026-12-24T09:00:05.000Z';
        store.runs[0].caption = 'Edited concurrently';
        return baseAdmin.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const handler = createApproveRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => racingAdmin,
    });
    const res = await handler(
      jsonReq('https://studio.test/approve-run', 'POST', { run_id: 'run-appr' }),
    );
    expect(res.status).toBe(409);
    expect(((await res.json()) as { error: string }).error).toBe(
      'This Reel changed while approving. Please refresh and try again.',
    );
    expect(store.runs[0].status).toBe('PENDING_APPROVAL');
    expect(store.runs[0].approval_hash).toBeUndefined();
  });

  it('save-edits returns 409 if run changes concurrently', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-e',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'PENDING_APPROVAL',
          updated_at: '2026-12-24T09:00:00.000Z',
          title: 'Initial',
        },
      ],
    });
    const baseAdmin = createMockAdmin(store);
    const racingAdmin: SupabaseAdminClient = {
      ...baseAdmin,
      async updateRunIfMatch(runId, userId, match, patch) {
        store.runs[0].updated_at = '2026-12-24T09:00:01.000Z';
        return baseAdmin.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const handler = createSaveEditsHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => racingAdmin,
    });
    const res = await handler(
      jsonReq('https://studio.test/save-edits', 'POST', {
        run_id: 'run-e',
        title: 'Stale edit',
        caption: 'Stale caption',
      }),
    );
    expect(res.status).toBe(409);
    expect(((await res.json()) as { error: string }).error).toBe(
      'This Reel changed while saving edits. Please refresh and try again.',
    );
    expect(store.runs[0].title).toBe('Initial');
  });

  it('reject-run returns 409 if run status changes concurrently', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-r',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'PENDING_APPROVAL',
        },
      ],
    });
    const baseAdmin = createMockAdmin(store);
    const racingAdmin: SupabaseAdminClient = {
      ...baseAdmin,
      async updateRunIfMatch(runId, userId, match, patch) {
        store.runs[0].status = 'CANCELLED';
        return baseAdmin.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const handler = createRejectRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => racingAdmin,
    });
    const res = await handler(
      jsonReq('https://studio.test/reject-run', 'POST', {
        run_id: 'run-r',
        reason: 'Bad hook',
      }),
    );
    expect(res.status).toBe(409);
    expect(((await res.json()) as { error: string }).error).toBe(
      'This Reel changed while rejecting. Please refresh and try again.',
    );
    expect(store.runs[0].status).toBe('CANCELLED');
  });

  it('cancel-run updates run FIRST and does not cancel jobs if status changed concurrently', async () => {
    const store = baseStore({
      runs: [
        {
          id: 'run-c',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'RUNNING',
        },
      ],
      jobs: [
        {
          id: 'job-c',
          user_id: 'user-a',
          run_id: 'run-c',
          type: 'make_reel',
          status: 'running',
          created_at: new Date().toISOString(),
        },
      ],
    });
    const baseAdmin = createMockAdmin(store);
    const cancelJobsSpy = vi.fn(baseAdmin.cancelActiveJobsForRun.bind(baseAdmin));
    const racingAdmin: SupabaseAdminClient = {
      ...baseAdmin,
      cancelActiveJobsForRun: cancelJobsSpy,
      async updateRunIfMatch(runId, userId, match, patch) {
        store.runs[0].status = 'APPROVED';
        return baseAdmin.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const handler = createCancelRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => racingAdmin,
    });
    const res = await handler(
      jsonReq('https://studio.test/cancel-run', 'POST', { run_id: 'run-c' }),
    );
    expect(res.status).toBe(409);
    expect(((await res.json()) as { error: string }).error).toBe(
      'This Reel changed while cancelling. Please refresh and try again.',
    );
    expect(store.runs[0].status).toBe('APPROVED');
    expect(store.jobs[0].status).toBe('running');
    expect(cancelJobsSpy).not.toHaveBeenCalled();
  });

  it('start-run and resume-run mark inserted job failed on concurrent 409', async () => {
    // start-run concurrent change
    const sStore = baseStore();
    const sBase = createMockAdmin(sStore);
    const sDispatch = vi.fn(async () => ({ ok: true as const }));
    const sAdmin: SupabaseAdminClient = {
      ...sBase,
      async updateRunIfMatch(runId, userId, match, patch) {
        sStore.runs[0].status = 'CANCELLED';
        return sBase.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const sHandler = createStartRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => sAdmin,
      dispatchWorkflow: sDispatch,
    });
    const sRes = await sHandler(
      jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }),
    );
    expect(sRes.status).toBe(409);
    expect(((await sRes.json()) as { error: string }).error).toBe(
      'This Reel changed while starting. Please refresh and try again.',
    );
    expect(sStore.jobs).toHaveLength(1);
    expect(sStore.jobs[0].status).toBe('failed');
    expect(sDispatch).not.toHaveBeenCalled();

    // resume-run concurrent change
    const rStore = baseStore({
      runs: [
        {
          id: 'run-f',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'FAILED',
        },
      ],
    });
    const rBase = createMockAdmin(rStore);
    const rDispatch = vi.fn(async () => ({ ok: true as const }));
    const rAdmin: SupabaseAdminClient = {
      ...rBase,
      async updateRunIfMatch(runId, userId, match, patch) {
        rStore.runs[0].status = 'CANCELLED';
        return rBase.updateRunIfMatch(runId, userId, match, patch);
      },
    };
    const rHandler = createResumeRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => rAdmin,
      dispatchWorkflow: rDispatch,
    });
    const rRes = await rHandler(
      jsonReq('https://studio.test/resume-run', 'POST', { run_id: 'run-f' }),
    );
    expect(rRes.status).toBe(409);
    expect(((await rRes.json()) as { error: string }).error).toBe(
      'This Reel changed while resuming. Please refresh and try again.',
    );
    expect(rStore.jobs).toHaveLength(1);
    expect(rStore.jobs[0].status).toBe('failed');
    expect(rDispatch).not.toHaveBeenCalled();
  });

  it('start-run and resume-run mark inserted job failed if updateRunIfMatch or dispatchWorkflow throws', async () => {
    // start-run: updateRunIfMatch throws
    const s1 = baseStore();
    const s1Base = createMockAdmin(s1);
    const s1Admin: SupabaseAdminClient = {
      ...s1Base,
      async updateRunIfMatch() {
        throw new Error('db connection reset');
      },
    };
    const s1Res = await createStartRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => s1Admin,
      dispatchWorkflow: async () => ({ ok: true }),
    })(jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }));
    expect(s1Res.status).toBe(500);
    expect(s1.jobs[0].status).toBe('failed');

    // start-run: dispatchWorkflow throws
    const s2 = baseStore();
    const s2Res = await createStartRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(s2),
      dispatchWorkflow: async () => {
        throw new Error('network boom');
      },
    })(jsonReq('https://studio.test/start-run', 'POST', { run_id: 'run-1' }));
    expect(s2Res.status).toBe(500);
    expect(s2.jobs[0].status).toBe('failed');

    // resume-run: dispatchWorkflow throws
    const r1 = baseStore({
      runs: [
        {
          id: 'run-f',
          user_id: 'user-a',
          mode: 'topic',
          platforms: ['instagram'],
          video_engine: 'ai_code',
          status: 'FAILED',
        },
      ],
    });
    const r1Res = await createResumeRunHandler({
      env: makeEnv(),
      authenticate: authedAs('user-a'),
      createAdmin: () => createMockAdmin(r1),
      dispatchWorkflow: async () => {
        throw new Error('network boom');
      },
    })(jsonReq('https://studio.test/resume-run', 'POST', { run_id: 'run-f' }));
    expect(r1Res.status).toBe(500);
    expect(r1.jobs[0].status).toBe('failed');
  });
});
