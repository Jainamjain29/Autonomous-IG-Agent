import { DEFAULT_SUPABASE_PUBLISHABLE_KEY, getConfig } from './config';
import { errorResponse } from './response';

export interface AuthenticatedUser {
  id: string;
  email: string | null;
}

export type AuthResult =
  | { ok: true; user: AuthenticatedUser }
  | { ok: false; response: Response };

export type AuthenticateFn = (req: Request) => Promise<AuthResult>;

export function extractBearerToken(req: Request): string | null {
  const header = req.headers.get('authorization');
  if (!header) return null;
  const match = /^Bearer\s+(.+)$/i.exec(header.trim());
  if (!match) return null;
  const token = match[1].trim();
  return token.length > 0 ? token : null;
}

export interface AuthOptions {
  supabaseUrl?: string;
  apiKey?: string;
  fetchFn?: typeof fetch;
  env?: NodeJS.ProcessEnv;
}

/**
 * Verify a Supabase access token against GET <SUPABASE_URL>/auth/v1/user.
 * Never accepts a user_id from the request body or query string.
 */
export async function authenticateRequest(
  req: Request,
  opts: AuthOptions = {},
): Promise<AuthResult> {
  const token = extractBearerToken(req);
  if (!token) {
    return {
      ok: false,
      response: errorResponse('Unauthorized: missing bearer token.', 401),
    };
  }

  const config = getConfig(opts.env);
  const supabaseUrl = (opts.supabaseUrl ?? config.supabaseUrl).replace(/\/+$/, '');
  const apiKey =
    opts.apiKey ?? config.supabaseSecretKey ?? DEFAULT_SUPABASE_PUBLISHABLE_KEY;
  const fetchFn = opts.fetchFn ?? fetch;

  let res: Response;
  try {
    res = await fetchFn(`${supabaseUrl}/auth/v1/user`, {
      method: 'GET',
      headers: {
        apikey: apiKey,
        Authorization: `Bearer ${token}`,
      },
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    return {
      ok: false,
      response: errorResponse('Unable to verify session right now.', 401),
    };
  }

  if (!res.ok) {
    return {
      ok: false,
      response: errorResponse('Unauthorized: invalid or expired session.', 401),
    };
  }

  try {
    const data = (await res.json()) as { id?: unknown; email?: unknown };
    if (typeof data.id !== 'string' || !data.id.trim()) {
      return {
        ok: false,
        response: errorResponse('Unauthorized: invalid session payload.', 401),
      };
    }
    return {
      ok: true,
      user: {
        id: data.id.trim(),
        email: typeof data.email === 'string' ? data.email : null,
      },
    };
  } catch {
    return {
      ok: false,
      response: errorResponse('Unauthorized: invalid session response.', 401),
    };
  }
}
