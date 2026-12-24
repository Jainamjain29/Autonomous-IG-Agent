export interface GitHubDispatchConfig {
  githubDispatchToken: string;
  githubRepo: string;
  githubWorkflowFile: string;
  githubRef: string;
}

export type DispatchResult =
  | { ok: true }
  | { ok: false; error: string; status: number };

export type DispatchWorkflowFn = (
  jobId: string,
  config: GitHubDispatchConfig,
) => Promise<DispatchResult>;

function redactToken(text: string, token: string): string {
  if (!token || !text) return text;
  return text.split(token).join('[REDACTED]');
}

/**
 * Trigger the GitHub Actions workflow_dispatch event passing ONLY { job_id }.
 */
export async function dispatchMakeReelWorkflow(
  jobId: string,
  config: GitHubDispatchConfig,
  fetchFn: typeof fetch = fetch,
): Promise<DispatchResult> {
  const url = `https://api.github.com/repos/${config.githubRepo}/actions/workflows/${encodeURIComponent(config.githubWorkflowFile)}/dispatches`;

  let res: Response;
  try {
    res = await fetchFn(url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${config.githubDispatchToken}`,
        Accept: 'application/vnd.github+json',
        'Content-Type': 'application/json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'StreamOvate-Studio-Functions',
      },
      body: JSON.stringify({
        ref: config.githubRef,
        inputs: {
          job_id: jobId,
        },
      }),
      signal: AbortSignal.timeout(10_000),
    });
  } catch (err) {
    const raw = err instanceof Error ? err.message : 'Network error';
    return {
      ok: false,
      status: 502,
      error: `Could not reach GitHub Actions to start the worker: ${redactToken(raw, config.githubDispatchToken)}`,
    };
  }

  if (!res.ok) {
    let detail = '';
    try {
      detail = (await res.text()).slice(0, 200);
    } catch {
      detail = '';
    }
    const safeDetail = redactToken(detail, config.githubDispatchToken);
    return {
      ok: false,
      status: res.status,
      error: safeDetail
        ? `GitHub Actions rejected the dispatch request (HTTP ${res.status}): ${safeDetail}`
        : `GitHub Actions rejected the dispatch request (HTTP ${res.status}).`,
    };
  }

  return { ok: true };
}
