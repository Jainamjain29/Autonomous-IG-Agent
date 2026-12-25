import { createHash } from 'node:crypto';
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

export interface ApproveRunDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  fetchFn?: typeof fetch;
  now?: () => Date;
}

function canonicalize(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(canonicalize);
  }
  if (value && typeof value === 'object') {
    const sorted: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      sorted[key] = canonicalize((value as Record<string, unknown>)[key]);
    }
    return sorted;
  }
  return value;
}

export function computeApprovalHash(payload: {
  video_path: string;
  video_sha256: string;
  title: string;
  caption: string;
  hashtags: string[];
  script_result: unknown;
}): string {
  const canonicalJson = JSON.stringify(canonicalize(payload));
  return createHash('sha256').update(canonicalJson, 'utf8').digest('hex');
}

export function createApproveRunHandler(deps: ApproveRunDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));
  const now = deps.now ?? (() => new Date());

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

    const body = await readJsonBody<{ run_id?: unknown }>(req);
    if (!body || typeof body.run_id !== 'string' || !body.run_id.trim()) {
      return errorResponse('run_id is required.', 400);
    }
    const runId = body.run_id.trim();
    const userId = auth.user.id;
    const admin = createAdmin(config.supabaseUrl, supabaseSecretKey);

    try {
      const run = await admin.getRun(runId, userId);
      if (!run) {
        return errorResponse('Run not found.', 404);
      }

      if (run.status !== 'PENDING_APPROVAL') {
        return errorResponse(
          'Only runs waiting for approval can be approved.',
          409,
        );
      }

      const qcReport = run.qc_report;
      const hasFailingBlocker =
        Array.isArray(qcReport?.checks) &&
        qcReport.checks.some(
          (c) => c && c.severity === 'blocker' && c.passed === false,
        );

      if (!qcReport || qcReport.passed !== true || hasFailingBlocker) {
        return errorResponse(
          'Cannot approve this Reel because one or more required quality checks failed.',
          400,
        );
      }

      const approvalHash = computeApprovalHash({
        video_path: run.video_path ?? '',
        video_sha256:
          typeof qcReport.video_sha256 === 'string' ? qcReport.video_sha256 : '',
        title: run.title ?? '',
        caption: run.caption ?? '',
        hashtags: Array.isArray(run.hashtags) ? run.hashtags : [],
        script_result: run.script_result ?? null,
      });

      const approvedAt = now().toISOString();

      const updatedRun = await admin.updateRunIfMatch(
        run.id,
        userId,
        { status: run.status, updated_at: run.updated_at },
        {
          status: 'APPROVED',
          approval_hash: approvalHash,
          approved_at: approvedAt,
          rejected_reason: '',
        },
      );
      if (!updatedRun) {
        return errorResponse(
          'This Reel changed while approving. Please refresh and try again.',
          409,
        );
      }

      return jsonResponse({
        ok: true,
        run: updatedRun,
        run_id: run.id,
        status: 'APPROVED',
        approval_hash: approvalHash,
        approved_at: approvedAt,
      });
    } catch {
      return errorResponse('Could not approve this Reel right now.', 500);
    }
  };
}

export default createApproveRunHandler();
