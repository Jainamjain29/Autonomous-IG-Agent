import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import type { Session, User } from '@supabase/supabase-js';
import { formatAuthError, readOAuthErrorFromUrl } from '../lib/authErrors';

const state = vi.hoisted(() => ({
  googleEnabled: false,
  session: null as Session | null,
  signInWithOAuth: vi.fn(),
}));

vi.mock('../config', () => ({
  APP_NAME: 'StreamOvate Studio',
  SUPABASE_URL: 'https://mbfjfyesgcaobsupgecf.supabase.co',
  SUPABASE_PUBLISHABLE_KEY: 'sb_publishable_test',
  AUTH_CALLBACK_PATH: '/auth/callback',
  get GOOGLE_LOGIN_ENABLED() {
    return state.googleEnabled;
  },
}));

vi.mock('../lib/supabase', () => ({
  supabase: {
    auth: {
      getSession: vi.fn(async () => ({ data: { session: state.session }, error: null })),
      onAuthStateChange: vi.fn(() => ({
        data: { subscription: { unsubscribe: vi.fn() } },
      })),
      signInWithPassword: vi.fn(),
      signInWithOAuth: (...args: unknown[]) => state.signInWithOAuth(...args),
      signUp: vi.fn(),
      signOut: vi.fn(),
      resetPasswordForEmail: vi.fn(),
      updateUser: vi.fn(),
    },
  },
}));

import { AuthProvider } from '../lib/auth';
import { ThemeProvider } from '../lib/theme';
import { AppRoutes } from '../App';

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <ThemeProvider>
        <AuthProvider>
          <AppRoutes />
        </AuthProvider>
      </ThemeProvider>
    </MemoryRouter>,
  );
}

describe('Google login (item 9)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.googleEnabled = false;
    state.session = null;
    state.signInWithOAuth.mockResolvedValue({ data: { provider: 'google' }, error: null });
  });

  it('defaults GOOGLE_LOGIN_ENABLED to false in real config.ts', async () => {
    const actual = await vi.importActual<typeof import('../config')>('../config');
    expect(actual.GOOGLE_LOGIN_ENABLED).toBe(false);
    expect(actual.AUTH_CALLBACK_PATH).toBe('/auth/callback');
  });

  it('hides Continue with Google on Login and Signup when GOOGLE_LOGIN_ENABLED is false', async () => {
    const loginView = renderAt('/login');
    expect(await screen.findByRole('heading', { name: 'Log in' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /continue with google/i })).not.toBeInTheDocument();
    loginView.unmount();

    renderAt('/signup');
    expect(await screen.findByRole('heading', { name: 'Create account' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /continue with google/i })).not.toBeInTheDocument();
  });

  it('shows Continue with Google on Login and Signup when enabled and redirects to /auth/callback', async () => {
    const user = userEvent.setup();
    state.googleEnabled = true;

    const loginView = renderAt('/login');
    const loginBtn = await screen.findByRole('button', { name: /continue with google/i });
    await user.click(loginBtn);

    await waitFor(() => {
      expect(state.signInWithOAuth).toHaveBeenCalledWith({
        provider: 'google',
        options: {
          redirectTo: `${window.location.origin}/auth/callback`,
          queryParams: { prompt: 'select_account' },
        },
      });
    });
    loginView.unmount();

    state.signInWithOAuth.mockClear();
    renderAt('/signup');
    const signupBtn = await screen.findByRole('button', { name: /continue with google/i });
    await user.click(signupBtn);
    await waitFor(() => {
      expect(state.signInWithOAuth).toHaveBeenCalledTimes(1);
    });
  });

  it('shows clear errors for cancelled, disabled, duplicate email, and expired OAuth state', async () => {
    expect(formatAuthError({ code: 'access_denied', message: 'User denied' })).toMatch(/cancelled/i);
    expect(formatAuthError({ code: 'provider_disabled', message: 'Unsupported provider' })).toMatch(/not turned on yet/i);
    expect(formatAuthError({ code: 'identity_already_exists', message: 'Identity is already linked' })).toMatch(/already exists/i);
    expect(formatAuthError({ code: 'bad_oauth_state', message: 'Invalid flow state' })).toMatch(/expired/i);

    expect(readOAuthErrorFromUrl('?error=access_denied&error_description=User+cancelled', '')).toMatch(/cancelled/i);
    expect(readOAuthErrorFromUrl('', '#error=access_denied')).toMatch(/cancelled/i);

    const user = userEvent.setup();
    state.googleEnabled = true;
    state.signInWithOAuth.mockResolvedValue({
      data: null,
      error: { code: 'provider_disabled', message: 'Unsupported provider: provider is not enabled' },
    });
    renderAt('/login');
    await user.click(await screen.findByRole('button', { name: /continue with google/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/not turned on yet/i);
  });

  it('handles /auth/callback error and authenticated redirect', async () => {
    const errView = renderAt('/auth/callback?error=access_denied&error_description=cancelled');
    expect(await screen.findByRole('heading', { name: 'Sign-in failed' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(/cancelled/i);
    errView.unmount();

    state.session = {
      access_token: 'tok',
      refresh_token: 'ref',
      expires_in: 3600,
      token_type: 'bearer',
      user: { id: 'u1', email: 'a@b.com', app_metadata: {}, user_metadata: {}, aud: 'authenticated', created_at: '' } as User,
    };
    renderAt('/auth/callback');
    await waitFor(() => {
      expect(screen.queryByRole('heading', { name: 'Sign-in failed' })).not.toBeInTheDocument();
    });
    const logoutButtons = await screen.findAllByRole('button', { name: 'Log out' });
    expect(logoutButtons.length).toBeGreaterThanOrEqual(1);
  });
});
