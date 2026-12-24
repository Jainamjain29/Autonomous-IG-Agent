export function jsonResponse(
  body: unknown,
  status = 200,
  extraHeaders: Record<string, string> = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...extraHeaders,
    },
  });
}

export function errorResponse(
  error: string,
  status = 400,
  extra: Record<string, unknown> = {},
): Response {
  return jsonResponse({ error, ...extra }, status);
}

export function configMissingResponse(missing: readonly string[]): Response {
  return jsonResponse(
    {
      error: 'Server configuration missing',
      missing: [...missing],
    },
    503,
  );
}

export function methodNotAllowed(allowed: readonly string[]): Response {
  return errorResponse(
    `Method not allowed. Use ${allowed.join(', ')}.`,
    405,
    {},
  );
}

export async function readJsonBody<T = Record<string, unknown>>(
  req: Request,
): Promise<T | null> {
  try {
    const text = await req.text();
    if (!text.trim()) return null;
    const parsed: unknown = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return null;
    }
    return parsed as T;
  } catch {
    return null;
  }
}
