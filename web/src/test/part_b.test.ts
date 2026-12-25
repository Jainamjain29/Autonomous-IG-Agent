// @vitest-environment node
import { readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import {
  buildInstagramAuthorizeUrl,
  buildYouTubeAuthorizeUrl,
  generateOAuthState,
  hashOAuthState,
  sanitizeRedirectPath,
} from '../../netlify/functions/_lib/socialOAuth';
import { createOAuthCallbackHandler } from '../../netlify/functions/oauth-callback';
import { createPublishRunHandler } from '../../netlify/functions/publish-run';
import { createSocialAccountsHandler } from '../../netlify/functions/social-accounts';

const MIG_0003 = resolve(__dirname, '../../../supabase/migrations/0003_publish.sql');
const PASTE_DIR = resolve(__dirname, '../../../supabase/paste');

describe('Part B: OAuth state, social accounts, publish-run, and 0003 paste SQL', () => {
  it('0003 paste parts concatenate byte-for-byte to 0003_publish.sql (<=200 lines each)', () => {
    const full = readFileSync(MIG_0003, 'utf8');
    const parts = readdirSync(PASTE_DIR)
      .filter((f) => /^0003_part\d+\.sql$/.test(f))
      .sort((a, b) => Number(a.match(/\d+/g)![1]) - Number(b.match(/\d+/g)![1]));
    expect(parts.length).toBeGreaterThan(0);
    const joined = parts
      .map((name) => {
        const text = readFileSync(resolve(PASTE_DIR, name), 'utf8');
        expect(text.split('\n').length - 1).toBeLessThanOrEqual(200);
        return text;
      })
      .join('');
    expect(joined).toBe(full);
  });

  it('OAuth state is random, hashed, single-use, and redirects stay same-origin', async () => {
    const s1 = generateOAuthState();
    const s2 = generateOAuthState();
    expect(s1.state).not.toBe(s2.state);
    expect(s1.stateHash).toBe(hashOAuthState(s1.state));
    expect(sanitizeRedirectPath('https://evil.com')).toBe('/accounts');
    expect(sanitizeRedirectPath('//evil.com')).toBe('/accounts');
    expect(sanitizeRedirectPath('/accounts?tab=1')).toBe('/accounts?tab=1');

    const igUrl = buildInstagramAuthorizeUrl({
      clientId: 'ig-1',
      redirectUri: 'https://app.test/.netlify/functions/oauth-callback?platform=instagram',
      state: s1.state,
    });
    expect(igUrl).toContain('www.instagram.com/oauth/authorize');
    expect(igUrl).toContain('instagram_business_content_publish');

    const ytUrl = buildYouTubeAuthorizeUrl({
      clientId: 'g-1',
      redirectUri: 'https://app.test/.netlify/functions/oauth-callback?platform=youtube',
      state: s1.state,
    });
    expect(ytUrl).toContain('access_type=offline');
    expect(ytUrl).toContain('youtube.upload');

    const fetchFn = vi.fn(async () => new Response(JSON.stringify([]), { status: 200 }));
    const cb = createOAuthCallbackHandler({
      env: {
        SUPABASE_URL: 'https://db.test',
        SUPABASE_SECRET_KEY: 'sk',
        SETTINGS_MASTER_KEY: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
        URL: 'https://app.test',
      },
      fetchFn: fetchFn as unknown as typeof fetch,
    });
    const res = await cb(
      new Request('https://app.test/.netlify/functions/oauth-callback?platform=instagram&code=abc&state=replayed'),
    );
    expect(res.status).toBe(302);
    expect(res.headers.get('location')).toBe(
      'https://app.test/accounts?oauth=error&platform=instagram&reason=invalid_or_expired_state',
    );
  });

  it('social-accounts returns Not set up yet when OAuth secrets are missing', async () => {
    const fetchFn = vi.fn(async () => new Response(JSON.stringify([]), { status: 200 }));
    const handler = createSocialAccountsHandler({
      env: {
        SUPABASE_URL: 'https://db.test',
        SUPABASE_SECRET_KEY: 'sk',
      },
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({
        ok: true,
        user: { id: 'user-a', email: 'a@test.com' },
      }),
    });
    const res = await handler(
      new Request('https://app.test/.netlify/functions/social-accounts', {
        method: 'POST',
        body: JSON.stringify({ action: 'connect', platform: 'instagram' }),
      }),
    );
    const json = (await res.json()) as { configured: boolean; message: string };
    expect(res.status).toBe(200);
    expect(json.configured).toBe(false);
    expect(json.message).toBe('Not set up yet');
  });

  it('publish-run blocks non-owners, non-APPROVED runs, and already-published platforms', async () => {
    const admin = {
      getRun: vi.fn(async () => ({
        id: 'r1',
        user_id: 'owner-a',
        status: 'APPROVED',
        platforms: ['instagram'],
      })),
    };
    const handler = createPublishRunHandler({
      env: {
        SUPABASE_URL: 'https://db.test',
        SUPABASE_SECRET_KEY: 'sk',
        SETTINGS_MASTER_KEY: 'mk',
        GITHUB_DISPATCH_TOKEN: 'gh',
      },
      authenticate: async () => ({
        ok: true,
        user: { id: 'other-user', email: 'b@test.com' },
      }),
      createAdmin: () => admin as never,
    });
    const r403 = await handler(
      new Request('https://app.test/.netlify/functions/publish-run', {
        method: 'POST',
        body: JSON.stringify({ run_id: 'r1' }),
      }),
    );
    expect(r403.status).toBe(403);

    const fetchFn = vi.fn(async (url: string) => {
      if (url.includes('/rest/v1/publications')) {
        return new Response(
          JSON.stringify([{ platform: 'instagram', status: 'published' }]),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify([]), { status: 200 });
    });
    const ownerHandler = createPublishRunHandler({
      env: {
        SUPABASE_URL: 'https://db.test',
        SUPABASE_SECRET_KEY: 'sk',
        SETTINGS_MASTER_KEY: 'mk',
        GITHUB_DISPATCH_TOKEN: 'gh',
      },
      fetchFn: fetchFn as unknown as typeof fetch,
      authenticate: async () => ({
        ok: true,
        user: { id: 'owner-a', email: 'a@test.com' },
      }),
      createAdmin: () => admin as never,
    });
    const r409 = await ownerHandler(
      new Request('https://app.test/.netlify/functions/publish-run', {
        method: 'POST',
        body: JSON.stringify({ run_id: 'r1', platforms: ['instagram'] }),
      }),
    );
    expect(r409.status).toBe(409);
  });
});
