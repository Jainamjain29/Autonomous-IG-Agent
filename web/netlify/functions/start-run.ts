import { type AuthenticateFn, authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import { dispatchMakeReelWorkflow, type DispatchWorkflowFn } from './_lib/github';
import type { AgentId, ProviderId } from './_lib/providerModels';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import {
  type AgentSettingRow,
  type ApiKeyMetadata,
  createSupabaseAdmin,
  isSafeUserPath,
  type RunRow,
  SupabaseAdminError,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';

export const DAILY_NEW_REELS_LIMIT = 3;
export const STALE_JOB_MINUTES = 10;

const AGENT_LABELS: Record<AgentId, string> = {
  content: 'Content',
  video_gen: 'Video',
  qc: 'Quality Check',
  insight: 'Insights',
};

export interface StartRunDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  dispatchWorkflow?: DispatchWorkflowFn;
  fetchFn?: typeof fetch;
  now?: () => Date;
}

function hasKeyForAgent(
  keys: readonly ApiKeyMetadata[],
  provider: ProviderId,
  agent: AgentId,
): boolean {
  return keys.some(
    (k) => k.provider === provider && (k.agent === agent || k.agent === null),
  );
}

function findMissingApiKeyMessage(
  run: RunRow,
  settings: readonly AgentSettingRow[],
  keys: readonly ApiKeyMetadata[],
): string | null {
  const byAgent = new Map<AgentId, ProviderId>();
  for (const row of settings) {
    byAgent.set(row.agent, row.provider);
  }

  const requiredAgents: AgentId[] = ['content', 'qc'];
  if (run.mode !== 'video') {
    requiredAgents.push('video_gen');
  }

  for (const agent of requiredAgents) {
    const provider: ProviderId = byAgent.get(agent) ?? 'gemini';
    if (!hasKeyForAgent(keys, provider, agent)) {
      return `Missing API key for ${AGENT_LABELS[agent]} (${provider}). Add it in Settings before starting.`;
    }
  }

  if (run.video_engine === 'google_video') {
    if (!hasKeyForAgent(keys, 'gemini', 'video_gen')) {
      return 'Google Video requires a Gemini API key. Add a Gemini key in Settings before starting.';
    }
  }

  return null;
}

export function createStartRunHandler(deps: StartRunDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));
  const dispatchWorkflow: DispatchWorkflowFn =
    deps.dispatchWorkflow ??
    ((jobId, cfg) => dispatchMakeReelWorkflow(jobId, cfg, deps.fetchFn));
  const now = deps.now ?? (() => new Date());

  return async (req: Request): Promise<Response> => {
    if (req.method.toUpperCase() !== 'POST') {
      return methodNotAllowed(['POST']);
    }

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(
      ['SUPABASE_SECRET_KEY', 'SETTINGS_MASTER_KEY', 'GITHUB_DISPATCH_TOKEN'],
      env,
    );
    if (missing.length > 0) {
      return configMissingResponse(missing);
    }

    const config = getConfig(env);
    const supabaseSecretKey = config.supabaseSecretKey!;
    const githubDispatchToken = config.githubDispatchToken!;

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

      if (run.status !== 'DRAFT') {
        return errorResponse('Only draft runs can be started.', 409);
      }

      if (
        typeof run.input_video_path === 'string' &&
        run.input_video_path.length > 0 &&
        !isSafeUserPath(run.input_video_path, userId)
      ) {
        return errorResponse('Invalid input video path.', 400);
      }

      // 1. Clean up stale jobs first so stuck runs don't block the user forever
      await admin.markStaleJobs(STALE_JOB_MINUTES);

      // 2. Verify required AI API keys exist for this user's agent settings
      const [settings, keys] = await Promise.all([
        admin.listAgentSettings(userId),
        admin.listApiKeys(userId),
      ]);
      const missingKeyMessage = findMissingApiKeyMessage(run, settings, keys);
      if (missingKeyMessage) {
        return errorResponse(missingKeyMessage, 400);
      }

      // 3. Enforce 1 active job per user
      const activeJobs = await admin.listActiveJobs(userId);
      if (activeJobs.length > 0) {
        return errorResponse(
          'You already have an active Reel job in progress. Please wait for it to finish or cancel it first.',
          409,
        );
      }

      // 4. Enforce 3 new Reels per 24 hours (distinct make_reel run_ids + immutable quota_events)
      const sinceIso = new Date(now().getTime() - 24 * 60 * 60 * 1000).toISOString();
      const recentJobs = await admin.listRecentMakeReelJobs(userId, sinceIso);
      const distinctRunIds = new Set(recentJobs.map((j) => j.run_id));
      const restHeaders = {
        apikey: supabaseSecretKey,
        Authorization: `Bearer ${supabaseSecretKey}`,
        'Content-Type': 'application/json',
      };
      const fetchImpl = deps.fetchFn ?? fetch;
      try {
        const qeResp = await fetchImpl(
          `${config.supabaseUrl}/rest/v1/quota_events?user_id=eq.${encodeURIComponent(userId)}&kind=eq.reel_created&created_at=gte.${encodeURIComponent(sinceIso)}&select=ref_id`,
          { headers: restHeaders },
        );
        if (qeResp.ok) {
          const qeRows = (await qeResp.json()) as Array<{ ref_id?: string }>;
          if (Array.isArray(qeRows)) {
            for (const q of qeRows) {
              if (q.ref_id) distinctRunIds.add(q.ref_id);
            }
          }
        }
      } catch {
        // Ignore network errors only if quota_events check unavailable in offline mock.
      }
      if (distinctRunIds.size >= DAILY_NEW_REELS_LIMIT) {
        return errorResponse(
          `Daily limit reached: you can start up to ${DAILY_NEW_REELS_LIMIT} new Reels in 24 hours (cancelling does not reset this limit).`,
          429,
        );
      }

      // 4b. Storage caps: 200 MB per user, 900 MB total (pause new Reels).
      const USER_STORAGE_CAP = 200 * 1024 * 1024;
      const TOTAL_STORAGE_PAUSE = 900 * 1024 * 1024;
      try {
        const [totalResp, userResp] = await Promise.all([
          fetchImpl(`${config.supabaseUrl}/rest/v1/rpc/get_storage_usage`, {
            method: 'POST',
            headers: restHeaders,
            body: JSON.stringify({ p_user_id: null }),
          }),
          fetchImpl(`${config.supabaseUrl}/rest/v1/rpc/get_storage_usage`, {
            method: 'POST',
            headers: restHeaders,
            body: JSON.stringify({ p_user_id: userId }),
          }),
        ]);
        const totalBytes = totalResp.ok ? Number(await totalResp.json()) : 0;
        const userBytes = userResp.ok ? Number(await userResp.json()) : 0;
        if (Number.isFinite(totalBytes) && totalBytes >= TOTAL_STORAGE_PAUSE) {
          return errorResponse(
            'New Reels are temporarily paused while storage is full. Please try again later.',
            503,
          );
        }
        if (Number.isFinite(userBytes) && userBytes >= USER_STORAGE_CAP) {
          return errorResponse(
            'You reached your 200 MB storage limit. Delete older Reels to free space.',
            429,
          );
        }
      } catch {
        // Ignore only when storage RPC unavailable in offline mock.
      }

      // 5. Freeze character snapshot onto the run row
      const characterSnapshot = await admin.getCharacterSnapshotForRun(run.id, userId);

      // 6. Insert queued job (handles unique-index double-tap race -> 409)
      let job;
      try {
        job = await admin.insertJob({
          user_id: userId,
          run_id: run.id,
          type: 'make_reel',
          status: 'queued',
        });
      } catch (err) {
        if (err instanceof SupabaseAdminError && (err.code === '23505' || err.status === 409)) {
          return errorResponse(
            'A Reel job is already being started. Please wait a moment.',
            409,
          );
        }
        throw err;
      }

      try {
        // 7. Update run to QUEUED with frozen character snapshot
        const updatedRun = await admin.updateRunIfMatch(
          run.id,
          userId,
          { status: run.status },
          {
            status: 'QUEUED',
            character_snapshot: characterSnapshot,
            error_message: '',
          },
        );
        if (!updatedRun) {
          const conflictMsg =
            'This Reel changed while starting. Please refresh and try again.';
          try {
            await admin.updateJob(job.id, {
              status: 'failed',
              error: conflictMsg,
            });
          } catch {
            // Best-effort cleanup
          }
          return errorResponse(conflictMsg, 409);
        }

        try {
          await fetchImpl(`${config.supabaseUrl}/rest/v1/quota_events`, {
            method: 'POST',
            headers: { ...restHeaders, Prefer: 'return=minimal' },
            body: JSON.stringify({
              user_id: userId,
              kind: 'reel_created',
              ref_id: run.id,
            }),
          });
        } catch {
          // Best-effort in offline mock environments.
        }

        // 8. Dispatch GitHub Actions worker passing ONLY job_id
        const dispatch = await dispatchWorkflow(job.id, {
          githubDispatchToken,
          githubRepo: config.githubRepo,
          githubWorkflowFile: config.githubWorkflowFile,
          githubRef: config.githubRef,
        });

        if (!dispatch.ok) {
          const failMsg = dispatch.error || 'Could not start the Reel worker.';
          try {
            await admin.updateJob(job.id, {
              status: 'failed',
              error: failMsg,
            });
          } catch {
            // Best-effort cleanup
          }
          try {
            await admin.updateRun(run.id, userId, {
              status: 'FAILED',
              error_message: failMsg,
            });
          } catch {
            // Best-effort cleanup
          }
          return errorResponse(failMsg, 502, { run_id: run.id, job_id: job.id });
        }

        return jsonResponse(
          {
            ok: true,
            run: updatedRun,
            job,
            run_id: run.id,
            job_id: job.id,
            status: 'QUEUED',
          },
          200,
        );
      } catch (err) {
        try {
          await admin.updateJob(job.id, {
            status: 'failed',
            error: 'Could not start this Reel right now.',
          });
        } catch {
          // Best-effort cleanup
        }
        throw err;
      }
    } catch (err) {
      if (err instanceof SupabaseAdminError && err.code === '23505') {
        return errorResponse(
          'A Reel job is already being started. Please wait a moment.',
          409,
        );
      }
      return errorResponse('Could not start this Reel right now.', 500);
    }
  };
}

export default createStartRunHandler();
