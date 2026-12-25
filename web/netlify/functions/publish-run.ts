import { authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import { dispatchMakeReelWorkflow } from './_lib/github';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
  readJsonBody,
} from './_lib/response';
import { createSupabaseAdmin, type SupabaseAdminClient } from './_lib/supabaseAdmin';

export const DAILY_PUBLISH_LIMIT = 5;

export interface PublishRunDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
  authenticate?: typeof authenticateRequest;
  createAdmin?: (url: string, key: string) => SupabaseAdminClient;
  dispatchWorkflow?: typeof dispatchMakeReelWorkflow;
}

export function createPublishRunHandler(deps: PublishRunDeps = {}) {
  const createAdmin =
    deps.createAdmin ?? ((url, key) => createSupabaseAdmin(url, key, deps.fetchFn));
  const dispatch = deps.dispatchWorkflow ?? dispatchMakeReelWorkflow;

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
    const serviceKey = config.supabaseSecretKey!;
    const fetchImpl = deps.fetchFn ?? fetch;

    const auth = deps.authenticate
      ? await deps.authenticate(req, {
          supabaseUrl: config.supabaseUrl,
          apiKey: serviceKey,
          fetchFn: fetchImpl,
          env,
        })
      : await authenticateRequest(req, {
          supabaseUrl: config.supabaseUrl,
          apiKey: serviceKey,
          fetchFn: fetchImpl,
          env,
        });
    if (!auth.ok) return auth.response;

    const userId = auth.user.id;
    const body = await readJsonBody<Record<string, unknown>>(req);
    if (!body) return errorResponse('Invalid JSON body.', 400);

    const runId = String(body.run_id ?? '').trim();
    if (!runId) return errorResponse('run_id is required.', 400);

    const admin = createAdmin(config.supabaseUrl, serviceKey);
    const run = await admin.getRun(runId, userId);
    if (!run) return errorResponse('Reel not found.', 404);
    if (run.user_id !== userId) return errorResponse('You do not own this Reel.', 403);

    const restHeaders = {
      apikey: serviceKey,
      Authorization: `Bearer ${serviceKey}`,
      'Content-Type': 'application/json',
    };

    const action = String(body.action ?? 'publish').trim().toLowerCase();
    if (action === 'resolve_unknown') {
      const platform = String(body.platform ?? '').trim().toLowerCase();
      const resolution = String(body.resolution ?? '').trim().toLowerCase();
      if (platform !== 'instagram' && platform !== 'youtube') {
        return errorResponse('Invalid platform.', 400);
      }
      if (resolution !== 'posted' && resolution !== 'retry') {
        return errorResponse('Choose posted or retry.', 400);
      }
      const permalink = String(body.permalink ?? '').trim();
      if (resolution === 'posted' && permalink && !permalink.startsWith('https://')) {
        return errorResponse('Permalink must start with https://', 400);
      }
      const patch =
        resolution === 'posted'
          ? {
              status: 'published',
              permalink,
              error_message: '',
              published_at: new Date().toISOString(),
              updated_at: new Date().toISOString(),
            }
          : {
              status: 'failed',
              error_message: 'User confirmed post was not live. Ready to retry.',
              updated_at: new Date().toISOString(),
            };
      await fetchImpl(
        `${config.supabaseUrl}/rest/v1/publications?run_id=eq.${encodeURIComponent(runId)}&platform=eq.${platform}&user_id=eq.${encodeURIComponent(userId)}&status=eq.unknown`,
        {
          method: 'PATCH',
          headers: { ...restHeaders, Prefer: 'return=minimal' },
          body: JSON.stringify(patch),
        },
      );
      const nextStatus = resolution === 'posted' ? 'COMPLETED' : 'APPROVED';
      await admin.updateRunIfMatch(
        runId,
        userId,
        { status: 'PUBLISH_UNCERTAIN' },
        { status: nextStatus, error_message: '', updated_at: new Date().toISOString() },
      );
      return jsonResponse({ resolved: true, status: nextStatus });
    }

    if (run.status !== 'APPROVED') {
      return errorResponse(
        'Only APPROVED Reels can be published. Please approve this Reel first.',
        409,
      );
    }

    const rawPlatforms: unknown[] = Array.isArray(body.platforms) ? body.platforms : run.platforms;
    const platforms = Array.from(
      new Set(
        rawPlatforms
          .map((p: unknown) => String(p).trim().toLowerCase())
          .filter((p: string) => p === 'instagram' || p === 'youtube'),
      ),
    );
    if (platforms.length === 0) {
      return errorResponse('Select at least one platform to publish.', 400);
    }

    const privacy = String(body.youtube_privacy ?? 'private').trim().toLowerCase();
    const safePrivacy = ['private', 'unlisted', 'public'].includes(privacy) ? privacy : 'private';

    const pubResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/publications?run_id=eq.${encodeURIComponent(runId)}&select=platform,status`,
      { headers: restHeaders },
    );
    const existingPubs = pubResp.ok
      ? ((await pubResp.json()) as Array<{ platform: string; status: string }>)
      : [];
    const byPlatform = new Map(existingPubs.map((p) => [p.platform, p.status]));
    const pendingPlatforms = platforms.filter((p: string) => {
      const st = byPlatform.get(p);
      return st !== 'published' && st !== 'unknown';
    });
    if (pendingPlatforms.length === 0) {
      return errorResponse(
        'Already published or awaiting confirmation on the selected platform(s).',
        409,
      );
    }

    const dayAgo = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString();
    const qResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/quota_events?user_id=eq.${encodeURIComponent(userId)}&kind=eq.publish_started&created_at=gte.${encodeURIComponent(dayAgo)}&select=id`,
      { headers: restHeaders },
    );
    const recentPublishes = qResp.ok ? ((await qResp.json()) as Array<{ id: string }>) : [];
    if (recentPublishes.length >= DAILY_PUBLISH_LIMIT) {
      return errorResponse(
        `Daily publish limit reached (${DAILY_PUBLISH_LIMIT} per 24 hours).`,
        429,
      );
    }

    const acctResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/social_accounts?user_id=eq.${encodeURIComponent(userId)}&status=eq.connected&select=platform`,
      { headers: restHeaders },
    );
    const connected = acctResp.ok
      ? new Set(((await acctResp.json()) as Array<{ platform: string }>).map((r) => r.platform))
      : new Set<string>();
    const missingAccts = pendingPlatforms.filter((p: string) => !connected.has(p));
    if (missingAccts.length > 0) {
      return errorResponse(
        `Connect ${missingAccts.map((p: string) => (p === 'instagram' ? 'Instagram' : 'YouTube')).join(' and ')} in Accounts first.`,
        400,
      );
    }

    const activeJobs = await admin.listActiveJobs(userId);
    if (activeJobs.length > 0) {
      return errorResponse('Another job is already running for your account.', 409);
    }

    const job = await admin.insertJob({
      user_id: userId,
      run_id: runId,
      type: 'publish' as 'make_reel',
      status: 'queued',
    });

    await fetchImpl(`${config.supabaseUrl}/rest/v1/jobs?id=eq.${encodeURIComponent(job.id)}`, {
      method: 'PATCH',
      headers: { ...restHeaders, Prefer: 'return=minimal' },
      body: JSON.stringify({
        payload: { platforms: pendingPlatforms, youtube_privacy: safePrivacy },
      }),
    });

    const locked = await admin.updateRunIfMatch(
      runId,
      userId,
      { status: 'APPROVED' },
      { status: 'PUBLISHING', error_message: '', updated_at: new Date().toISOString() },
    );
    if (!locked) {
      await admin.updateJob(job.id, { status: 'failed', error: 'Run changed while starting publish.' });
      return errorResponse('This Reel changed while starting publish. Please refresh.', 409);
    }

    await fetchImpl(`${config.supabaseUrl}/rest/v1/quota_events`, {
      method: 'POST',
      headers: { ...restHeaders, Prefer: 'return=minimal' },
      body: JSON.stringify({
        user_id: userId,
        kind: 'publish_started',
        ref_id: runId,
      }),
    });

    const dispatchRes = await dispatch(
      job.id,
      {
        githubDispatchToken: config.githubDispatchToken!,
        githubRepo: config.githubRepo,
        githubWorkflowFile: config.githubWorkflowFile,
        githubRef: config.githubRef,
      },
      fetchImpl,
    );
    if (!dispatchRes.ok) {
      await admin.updateJob(job.id, { status: 'failed', error: 'Failed to dispatch publish worker.' });
      await admin.updateRunIfMatch(
        runId,
        userId,
        { status: 'PUBLISHING' },
        { status: 'APPROVED', error_message: 'Could not start publish worker. Please try again.' },
      );
      return errorResponse('Could not start publish worker. Please try again.', 502);
    }

    return jsonResponse({
      status: 'PUBLISHING',
      job_id: job.id,
      platforms: pendingPlatforms,
    });
  };
}

export default createPublishRunHandler();
