import { describe, expect, it, beforeEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import type { Session, User } from '@supabase/supabase-js';

// Hoisted mock state for Supabase client
const mockState = vi.hoisted(() => ({
  session: null as Session | null,
  signInWithPassword: vi.fn(),
  signUp: vi.fn(),
  signOut: vi.fn(),
  resetPasswordForEmail: vi.fn(),
  updateUser: vi.fn(),
  runs: [] as Array<Record<string, unknown>>,
  agentSettings: [] as Array<Record<string, unknown>>,
  lastInsert: null as Record<string, unknown> | null,
  lastUpdate: null as Record<string, unknown> | null,
  lastUpsert: null as Record<string, unknown> | null,
  deletedId: null as string | null,
  fromError: null as { message: string } | null,
}));

vi.mock('../lib/supabase', () => ({
  supabase: {
    auth: {
      getSession: vi.fn(async () => ({ data: { session: mockState.session }, error: null })),
      onAuthStateChange: vi.fn(() => ({
        data: { subscription: { unsubscribe: vi.fn() } },
      })),
      signInWithPassword: (...args: unknown[]) => mockState.signInWithPassword(...args),
      signUp: (...args: unknown[]) => mockState.signUp(...args),
      signOut: (...args: unknown[]) => mockState.signOut(...args),
      resetPasswordForEmail: (...args: unknown[]) => mockState.resetPasswordForEmail(...args),
      updateUser: (...args: unknown[]) => mockState.updateUser(...args),
    },
    from: vi.fn((table: string) => {
      if (table === 'runs') {
        const makeRunQuery = () => ({
          select: () => makeRunQuery(),
          eq: (_col: string, val: unknown) => {
            if (_col === 'id') {
              return {
                eq: () => ({
                  maybeSingle: async () => ({
                    data: mockState.runs.find((r) => r.id === val) ?? null,
                    error: mockState.fromError,
                  }),
                }),
              };
            }
            return {
              order: async () => ({
                data: mockState.fromError ? null : mockState.runs,
                error: mockState.fromError,
              }),
            };
          },
          insert: (payload: Record<string, unknown>) => {
            mockState.lastInsert = payload;
            const row = {
              id: 'run-new-1',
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
            const chain = {
              eq: () => chain,
              select: () => ({
                single: async () => {
                  const updated = { ...mockState.runs[0], ...payload };
                  mockState.runs = [updated];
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
        });
        return makeRunQuery();
      }

      if (table === 'agent_settings') {
        return {
          select: () => ({
            eq: async () => ({
              data: mockState.fromError ? null : mockState.agentSettings,
              error: mockState.fromError,
            }),
          }),
          upsert: (payload: Record<string, unknown>) => {
            mockState.lastUpsert = payload;
            return {
              select: () => ({
                single: async () => ({ data: payload, error: mockState.fromError }),
              }),
            };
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
  mockState.agentSettings = [];
  mockState.lastInsert = null;
  mockState.lastUpdate = null;
  mockState.lastUpsert = null;
  mockState.deletedId = null;
  mockState.fromError = null;
  mockState.signInWithPassword.mockReset();
  mockState.signUp.mockReset();
  mockState.signOut.mockReset();
  mockState.resetPasswordForEmail.mockReset();
  mockState.updateUser.mockReset();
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

describe('Signed-out redirects', () => {
  it.each(['/', '/create', '/settings', '/accounts', '/reels/abc'])(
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

    await user.type(screen.getByLabelText('Display name'), 'Jainam');
    await user.type(screen.getByLabelText('Email'), 'jainam@example.com');
    await user.type(screen.getByLabelText('Password'), 'StrongPass123');
    await user.click(screen.getByRole('button', { name: 'Sign up' }));

    expect(await screen.findByRole('status')).toHaveTextContent(/confirm your email/i);
  });

  it('handles forgot password email rate limit error', async () => {
    const user = userEvent.setup();
    mockState.resetPasswordForEmail.mockResolvedValue({
      error: { code: 'over_email_send_rate_limit', message: 'Email rate limit exceeded' },
    });
    renderApp('/forgot-password');

    await user.type(screen.getByLabelText('Email'), 'jainam@example.com');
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

  it('validates and saves a draft Reel in Create Reel', async () => {
    const user = userEvent.setup();
    renderApp('/create');

    await screen.findByRole('heading', { name: 'Create Reel' });
    await user.click(screen.getByRole('button', { name: 'Save draft' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/enter a topic/i);

    await user.type(screen.getByLabelText('Topic'), 'What is an AI agent?');
    await user.click(screen.getByRole('button', { name: 'Save draft' }));

    await waitFor(() => {
      expect(mockState.lastInsert).toMatchObject({
        user_id: 'user-123',
        mode: 'topic',
        topic: 'What is an AI agent?',
        status: 'DRAFT',
        video_engine: 'ai_code',
        voice: 'en-IN-PrabhatNeural',
      });
    });
    expect(await screen.findByText(/Making Reels from the website is coming in the next update/i)).toBeInTheDocument();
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

    expect(await screen.findByText('Original topic')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Edit draft' }));
    const topicInput = screen.getByLabelText('Topic');
    await user.clear(topicInput);
    await user.type(topicInput, 'Updated topic');
    await user.click(screen.getByRole('button', { name: 'Save changes' }));

    await waitFor(() => {
      expect(mockState.lastUpdate).toMatchObject({ topic: 'Updated topic' });
    });
    expect(await screen.findByText('Updated topic')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Delete draft' }));
    await user.click(screen.getByRole('button', { name: 'Confirm delete' }));
    await waitFor(() => {
      expect(mockState.deletedId).toBe('run-1');
    });
    expect(await screen.findByRole('heading', { name: 'No Reels yet' })).toBeInTheDocument();
  });

  it('saves AI Settings for Content without any API key input', async () => {
    const user = userEvent.setup();
    renderApp('/settings');

    await screen.findByRole('heading', { name: 'Content' });
    expect(screen.queryByLabelText(/api key/i)).not.toBeInTheDocument();
    expect(screen.getAllByText('Coming next').length).toBe(4);

    await user.selectOptions(document.getElementById('content-provider')!, 'openai');
    await user.type(document.getElementById('content-model')!, 'gpt-4o-mini');
    await user.click(document.getElementById('content-save-btn')!);

    await waitFor(() => {
      expect(mockState.lastUpsert).toMatchObject({
        user_id: 'user-123',
        agent: 'content',
        provider: 'openai',
        model: 'gpt-4o-mini',
        backup_provider: null,
      });
    });
    expect(await screen.findByRole('status')).toHaveTextContent(/Content settings saved/i);
  });

  it('shows Instagram and YouTube as Not connected - coming next on Accounts', async () => {
    renderApp('/accounts');
    expect(await screen.findByRole('heading', { name: 'Instagram' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'YouTube' })).toBeInTheDocument();
    expect(screen.getAllByText('Not connected - coming next')).toHaveLength(2);
  });
});
