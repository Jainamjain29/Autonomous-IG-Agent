import { type AuthenticateFn, authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import {
  createSupabaseAdmin,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';

const REJECTABLE_STATUSES = new Set(['PENDING_APPROVAL', 'APPROVED']);
const MAX_REASON_LENGTH = 2000;

export interface RejectRunDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  fetchFn?: typeof fetch;
}

export function createRejectRunHandler(deps: RejectRunDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));

  return async (req: Request): Promise<Response> => {
    if (req.method.toUpperCase() !== 'POST') {
      return methodNotAllowed(['POST']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(['SUPABASE_SECRET_KEY'], env);
    if (missing.length > 0) {
      return configMissingResponse(missing);
    }

    const config = getConfig(env);
    const supabaseSecretKey = config.supabaseSecretKey!;

    const authenticate =
      deps.authenticate ??
      ((r: Request) =>
        authenticateRequest(r, {
          supabaseUrl: config.supabaseUrl,
          apiKey: supabaseSecretKey,
          fetchFn: deps.fetchFn,
          env,
        }));

    const auth = await authenticate(req);
    if (!auth.ok) return auth.response;

    const body = await readJsonBody<{ run_id?: unknown; reason?: unknown }>(req);
    if (!body || typeof body.run_id !== 'string' || !body.run_id.trim()) {
      return errorResponse('run_id is required.', 400);
    }
    if (typeof body.reason !== 'string' || !body.reason.trim()) {
      return errorResponse('Please enter a reason for rejecting this Reel.', 400);
    }
    const reason = body.reason.trim();
    if (reason.length > MAX_REASON_LENGTH) {
      return errorResponse(
        `Rejection reason is too long (max ${MAX_REASON_LENGTH} characters).`,
        400,
      );
    }

    const runId = body.run_id.trim();
    const userId = auth.user.id;
    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);

    try {
      const run = await admin.getRun(runId, userId);
      if (!run) {
        return errorResponse('Run not found.', 404);
      }

      if (!REJECTABLE_STATUSES.has(run.status)) {
        return errorResponse(
          'Only pending approval or approved runs can be rejected.',
          409,
        );
      }

      const updatedRun = await admin.updateRunIfMatch(
        run.id,
        userId,
        { status: run.status },
        {
          status: 'REJECTED',
          rejected_reason: reason,
          approval_hash: '',
          approved_at: null,
        },
      );
      if (!updatedRun) {
        return errorResponse(
          'This Reel changed while rejecting. Please refresh and try again.',
          409,
        );
      }

      return jsonResponse({
        ok: true,
        run: updatedRun,
        run_id: run.id,
        status: 'REJECTED',
        rejected_reason: reason,
      });
    } catch {
      return errorResponse('Could not reject this Reel right now.', 500);
    }
  };
}

export default createRejectRunHandler();
