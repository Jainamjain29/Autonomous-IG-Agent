export const DEFAULT_SUPABASE_URL = 'https://mbfjfyesgcaobsupgecf.supabase.co';
export const DEFAULT_SUPABASE_PUBLISHABLE_KEY =
  'sb_publishable_cpg3Ye4J3AaHmPU_r_dOjw_CLQWYkoK';
export const DEFAULT_GITHUB_REPO = 'Jainamjain29/Autonomous-IG-Agent';
export const DEFAULT_GITHUB_WORKFLOW_FILE = 'make-reel.yml';
export const DEFAULT_GITHUB_REF = 'main';

export type RequiredSecretName =
  | 'SUPABASE_SECRET_KEY'
  | 'SETTINGS_MASTER_KEY'
  | 'GITHUB_DISPATCH_TOKEN';

export const ALL_WORKER_SECRETS: readonly RequiredSecretName[] = [
  'SUPABASE_SECRET_KEY',
  'SETTINGS_MASTER_KEY',
  'GITHUB_DISPATCH_TOKEN',
];

export interface ServerConfig {
  supabaseUrl: string;
  supabaseSecretKey: string | undefined;
  settingsMasterKey: string | undefined;
  githubDispatchToken: string | undefined;
  githubRepo: string;
  githubWorkflowFile: string;
  githubRef: string;
  igAppId: string | undefined;
  igAppSecret: string | undefined;
  googleClientId: string | undefined;
  googleClientSecret: string | undefined;
  adminUserIds: string[];
  publicSiteUrl: string | undefined;
}

function readEnv(env: NodeJS.ProcessEnv, name: string): string | undefined {
  const value = env[name];
  if (typeof value !== 'string') return undefined;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : undefined;
}

export function getConfig(env: NodeJS.ProcessEnv = process.env): ServerConfig {
  const supabaseUrl = (
    readEnv(env, 'SUPABASE_URL') ?? DEFAULT_SUPABASE_URL
  ).replace(/\/+$/, '');
  const rawAdmins = readEnv(env, 'ADMIN_USER_IDS') ?? '';
  const adminUserIds = rawAdmins
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  const rawSiteUrl = readEnv(env, 'URL') ?? readEnv(env, 'SITE_URL');

  return {
    supabaseUrl,
    supabaseSecretKey: readEnv(env, 'SUPABASE_SECRET_KEY'),
    settingsMasterKey: readEnv(env, 'SETTINGS_MASTER_KEY'),
    githubDispatchToken: readEnv(env, 'GITHUB_DISPATCH_TOKEN'),
    githubRepo: readEnv(env, 'GITHUB_REPO') ?? DEFAULT_GITHUB_REPO,
    githubWorkflowFile:
      readEnv(env, 'GITHUB_WORKFLOW_FILE') ?? DEFAULT_GITHUB_WORKFLOW_FILE,
    githubRef: readEnv(env, 'GITHUB_REF') ?? DEFAULT_GITHUB_REF,
    igAppId: readEnv(env, 'IG_APP_ID'),
    igAppSecret: readEnv(env, 'IG_APP_SECRET'),
    googleClientId: readEnv(env, 'GOOGLE_CLIENT_ID'),
    googleClientSecret: readEnv(env, 'GOOGLE_CLIENT_SECRET'),
    adminUserIds,
    publicSiteUrl: rawSiteUrl ? rawSiteUrl.replace(/\/+$/, '') : undefined,
  };
}

export function getMissingSecrets(
  required: readonly RequiredSecretName[],
  env: NodeJS.ProcessEnv = process.env,
): RequiredSecretName[] {
  const config = getConfig(env);
  const missing: RequiredSecretName[] = [];

  for (const name of required) {
    if (name === 'SUPABASE_SECRET_KEY' && !config.supabaseSecretKey) {
      missing.push(name);
    } else if (name === 'SETTINGS_MASTER_KEY' && !config.settingsMasterKey) {
      missing.push(name);
    } else if (name === 'GITHUB_DISPATCH_TOKEN' && !config.githubDispatchToken) {
      missing.push(name);
    }
  }

  return missing;
}

export function getWorkerConfigStatus(env: NodeJS.ProcessEnv = process.env): {
  configured: boolean;
  missing: RequiredSecretName[];
} {
  const missing = getMissingSecrets(ALL_WORKER_SECRETS, env);
  return {
    configured: missing.length === 0,
    missing,
  };
}

export function getPlatformOAuthConfigured(env: NodeJS.ProcessEnv = process.env): {
  instagram: boolean;
  youtube: boolean;
} {
  const cfg = getConfig(env);
  return {
    instagram: Boolean(cfg.igAppId && cfg.igAppSecret && cfg.settingsMasterKey),
    youtube: Boolean(
      cfg.googleClientId && cfg.googleClientSecret && cfg.settingsMasterKey,
    ),
  };
}

export function getAllMissingSecretNames(env: NodeJS.ProcessEnv = process.env): string[] {
  const names: string[] = [];
  const cfg = getConfig(env);
  if (!cfg.supabaseSecretKey) names.push('SUPABASE_SECRET_KEY');
  if (!cfg.settingsMasterKey) names.push('SETTINGS_MASTER_KEY');
  if (!cfg.githubDispatchToken) names.push('GITHUB_DISPATCH_TOKEN');
  if (!cfg.igAppId) names.push('IG_APP_ID');
  if (!cfg.igAppSecret) names.push('IG_APP_SECRET');
  if (!cfg.googleClientId) names.push('GOOGLE_CLIENT_ID');
  if (!cfg.googleClientSecret) names.push('GOOGLE_CLIENT_SECRET');
  if (cfg.adminUserIds.length === 0) names.push('ADMIN_USER_IDS');
  return names;
}

export function getSiteOrigin(req: Request, env: NodeJS.ProcessEnv = process.env): string {
  const cfg = getConfig(env);
  if (cfg.publicSiteUrl) return cfg.publicSiteUrl;
  const u = new URL(req.url);
  return `${u.protocol}//${u.host}`;
}

