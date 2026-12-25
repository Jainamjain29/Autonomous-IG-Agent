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
  type RunRow,
  SupabaseAdminError,
  type SupabaseAdminClient,
} from './_lib/supabaseAdmin';

const RESUMABLE_STATUSES = new Set([
  'INTERRUPTED',
  'FAILED',
  'WAITING_FOR_QUOTA',
]);

const STALE_JOB_MINUTES = 10;

const AGENT_LABELS: Record<AgentId, string> = {
  content: 'Content',
  video_gen: 'Video',
  qc: 'Quality Check',
  insight: 'Insights',
};

export interface ResumeRunDeps {
  env?: NodeJS.ProcessEnv;
  authenticate?: AuthenticateFn;
  createAdmin?: (supabaseUrl: string, secretKey: string) => SupabaseAdminClient;
  dispatchWorkflow?: DispatchWorkflowFn;
  fetchFn?: typeof fetch;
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
      return `Missing API key for ${AGENT_LABELS[agent]} (${provider}). Add it in Settings before resuming.`;
    }
  }

  if (run.video_engine === 'google_video') {
    if (!hasKeyForAgent(keys, 'gemini', 'video_gen')) {
      return 'Google Video requires a Gemini API key. Add a Gemini key in Settings before resuming.';
    }
  }

  return null;
}

export function createResumeRunHandler(deps: ResumeRunDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));
  const dispatchWorkflow: DispatchWorkflowFn =
    deps.dispatchWorkflow ??
    ((jobId, cfg) => dispatchMakeReelWorkflow(jobId, cfg, deps.fetchFn));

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

      if (!RESUMABLE_STATUSES.has(run.status)) {
        return errorResponse(
          'Only interrupted, failed, or quota-paused runs can be resumed.',
          409,
        );
      }

      await admin.markStaleJobs(STALE_JOB_MINUTES);

      const [settings, keys] = await Promise.all([
        admin.listAgentSettings(userId),
        admin.listApiKeys(userId),
      ]);
      const missingKeyMessage = findMissingApiKeyMessage(run, settings, keys);
      if (missingKeyMessage) {
        return errorResponse(missingKeyMessage, 400);
      }

      const activeJobs = await admin.listActiveJobs(userId);
      if (activeJobs.length > 0) {
        return errorResponse(
          'You already have an active Reel job in progress. Please wait for it to finish or cancel it first.',
          409,
        );
      }

      // Resumes intentionally do NOT count against the 3-new-Reels/day limit.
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
        const updatedRun = await admin.updateRunIfMatch(
          run.id,
          userId,
          { status: run.status },
          {
            status: 'QUEUED',
            error_message: '',
          },
        );
        if (!updatedRun) {
          const conflictMsg =
            'This Reel changed while resuming. Please refresh and try again.';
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

        const dispatch = await dispatchWorkflow(job.id, {
          githubDispatchToken,
          githubRepo: config.githubRepo,
          githubWorkflowFile: config.githubWorkflowFile,
          githubRef: config.githubRef,
        });

        if (!dispatch.ok) {
          const failMsg = dispatch.error || 'Could not resume the Reel worker.';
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
            error: 'Could not resume this Reel right now.',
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
      return errorResponse('Could not resume this Reel right now.', 500);
    }
  };
}

export default createResumeRunHandler();
