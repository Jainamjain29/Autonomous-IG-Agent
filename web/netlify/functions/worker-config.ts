import { getWorkerConfigStatus } from './_lib/config';
import { jsonResponse, methodNotAllowed } from './_lib/response';

export interface WorkerConfigDeps {
  env?: NodeJS.ProcessEnv;
}

export function createWorkerConfigHandler(deps: WorkerConfigDeps = {}) {
  return async (req: Request): Promise<Response> => {
    if (req.method !== 'GET') {
      return methodNotAllowed(['GET']);
    }

    const status = getWorkerConfigStatus(deps.env);
    return jsonResponse({
      configured: status.configured,
      missing: status.missing,
    });
  };
}

export default createWorkerConfigHandler();
