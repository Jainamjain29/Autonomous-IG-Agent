export const APP_NAME = 'StreamOvate Studio';

// Public client configuration (safe to ship in browser bundles).
// Never put a database password or service_role/secret key in this repository.
export const SUPABASE_URL = 'https://mbfjfyesgcaobsupgecf.supabase.co';
export const SUPABASE_PUBLISHABLE_KEY =
  'sb_publishable_cpg3Ye4J3AaHmPU_r_dOjw_CLQWYkoK';

// Single switch to reveal "Continue with Google" on Log in and Sign up.
// Keep false until Google OAuth is configured in Supabase + Google Cloud.
export const GOOGLE_LOGIN_ENABLED = false;
export const AUTH_CALLBACK_PATH = '/auth/callback';

// Owner contact email shown on draft Privacy Policy, Terms, and Data Deletion pages.
export const CONTACT_EMAIL = 'support@example.com';
