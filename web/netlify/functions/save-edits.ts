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
  type RunRow,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';
import {
  checkTextCompliance,
  mergeTextChecksIntoQcReport,
  normalizeHashtags,
} from './_lib/textQc';

const EDITABLE_STATUSES = new Set([
  'PENDING_APPROVAL',
  'APPROVED',
  'DRAFT',
  'FAILED',
]);

const MAX_TITLE_INPUT_LENGTH = 500;
const MAX_CAPTION_INPUT_LENGTH = 10_000;
const MAX_HASHTAGS_INPUT_COUNT = 50;

export interface SaveEditsDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  fetchFn?: typeof fetch;
}

export function createSaveEditsHandler(deps: SaveEditsDeps = {}) {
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

    const body = await readJsonBody<{
      run_id?: unknown;
      title?: unknown;
      caption?: unknown;
      hashtags?: unknown;
      script_result?: unknown;
    }>(req);
    if (!body || typeof body.run_id !== 'string' || !body.run_id.trim()) {
      return errorResponse('run_id is required.', 400);
    }
    const runId = body.run_id.trim();

    if (body.title !== undefined && typeof body.title !== 'string') {
      return errorResponse('title must be a string.', 400);
    }
    if (body.caption !== undefined && typeof body.caption !== 'string') {
      return errorResponse('caption must be a string.', 400);
    }
    if (
      body.hashtags !== undefined &&
      (!Array.isArray(body.hashtags) ||
        body.hashtags.some((h) => typeof h !== 'string'))
    ) {
      return errorResponse('hashtags must be an array of strings.', 400);
    }

    const title = (typeof body.title === 'string' ? body.title : '').trim();
    const caption = (typeof body.caption === 'string' ? body.caption : '').trim();

    if (title.length > MAX_TITLE_INPUT_LENGTH) {
      return errorResponse(`Title is too long (max ${MAX_TITLE_INPUT_LENGTH} characters).`, 400);
    }
    if (caption.length > MAX_CAPTION_INPUT_LENGTH) {
      return errorResponse(`Caption is too long (max ${MAX_CAPTION_INPUT_LENGTH} characters).`, 400);
    }

    const rawHashtags = Array.isArray(body.hashtags) ? (body.hashtags as string[]) : [];
    if (rawHashtags.length > MAX_HASHTAGS_INPUT_COUNT) {
      return errorResponse(`Too many hashtags submitted (max ${MAX_HASHTAGS_INPUT_COUNT}).`, 400);
    }
    const hashtags = normalizeHashtags(rawHashtags);

    const userId = auth.user.id;
    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);

    try {
      const run = await admin.getRun(runId, userId);
      if (!run) {
        return errorResponse('Run not found.', 404);
      }

      if (!EDITABLE_STATUSES.has(run.status)) {
        return errorResponse(
          'This run cannot be edited in its current state.',
          409,
        );
      }

      const platforms =
        Array.isArray(run.platforms) && run.platforms.length > 0
          ? run.platforms
          : ['instagram'];

      const textChecks = checkTextCompliance({ title, caption, hashtags }, platforms);
      const qcReport = mergeTextChecksIntoQcReport(
        (run.qc_report as Record<string, unknown> | null) ?? null,
        textChecks,
      );

      const patch: Partial<RunRow> = {
        title,
        caption,
        hashtags,
        qc_report: qcReport,
      };
      if (body.script_result !== undefined) {
        patch.script_result = body.script_result;
      }

      // Editing an approved run (or any run holding an approval hash) cancels prior approval.
      const hadApproval =
        run.status === 'APPROVED' ||
        (typeof run.approval_hash === 'string' && run.approval_hash.length > 0);
      if (hadApproval) {
        patch.status = 'PENDING_APPROVAL';
        patch.approval_hash = '';
        patch.approved_at = null;
      }

      const updated = await admin.updateRunIfMatch(
        run.id,
        userId,
        { status: run.status, updated_at: run.updated_at },
        patch,
      );
      if (!updated) {
        return errorResponse(
          'This Reel changed while saving edits. Please refresh and try again.',
          409,
        );
      }

      return jsonResponse({
        ok: true,
        run: updated,
        qc_report: qcReport,
        approval_revoked: hadApproval,
      });
    } catch {
      return errorResponse('Could not save edits right now.', 500);
    }
  };
}

export default createSaveEditsHandler();
