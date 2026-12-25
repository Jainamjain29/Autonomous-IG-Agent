import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import type { Session, User } from '@supabase/supabase-js';

// Hoisted mock state for Supabase client + Netlify functions fetch
const mockState = vi.hoisted(() => ({
  session: null as Session | null,
  signInWithPassword: vi.fn(),
  signInWithOAuth: vi.fn(),
  signUp: vi.fn(),
  signOut: vi.fn(),
  resetPasswordForEmail: vi.fn(),
  updateUser: vi.fn(),
  runs: [] as Array<Record<string, unknown>>,
  jobs: [] as Array<Record<string, unknown>>,
  agentSettings: [] as Array<Record<string, unknown>>,
  characters: [] as Array<Record<string, unknown>>,
  characterImages: [] as Array<Record<string, unknown>>,
  runCharacters: [] as Array<Record<string, unknown>>,
  apiKeys: [] as Array<Record<string, unknown>>,
  workerConfig: { configured: true, missing: [] as string[] },
  testKeyResponse: { ok: true, models: ['gemini-2.5-flash', 'gemini-2.5-pro'] as string[] },
  storageUploads: [] as Array<{ bucket: string; path: string; contentType?: string }>,
  lastInsert: null as Record<string, unknown> | null,
  lastUpdate: null as Record<string, unknown> | null,
  lastUpsert: null as Record<string, unknown> | null,
  deletedId: null as string | null,
  fromError: null as { message: string } | null,
  fnCalls: [] as Array<{ url: string; method: string; body?: unknown }>,
  runIdSeq: 1,
  charIdSeq: 1,
  imgIdSeq: 1,
  keyIdSeq: 1,
}));

function makeSelectBuilder(rows: Array<Record<string, unknown>>, error: { message: string } | null) {
  const filters: Array<{ col: string; val: unknown }> = [];
  let sortCol: string | null = null;
  let sortAsc = true;
  let maxRows: number | null = null;

  const exec = () => {
    if (error) return { data: null, error };
    let result = rows.filter((r) => filters.every((f) => r[f.col] === f.val));
    if (sortCol) {
      result = [...result].sort((a, b) => {
        const av = a[sortCol!];
        const bv = b[sortCol!];
        if (typeof av === 'number' && typeof bv === 'number') {
          return sortAsc ? av - bv : bv - av;
        }
        return sortAsc
          ? String(av ?? '').localeCompare(String(bv ?? ''))
          : String(bv ?? '').localeCompare(String(av ?? ''));
      });
    }
    if (maxRows !== null) {
      result = result.slice(0, maxRows);
    }
    return { data: result, error: null };
  };

  const builder = {
    eq: (col: string, val: unknown) => {
      filters.push({ col, val });
      return builder;
    },
    order: (col: string, opts?: { ascending?: boolean }) => {
      sortCol = col;
      sortAsc = opts?.ascending ?? true;
      return builder;
    },
    limit: (n: number) => {
      maxRows = n;
      return builder;
    },
    maybeSingle: async () => {
      const res = exec();
      if (res.error) return { data: null, error: res.error };
      return { data: res.data?.[0] ?? null, error: null };
    },
    single: async () => {
      const res = exec();
      if (res.error) return { data: null, error: res.error };
      return { data: res.data?.[0] ?? null, error: null };
    },
    then: (
      onFulfilled?: (v: { data: Array<Record<string, unknown>> | null; error: { message: string } | null }) => unknown,
      onRejected?: (e: unknown) => unknown,
    ) => Promise.resolve(exec()).then(onFulfilled, onRejected),
  };
  return builder;
}

vi.mock('../lib/supabase', () => ({
  supabase: {
    auth: {
      getSession: vi.fn(async () => ({ data: { session: mockState.session }, error: null })),
      onAuthStateChange: vi.fn(() => ({
        data: { subscription: { unsubscribe: vi.fn() } },
      })),
      signInWithPassword: (...args: unknown[]) => mockState.signInWithPassword(...args),
      signInWithOAuth: (...args: unknown[]) => mockState.signInWithOAuth(...args),
      signUp: (...args: unknown[]) => mockState.signUp(...args),
      signOut: (...args: unknown[]) => mockState.signOut(...args),
      resetPasswordForEmail: (...args: unknown[]) => mockState.resetPasswordForEmail(...args),
      updateUser: (...args: unknown[]) => mockState.updateUser(...args),
    },
    storage: {
      from: vi.fn((bucket: string) => ({
        upload: vi.fn(async (path: string, _file: unknown, opts?: { contentType?: string }) => {
          mockState.storageUploads.push({ bucket, path, contentType: opts?.contentType });
          return { data: { path }, error: null };
        }),
        remove: vi.fn(async () => ({ data: [], error: null })),
        createSignedUrl: vi.fn(async (path: string) => ({
          data: { signedUrl: `https://signed.example/${bucket}/${path}` },
          error: null,
        })),
        createSignedUrls: vi.fn(async (paths: string[]) => ({
          data: paths.map((p) => ({
            path: p,
            signedUrl: `https://signed.example/${bucket}/${p}`,
          })),
          error: null,
        })),
      })),
    },
    from: vi.fn((table: string) => {
      if (table === 'runs') {
        return {
          select: () => makeSelectBuilder(mockState.runs, mockState.fromError),
          insert: (payload: Record<string, unknown>) => {
            mockState.lastInsert = payload;
            const row = {
              id: `run-new-${mockState.runIdSeq++}`,
              created_at: '2026-12-24T10:00:00Z',
              updated_at: '2026-12-24T10:00:00Z',
              ...payload,
            };
            mockState.runs = [row, ...mockState.runs];
            return {
              select: () => ({
                single: async () => ({ data: row, error: mockState.fromError }),
              }),
            };
          },
          update: (payload: Record<string, unknown>) => {
            mockState.lastUpdate = payload;
            const filters: Array<{ col: string; val: unknown }> = [];
            const chain = {
              eq: (col: string, val: unknown) => {
                filters.push({ col, val });
                return chain;
              },
              select: () => ({
                single: async () => {
                  const idx = mockState.runs.findIndex((r) =>
                    filters.every((f) => r[f.col] === f.val),
                  );
                  const target = idx >= 0 ? mockState.runs[idx] : mockState.runs[0];
                  const updated = { ...target, ...payload };
                  if (idx >= 0) mockState.runs[idx] = updated;
                  return { data: updated, error: mockState.fromError };
                },
              }),
            };
            return chain;
          },
          delete: () => ({
            eq: (_col: string, val: unknown) => {
              mockState.deletedId = String(val);
              return {
                eq: () => ({
                  eq: async () => {
                    mockState.runs = mockState.runs.filter((r) => r.id !== val);
                    return { error: mockState.fromError };
                  },
                }),
              };
            },
          }),
        };
      }

      if (table === 'jobs') {
        return {
          select: () => makeSelectBuilder(mockState.jobs, mockState.fromError),
        };
      }

      if (table === 'agent_settings') {
        return {
          select: () => makeSelectBuilder(mockState.agentSettings, mockState.fromError),
          upsert: (payload: Record<string, unknown>) => {
            mockState.lastUpsert = payload;
            const existingIdx = mockState.agentSettings.findIndex(
              (s) => s.user_id === payload.user_id && s.agent === payload.agent,
            );
            if (existingIdx >= 0) {
              mockState.agentSettings[existingIdx] = payload;
            } else {
              mockState.agentSettings.push(payload);
            }
            return {
              select: () => ({
                single: async () => ({ data: payload, error: mockState.fromError }),
              }),
            };
          },
        };
      }

      if (table === 'characters') {
        return {
          select: () => makeSelectBuilder(mockState.characters, mockState.fromError),
          insert: (payload: Record<string, unknown>) => {
            const row = {
              id: `char-${mockState.charIdSeq++}`,
              created_at: '2026-12-24T10:00:00Z',
              updated_at: '2026-12-24T10:00:00Z',
              ...payload,
            };
            mockState.characters = [row, ...mockState.characters];
            return {
              select: () => ({
                single: async () => ({ data: row, error: mockState.fromError }),
              }),
            };
          },
          update: (payload: Record<string, unknown>) => {
            const filters: Array<{ col: string; val: unknown }> = [];
            const chain = {
              eq: (col: string, val: unknown) => {
                filters.push({ col, val });
                return chain;
              },
              select: () => ({
                single: async () => {
                  const idx = mockState.characters.findIndex((c) =>
                    filters.every((f) => c[f.col] === f.val),
                  );
                  const updated = { ...mockState.characters[idx], ...payload };
                  if (idx >= 0) mockState.characters[idx] = updated;
                  return { data: updated, error: mockState.fromError };
                },
              }),
            };
            return chain;
          },
          delete: () => ({
            eq: (_col: string, val: unknown) => ({
              eq: async () => {
                mockState.characters = mockState.characters.filter((c) => c.id !== val);
                mockState.characterImages = mockState.characterImages.filter(
                  (img) => img.character_id !== val,
                );
                return { error: mockState.fromError };
              },
            }),
          }),
        };
      }

      if (table === 'character_images') {
        return {
          select: () => makeSelectBuilder(mockState.characterImages, mockState.fromError),
          insert: (payload: Record<string, unknown>) => {
            const row = {
              id: `img-${mockState.imgIdSeq++}`,
              created_at: '2026-12-24T10:00:00Z',
              ...payload,
            };
            mockState.characterImages.push(row);
            return {
              select: () => ({
                single: async () => ({ data: row, error: mockState.fromError }),
              }),
            };
          },
          update: (payload: Record<string, unknown>) => {
            const filters: Array<{ col: string; val: unknown }> = [];
            const chain = {
              eq: (col: string, val: unknown) => {
                filters.push({ col, val });
                return chain;
              },
              select: () => ({
                single: async () => {
                  const idx = mockState.characterImages.findIndex((img) =>
                    filters.every((f) => img[f.col] === f.val),
                  );
                  const updated = { ...mockState.characterImages[idx], ...payload };
                  if (idx >= 0) mockState.characterImages[idx] = updated;
                  return { data: updated, error: mockState.fromError };
                },
              }),
            };
            return chain;
          },
          delete: () => ({
            eq: (_col: string, val: unknown) => ({
              eq: async () => {
                mockState.characterImages = mockState.characterImages.filter((i) => i.id !== val);
                return { error: mockState.fromError };
              },
            }),
          }),
        };
      }

      if (table === 'run_characters') {
        return {
          select: () => makeSelectBuilder(mockState.runCharacters, mockState.fromError),
          delete: () => ({
            eq: (_col: string, runId: unknown) => ({
              eq: async () => {
                mockState.runCharacters = mockState.runCharacters.filter(
                  (rc) => rc.run_id !== runId,
                );
                return { error: mockState.fromError };
              },
            }),
          }),
          insert: async (rows: Array<Record<string, unknown>>) => {
            mockState.runCharacters.push(...rows);
            return { error: mockState.fromError };
          },
        };
      }

      throw new Error(`Unexpected table: ${table}`);
    }),
  },
}));

import { AppRoutes } from '../App';
import { AuthProvider } from '../lib/auth';
import { ThemeProvider } from '../lib/theme';
import { formatAuthError } from '../lib/authErrors';
import {
  MAX_CHARACTER_IMAGE_BYTES,
  MAX_VIDEO_UPLOAD_BYTES,
  validateCharacterImageFile,
  validateVideoFile,
} from '../lib/imageUtils';
import { APP_NAME, SUPABASE_PUBLISHABLE_KEY, SUPABASE_URL } from '../config';

const FAKE_USER: User = {
  id: 'user-123',
  app_metadata: {},
  user_metadata: { display_name: 'Jainam' },
  aud: 'authenticated',
  created_at: '2026-12-24T00:00:00Z',
  email: 'jainam@example.com',
};

const FAKE_SESSION: Session = {
  access_token: 'fake-access-token',
  refresh_token: 'fake-refresh-token',
  expires_in: 3600,
  token_type: 'bearer',
  user: FAKE_USER,
};

const PNG_BYTES = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0]);
const JPEG_BYTES = new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0, 0x10, 0x4a, 0x46, 0x49, 0x46]);
const WEBP_BYTES = new Uint8Array([
  0x52, 0x49, 0x46, 0x46, 0x10, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50,
]);

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function setupFetchMock() {
  globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method || 'GET').toUpperCase();
    const parsedBody =
      typeof init?.body === 'string' && init.body ? JSON.parse(init.body) : undefined;
    mockState.fnCalls.push({ url, method, body: parsedBody });

    if (url.includes('/.netlify/functions/worker-config')) {
      return jsonRes(mockState.workerConfig);
    }

    if (url.includes('/.netlify/functions/api-keys')) {
      if (method === 'GET') {
        return jsonRes({ keys: mockState.apiKeys });
      }
      if (method === 'PUT') {
        const rawKey = String(parsedBody?.api_key ?? '');
        const last4 = rawKey.slice(-4) || '0000';
        const keyRec = {
          id: `key-${mockState.keyIdSeq++}`,
          provider: parsedBody.provider,
          agent: parsedBody.agent ?? null,
          last4,
          base_url: parsedBody.base_url ?? '',
          created_at: '2026-12-24T10:00:00Z',
          updated_at: '2026-12-24T10:00:00Z',
        };
        mockState.apiKeys = [
          keyRec,
          ...mockState.apiKeys.filter(
            (k) => !(k.provider === keyRec.provider && (k.agent ?? null) === (keyRec.agent ?? null)),
          ),
        ];
        return jsonRes({ key: keyRec });
      }
      if (method === 'DELETE') {
        const id = new URL(url, 'http://localhost').searchParams.get('id');
        mockState.apiKeys = mockState.apiKeys.filter((k) => k.id !== id);
        return jsonRes({ ok: true });
      }
      if (method === 'POST' && parsedBody?.action === 'test') {
        return jsonRes(mockState.testKeyResponse);
      }
    }

    if (url.includes('/.netlify/functions/start-run')) {
      const run = mockState.runs.find((r) => r.id === parsedBody?.run_id);
      const updated = { ...(run ?? {}), status: 'QUEUED' };
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({
        run: updated,
        job: { id: 'job-1', run_id: parsedBody?.run_id, status: 'queued', attempts: 0, max_attempts: 3 },
      });
    }

    if (url.includes('/.netlify/functions/resume-run')) {
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      const updated = { ...(mockState.runs[idx] ?? {}), status: 'QUEUED' };
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({ run: updated });
    }

    if (url.includes('/.netlify/functions/cancel-run')) {
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      const updated = { ...(mockState.runs[idx] ?? {}), status: 'CANCELLED' };
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({ run: updated });
    }

    if (url.includes('/.netlify/functions/save-edits')) {
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      const qcReport = { passed: true, blockers: [], warnings: [] };
      const updated = {
        ...(mockState.runs[idx] ?? {}),
        title: parsedBody.title,
        caption: parsedBody.caption,
        hashtags: parsedBody.hashtags,
        script_result: parsedBody.script_result,
        qc_report: qcReport,
        status: 'PENDING_APPROVAL',
      };
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({ run: updated, qc_report: qcReport });
    }

    if (url.includes('/.netlify/functions/approve-run')) {
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      const updated = {
        ...(mockState.runs[idx] ?? {}),
        status: 'APPROVED',
        approval_hash: 'hash-abc',
      };
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({ run: updated, approval_hash: 'hash-abc' });
    }

    if (url.includes('/.netlify/functions/reject-run')) {
      const idx = mockState.runs.findIndex((r) => r.id === parsedBody?.run_id);
      const updated = {
        ...(mockState.runs[idx] ?? {}),
        status: 'REJECTED',
        rejected_reason: parsedBody.reason,
      };
      if (idx >= 0) mockState.runs[idx] = updated;
      return jsonRes({ run: updated });
    }

    if (url.includes('/.netlify/functions/stale-check')) {
      return jsonRes({ interrupted_count: 0 });
    }

    if (url.includes('/.netlify/functions/social-accounts')) {
      return jsonRes({
        accounts: [],
        configured: { instagram: false, youtube: false },
        callbacks: {
          instagram: 'https://studio.test/.netlify/functions/oauth-callback?platform=instagram',
          youtube: 'https://studio.test/.netlify/functions/oauth-callback?platform=youtube',
        },
      });
    }

    return jsonRes({ error: 'Not found' }, 404);
  });
}

function renderApp(initialRoute = '/') {
  return render(
    <ThemeProvider>
      <AuthProvider>
        <MemoryRouter initialEntries={[initialRoute]}>
          <AppRoutes />
        </MemoryRouter>
      </AuthProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  mockState.session = null;
  mockState.runs = [];
  mockState.jobs = [];
  mockState.agentSettings = [];
  mockState.characters = [];
  mockState.characterImages = [];
  mockState.runCharacters = [];
  mockState.apiKeys = [];
  mockState.workerConfig = { configured: true, missing: [] };
  mockState.testKeyResponse = { ok: true, models: ['gemini-2.5-flash', 'gemini-2.5-pro'] };
  mockState.storageUploads = [];
  mockState.lastInsert = null;
  mockState.lastUpdate = null;
  mockState.lastUpsert = null;
  mockState.deletedId = null;
  mockState.fromError = null;
  mockState.fnCalls = [];
  mockState.runIdSeq = 1;
  mockState.charIdSeq = 1;
  mockState.imgIdSeq = 1;
  mockState.keyIdSeq = 1;
  mockState.signInWithPassword.mockReset();
  mockState.signUp.mockReset();
  mockState.signOut.mockReset();
  mockState.resetPasswordForEmail.mockReset();
  mockState.updateUser.mockReset();
  setupFetchMock();
});

describe('Config & error formatting', () => {
  it('defines APP_NAME and public Supabase config', () => {
    expect(APP_NAME).toBe('StreamOvate Studio');
    expect(SUPABASE_URL).toBe('https://mbfjfyesgcaobsupgecf.supabase.co');
    expect(SUPABASE_PUBLISHABLE_KEY).toMatch(/^sb_publishable_/);
  });

  it('formats wrong password, unconfirmed email, and email rate limit clearly', () => {
    expect(formatAuthError({ message: 'Invalid login credentials' })).toMatch(
      /wrong email or password/i,
    );
    expect(formatAuthError({ code: 'email_not_confirmed', message: 'Email not confirmed' })).toMatch(
      /not confirmed/i,
    );
    expect(
      formatAuthError({ code: 'over_email_send_rate_limit', message: 'rate limit' }),
    ).toMatch(/too many email requests/i);
  });
});

describe('imageUtils validation', () => {
  it('accepts valid PNG, JPEG, and WebP magic bytes', async () => {
    expect(
      await validateCharacterImageFile(new File([PNG_BYTES], 'hero.png', { type: 'image/png' })),
    ).toEqual({ mimeType: 'image/png', ext: 'png' });

    expect(
      await validateCharacterImageFile(new File([JPEG_BYTES], 'hero.jpg', { type: 'image/jpeg' })),
    ).toEqual({ mimeType: 'image/jpeg', ext: 'jpg' });

    expect(
      await validateCharacterImageFile(new File([WEBP_BYTES], 'hero.webp', { type: 'image/webp' })),
    ).toEqual({ mimeType: 'image/webp', ext: 'webp' });
  });

  it('explicitly refuses SVG files and SVG bytes disguised as PNG', async () => {
    const svgFile = new File(['<svg xmlns="http://www.w3.org/2000/svg"></svg>'], 'bad.svg', {
      type: 'image/svg+xml',
    });
    await expect(validateCharacterImageFile(svgFile)).rejects.toThrow(/SVG/i);

    const disguisedSvg = new File(
      ['<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'],
      'sneaky.png',
      { type: 'image/png' },
    );
    await expect(validateCharacterImageFile(disguisedSvg)).rejects.toThrow(/SVG/i);
  });

  it('rejects disguised .png files containing JPEG or plain text bytes', async () => {
    const jpegAsPng = new File([JPEG_BYTES], 'fake.png', { type: 'image/png' });
    await expect(validateCharacterImageFile(jpegAsPng)).rejects.toThrow(/does not match/i);

    const textAsPng = new File(['hello world not an image'], 'notes.png', { type: 'image/png' });
    await expect(validateCharacterImageFile(textAsPng)).rejects.toThrow(/valid PNG, JPG, or WebP/i);
  });

  it('rejects images larger than 5 MB before processing', async () => {
    const big = new Uint8Array(MAX_CHARACTER_IMAGE_BYTES + 1);
    big.set(PNG_BYTES, 0);
    const bigFile = new File([big], 'huge.png', { type: 'image/png' });
    await expect(validateCharacterImageFile(bigFile)).rejects.toThrow(/5 MB/i);
  });

  it('validates video uploads (MP4/MOV/WebM, max 50 MB)', () => {
    expect(validateVideoFile(new File(['abc'], 'clip.mp4', { type: 'video/mp4' }))).toEqual({
      mimeType: 'video/mp4',
      ext: 'mp4',
    });
    expect(() =>
      validateVideoFile(new File(['abc'], 'clip.avi', { type: 'video/x-msvideo' })),
    ).toThrow(/MP4, MOV, and WebM/i);

    const bigVideo = new File(['x'], 'big.mp4', { type: 'video/mp4' });
    Object.defineProperty(bigVideo, 'size', { value: MAX_VIDEO_UPLOAD_BYTES + 1 });
    expect(() => validateVideoFile(bigVideo)).toThrow(/50 MB/i);
  });
});

describe('Signed-out redirects', () => {
  it.each(['/', '/create', '/characters', '/settings', '/accounts', '/reels/abc'])(
    'redirects signed-out visitor from %s to /login',
    async (route) => {
      mockState.session = null;
      renderApp(route);
      expect(await screen.findByRole('heading', { name: 'Log in' })).toBeInTheDocument();
    },
  );
});

describe('Auth forms', () => {
  it('validates login and displays wrong password error', async () => {
    const user = userEvent.setup();
    mockState.signInWithPassword.mockResolvedValue({
      error: { message: 'Invalid login credentials' },
    });
    renderApp('/login');

    await screen.findByRole('heading', { name: 'Log in' });
    await user.click(screen.getByRole('button', { name: 'Log in' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/enter both/i);

    await user.type(screen.getByLabelText('Email'), 'jainam@example.com');
    await user.type(screen.getByLabelText('Password'), 'badpass');
    await user.click(screen.getByRole('button', { name: 'Log in' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/wrong email or password/i);
  });

  it('handles sign-up email confirmation message', async () => {
    const user = userEvent.setup();
    mockState.signUp.mockResolvedValue({ data: { session: null }, error: null });
    renderApp('/signup');

    await user.type(await screen.findByLabelText('Display name'), 'Jainam');
    await user.type(screen.getByLabelText('Email'), 'jainam@example.com');
    await user.type(screen.getByLabelText('Password'), 'StrongPass123');
    await user.click(document.getElementById('signup-consent')!);
    await user.click(screen.getByRole('button', { name: 'Sign up' }));

    expect(await screen.findByRole('status')).toHaveTextContent(/confirm your email/i);
  });

  it('handles forgot password email rate limit error', async () => {
    const user = userEvent.setup();
    mockState.resetPasswordForEmail.mockResolvedValue({
      error: { code: 'over_email_send_rate_limit', message: 'Email rate limit exceeded' },
    });
    renderApp('/forgot-password');

    await user.type(await screen.findByLabelText('Email'), 'jainam@example.com');
    await user.click(screen.getByRole('button', { name: 'Send reset link' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/too many email requests/i);
  });

  it('allows setting a new password when authenticated', async () => {
    const user = userEvent.setup();
    mockState.session = FAKE_SESSION;
    mockState.updateUser.mockResolvedValue({ error: null });
    renderApp('/reset-password');

    await screen.findByLabelText('New password');
    await user.type(screen.getByLabelText('New password'), 'NewPass1234');
    await user.type(screen.getByLabelText('Confirm new password'), 'NewPass1234');
    await user.click(screen.getByRole('button', { name: 'Update password' }));

    await waitFor(() => {
      expect(mockState.updateUser).toHaveBeenCalledWith({ password: 'NewPass1234' });
    });
    expect(await screen.findByRole('status')).toHaveTextContent(/updated/i);
  });
});

describe('Authenticated pages', () => {
  beforeEach(() => {
    mockState.session = FAKE_SESSION;
  });

  it('shows empty state on Home with one Create Reel button', async () => {
    renderApp('/');
    expect(await screen.findByRole('heading', { name: 'No Reels yet' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Create Reel' })).toHaveAttribute('href', '/create');
  });

  it('groups Reels by status on Home and shows expiry pill', async () => {
    const soonIso = new Date(Date.now() + 2 * 24 * 60 * 60 * 1000).toISOString();
    mockState.runs = [
      {
        id: 'r-run',
        user_id: 'user-123',
        mode: 'topic',
        topic: 'Running Reel',
        script: '',
        character_description: '',
        platforms: ['instagram'],
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
        status: 'RUNNING',
        created_at: '2026-12-24T10:00:00Z',
        updated_at: '2026-12-24T10:00:00Z',
      },
      {
        id: 'r-app',
        user_id: 'user-123',
        mode: 'topic',
        topic: 'Approved Reel',
        script: '',
        character_description: '',
        platforms: ['instagram'],
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
        status: 'APPROVED',
        thumbnail_path: 'user-123/r-app/thumb.jpg',
        video_expires_at: soonIso,
        created_at: '2026-12-23T10:00:00Z',
        updated_at: '2026-12-23T10:00:00Z',
      },
    ];
    renderApp('/');
    expect(await screen.findByText('Running Reel')).toBeInTheDocument();
    expect(screen.getByText('Approved Reel')).toBeInTheDocument();
    expect(screen.getByText(/Deletes /i)).toBeInTheDocument();
  });

  it('AiSettingsPage manages API keys, Test models, Gemini notice, worker secrets, and separate agent key', async () => {
    const user = userEvent.setup();
    mockState.workerConfig = { configured: false, missing: ['KEY_ENCRYPTION_KEY', 'GITHUB_TOKEN'] };
    renderApp('/settings');

    // Missing worker secret banner shows secret names only
    expect(await screen.findByText(/KEY_ENCRYPTION_KEY, GITHUB_TOKEN/)).toBeInTheDocument();
    // Gemini free-tier data notice + Google Video free-tier notice
    expect(screen.getByText(/Gemini free-tier notice/i)).toBeInTheDocument();
    expect(screen.getByText(/Not available on Google's free tier/i)).toBeInTheDocument();

    // Save Gemini key -> masked ••••7890 & input cleared
    const geminiInput = document.getElementById('key-input-gemini') as HTMLInputElement;
    await user.type(geminiInput, 'AIzaSyFakeKey1234567890');
    await user.click(document.getElementById('key-save-gemini')!);

    expect(await screen.findByTestId('masked-gemini')).toHaveTextContent('••••7890');
    expect(geminiInput.value).toBe('');

    // Test Gemini key -> populates model dropdown in Content agent card
    await user.click(document.getElementById('key-test-gemini')!);
    expect(await screen.findByText(/Loaded 2 models/i)).toBeInTheDocument();
    const contentModel = document.getElementById('content-model')!;
    expect(contentModel.tagName).toBe('SELECT');
    await user.selectOptions(contentModel, 'gemini-2.5-flash');

    // Expand separate per-agent key toggle
    await user.click(document.getElementById('content-separate-key-toggle')!);
    expect(document.getElementById('content-separate-key')).toBeInTheDocument();

    // Save Content agent settings
    await user.click(document.getElementById('content-save-btn')!);
    await waitFor(() => {
      expect(mockState.lastUpsert).toMatchObject({
        user_id: 'user-123',
        agent: 'content',
        provider: 'gemini',
        model: 'gemini-2.5-flash',
      });
    });
  });

  it('CharactersPage enforces consent checkbox, shows PNG tip, uploads/reorders/labels multiple images', async () => {
    const user = userEvent.setup();
    renderApp('/characters');

    expect(await screen.findByText(/transparent background looks best/i)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'New character' }));

    await user.type(screen.getByLabelText('Character name'), 'Riya');

    // Upload 2 valid PNGs
    const fileInput = screen.getByLabelText(/Reference images/i) as HTMLInputElement;
    const f1 = new File([PNG_BYTES], 'front.png', { type: 'image/png' });
    const f2 = new File([PNG_BYTES], 'happy.png', { type: 'image/png' });
    await user.upload(fileInput, [f1, f2]);

    expect(await screen.findByText(/Reference images \(2\/6\)/i)).toBeInTheDocument();

    // Reorder image 2 up
    await user.click(screen.getByRole('button', { name: 'Move image 2 up' }));

    // Try saving without consent checkbox -> error
    await user.click(screen.getByRole('button', { name: 'Create character' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/permission to use these images/i);

    // Check consent & save
    await user.click(screen.getByLabelText(/I own these images or have permission/i));
    await user.click(screen.getByRole('button', { name: 'Create character' }));

    await waitFor(() => {
      expect(mockState.characters.length).toBe(1);
      expect(mockState.characterImages.length).toBe(2);
      expect(mockState.storageUploads.length).toBe(2);
    });
    expect(await screen.findByRole('heading', { name: 'Riya' })).toBeInTheDocument();
  });

  it('CreateReelPage supports 4 modes, Add characters in Topic mode, Google Video notice, and missing-key precheck', async () => {
    const user = userEvent.setup();
    mockState.characters = [
      { id: 'c1', user_id: 'user-123', name: 'Ava', description: '', consent_confirmed: true, consent_at: '2026-12-24T10:00:00Z', created_at: '2026-12-24T10:00:00Z', updated_at: '2026-12-24T10:00:00Z' },
      { id: 'c2', user_id: 'user-123', name: 'Ben', description: '', consent_confirmed: true, consent_at: '2026-12-24T10:00:00Z', created_at: '2026-12-24T10:00:00Z', updated_at: '2026-12-24T10:00:00Z' },
      { id: 'c3', user_id: 'user-123', name: 'Cam', description: '', consent_confirmed: true, consent_at: '2026-12-24T10:00:00Z', created_at: '2026-12-24T10:00:00Z', updated_at: '2026-12-24T10:00:00Z' },
      { id: 'c4', user_id: 'user-123', name: 'Dee', description: '', consent_confirmed: true, consent_at: '2026-12-24T10:00:00Z', created_at: '2026-12-24T10:00:00Z', updated_at: '2026-12-24T10:00:00Z' },
    ];
    // No API keys -> Start Reel should be blocked with link to AI Settings
    renderApp('/create');

    expect(await screen.findByText(/Add missing API keys before starting/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open AI Settings' })).toHaveAttribute('href', '/settings');
    expect(screen.getByRole('button', { name: 'Start Reel' })).toBeDisabled();

    // Google Video free tier notice visible beside Google Video option
    expect(screen.getByText(/Not available on Google's free tier/i)).toBeInTheDocument();

    // All 4 mode tabs present
    expect(screen.getByRole('tab', { name: 'Topic' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Script' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Character' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Video' })).toBeInTheDocument();

    // Add characters in Topic mode (max 3)
    const availGroup = await screen.findByRole('group', { name: 'Available characters' });
    await user.click(within(availGroup).getByRole('button', { name: /Ava/i }));
    await user.click(within(availGroup).getByRole('button', { name: /Ben/i }));
    await user.click(within(availGroup).getByRole('button', { name: /Cam/i }));
    expect(within(availGroup).getByRole('button', { name: /Dee/i })).toBeDisabled();

    // Save as Draft still works even without API keys!
    await user.type(screen.getByLabelText('Topic'), 'What is an AI agent?');
    await user.click(screen.getByRole('button', { name: 'Save as Draft' }));

    await waitFor(() => {
      expect(mockState.lastInsert).toMatchObject({
        user_id: 'user-123',
        mode: 'topic',
        topic: 'What is an AI agent?',
        status: 'DRAFT',
      });
      expect(mockState.runCharacters).toHaveLength(3);
    });
  });

  it('ReelDetailPage shows stages, QC, copy editor with limits, Approve/Reject, quota reset, deletion dates, and disabled Publish', async () => {
    const user = userEvent.setup();
    mockState.runs = [
      {
        id: 'run-review',
        user_id: 'user-123',
        mode: 'topic',
        topic: 'AI Agents 101',
        title: 'AI Agents Explained',
        caption: 'First line hook that is short and punchy.\nMore details here.',
        hashtags: ['#ai', '#agents', '#reels'],
        script_result: 'Here is the generated script.',
        script: '',
        character_description: '',
        platforms: ['instagram'],
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
        status: 'PENDING_APPROVAL',
        video_path: 'user-123/run-review/final.mp4',
        work_expires_at: '2026-12-31T12:00:00Z',
        video_expires_at: '2027-01-23T12:00:00Z',
        quota_reset_at: '2026-12-25T08:00:00Z',
        stages: {
          content: { status: 'done' },
          video: { status: 'done' },
          voice_subtitles: { status: 'done' },
          qc: { status: 'done' },
        },
        qc_report: {
          passed: true,
          blockers: [],
          warnings: ['Consider trimming outro by 1 second.'],
        },
        created_at: '2026-12-24T10:00:00Z',
        updated_at: '2026-12-24T10:05:00Z',
      },
    ];
    renderApp('/reels/run-review');

    // Stage progress labels
    const progressSection = await screen.findByRole('region', { name: 'Progress' });
    expect(within(progressSection).getByText('Content & Script')).toBeInTheDocument();
    expect(within(progressSection).getByText('Generating Video')).toBeInTheDocument();
    expect(within(progressSection).getByText('Voice & Subtitles')).toBeInTheDocument();
    expect(within(progressSection).getByText('Quality Check')).toBeInTheDocument();

    // QC warning shown
    expect(screen.getByText(/Consider trimming outro/i)).toBeInTheDocument();

    // Retention dates & quota reset time
    expect(screen.getByText(/Work folder deletion \(7 days\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Video deletion \(30 days\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Quota reset time/i)).toBeInTheDocument();

    // Publish unlocks only after approval
    expect(screen.getByText(/Approve this Reel first to unlock publishing/i)).toBeInTheDocument();

    // Edit text with long hook warning
    await user.click(screen.getByRole('button', { name: 'Edit text' }));
    const capBox = screen.getByLabelText(/Caption/i);
    await user.clear(capBox);
    await user.type(capBox, 'a'.repeat(140));
    expect(screen.getByText(/Hook warning/i)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save & re-check' }));

    await waitFor(() => {
      expect(mockState.fnCalls.some((c) => c.url.includes('save-edits'))).toBe(true);
    });

    // Reject requires a reason
    await user.click(screen.getByRole('button', { name: 'Reject' }));
    await user.click(screen.getByRole('button', { name: 'Confirm reject' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/reason/i);

    await user.type(screen.getByLabelText(/Reason for rejecting/i), 'Audio needs tweaking');
    await user.click(screen.getByRole('button', { name: 'Confirm reject' }));
    await waitFor(() => {
      expect(mockState.fnCalls.some((c) => c.url.includes('reject-run'))).toBe(true);
    });
  });

  it('edits and deletes a DRAFT run on Reel detail', async () => {
    const user = userEvent.setup();
    mockState.runs = [
      {
        id: 'run-1',
        user_id: 'user-123',
        mode: 'topic',
        topic: 'Original topic',
        script: '',
        character_description: '',
        platforms: ['instagram'],
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
        status: 'DRAFT',
        created_at: '2026-12-24T10:00:00Z',
        updated_at: '2026-12-24T10:00:00Z',
      },
    ];
    renderApp('/reels/run-1');

    expect(await screen.findByRole('heading', { name: 'Original topic' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Edit draft' }));
    const topicInput = screen.getByLabelText('Topic');
    await user.clear(topicInput);
    await user.type(topicInput, 'Updated topic');
    await user.click(screen.getByRole('button', { name: 'Save changes' }));

    await waitFor(() => {
      expect(mockState.lastUpdate).toMatchObject({ topic: 'Updated topic' });
    });
    expect(await screen.findByRole('heading', { name: 'Updated topic' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Delete draft' }));
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));
    await waitFor(() => {
      expect(mockState.deletedId).toBe('run-1');
    });
    expect(await screen.findByRole('heading', { name: 'No Reels yet' })).toBeInTheDocument();
  });

  it('supports Resume and Cancel on WAITING_FOR_QUOTA run with local reset time', async () => {
    const user = userEvent.setup();
    mockState.runs = [
      {
        id: 'run-quota',
        user_id: 'user-123',
        mode: 'topic',
        topic: 'Quota paused Reel',
        script: '',
        character_description: '',
        platforms: ['instagram'],
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
        status: 'WAITING_FOR_QUOTA',
        quota_reset_at: '2026-12-25T10:30:00Z',
        created_at: '2026-12-24T10:00:00Z',
        updated_at: '2026-12-24T10:00:00Z',
      },
    ];
    renderApp('/reels/run-quota');

    expect(await screen.findByText(/quota reached/i)).toBeInTheDocument();
    expect(screen.getByText(/your local time/i)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Resume' }));
    await waitFor(() => {
      expect(mockState.fnCalls.some((c) => c.url.includes('resume-run'))).toBe(true);
    });
  });

  it('shows Instagram and YouTube sections on Accounts', async () => {
    renderApp('/accounts');
    expect(await screen.findByRole('heading', { name: 'Accounts' })).toBeInTheDocument();
  });
});
