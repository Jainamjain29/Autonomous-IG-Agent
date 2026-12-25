// @vitest-environment node
import { describe, expect, it, vi } from 'vitest';
import { createAccountManageHandler, DELETE_CONFIRMATION_TEXT } from '../../netlify/functions/account-manage';
import { createAdminStatsHandler } from '../../netlify/functions/admin-stats';

describe('Part D: account deletion, token-free export, and admin 404 gate', () => {
  it('account-manage GET exports user data strictly without keys or tokens', async () => {
    const requestedUrls: string[] = [];
    const fetchFn = vi.fn(async (url: string) => {
      requestedUrls.push(url);
      return new Response(JSON.stringify([{ id: 'row-1' }]), { status: 200 });
    });
    const handler = createAccountManageHandler({
      env: { SUPABASE_URL: 'https://db.test', SUPABASE_SECRET_KEY: 'sk' },
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({ ok: true, user: { id: 'u1', email: 'u1@test.com' } }),
    });
    const res = await handler(new Request('https://app.test/.netlify/functions/account-manage', { method: 'GET' }));
    expect(res.status).toBe(200);
    const body = (await res.json()) as Record<string, unknown>;
    expect(body).not.toHaveProperty('api_keys');
    expect(requestedUrls.some((u) => u.includes('/api_keys'))).toBe(false);
    expect(requestedUrls.some((u) => u.includes('ciphertext'))).toBe(false);
  });

  it('account-manage DELETE refuses wrong confirmation and deletes files, rows, and auth login when confirmed', async () => {
    const calls: Array<{ url: string; method: string }> = [];
    const fetchFn = vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, method: init?.method ?? 'GET' });
      if (url.includes('/storage/v1/object/list/')) {
        return new Response(JSON.stringify([{ name: 'r1.mp4', id: 'f1' }]), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    const handler = createAccountManageHandler({
      env: { SUPABASE_URL: 'https://db.test', SUPABASE_SECRET_KEY: 'sk' },
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({ ok: true, user: { id: 'u1', email: 'u1@test.com' } }),
    });

    const bad = await handler(
      new Request('https://app.test/.netlify/functions/account-manage', {
        method: 'DELETE',
        body: JSON.stringify({ confirmation: 'yes' }),
      }),
    );
    expect(bad.status).toBe(400);
    expect(calls).toHaveLength(0);

    const ok = await handler(
      new Request('https://app.test/.netlify/functions/account-manage', {
        method: 'DELETE',
        body: JSON.stringify({ confirmation: DELETE_CONFIRMATION_TEXT }),
      }),
    );
    expect(ok.status).toBe(200);
    expect(calls.some((c) => c.method === 'DELETE' && c.url.includes('/auth/v1/admin/users/u1'))).toBe(true);
    expect(calls.some((c) => c.method === 'DELETE' && c.url.includes('/rest/v1/social_accounts'))).toBe(true);
    expect(calls.some((c) => c.method === 'DELETE' && c.url.includes('/storage/v1/object/reels'))).toBe(true);
  });

  it('admin-stats returns 404 for non-admins and secret names only for admins', async () => {
    const fetchFn = vi.fn(async () =>
      new Response(
        JSON.stringify({
          user_count: 3,
          jobs_by_status: { succeeded: 2 },
          recent_failures: [],
          total_storage_bytes: 1024,
          top_storage_owners: [],
        }),
        { status: 200 },
      ),
    );
    const env = {
      SUPABASE_URL: 'https://db.test',
      SUPABASE_SECRET_KEY: 'sk',
      ADMIN_USER_IDS: 'admin-1',
      URL: 'https://app.test',
    };
    const nonAdmin = createAdminStatsHandler({
      env,
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({ ok: true, user: { id: 'regular-user', email: 'r@test.com' } }),
    });
    expect((await nonAdmin(new Request('https://app.test/.netlify/functions/admin-stats'))).status).toBe(404);

    const admin = createAdminStatsHandler({
      env,
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({ ok: true, user: { id: 'admin-1', email: 'a@test.com' } }),
    });
    const res = await admin(new Request('https://app.test/.netlify/functions/admin-stats'));
    expect(res.status).toBe(200);
    const json = (await res.json()) as { missing_secrets: string[]; callbacks: { instagram: string; youtube: string } };
    expect(json.missing_secrets).toContain('IG_APP_ID');
    expect(json.callbacks.instagram).toContain('oauth-callback?platform=instagram');
    expect(json.callbacks.youtube).toContain('oauth-callback?platform=youtube');
  });
});
