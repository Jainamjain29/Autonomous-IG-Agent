// @vitest-environment node
import { readFileSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';
import { PGlite } from '@electric-sql/pglite';
import { pgcrypto } from '@electric-sql/pglite/contrib/pgcrypto';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';

const USER_A = '11111111-1111-4111-8111-111111111111';
const USER_B = '22222222-2222-4222-8222-222222222222';

const MIGRATION_0001_PATH = resolve(
  __dirname,
  '../../../supabase/migrations/0001_init.sql',
);
const MIGRATION_0002_PATH = resolve(
  __dirname,
  '../../../supabase/migrations/0002_engine.sql',
);
const PASTE_DIR = resolve(__dirname, '../../../supabase/paste');

const BOOTSTRAP_SQL = `
  do $$
  begin
    if not exists (select 1 from pg_roles where rolname = 'anon') then
      create role anon nologin;
    end if;
    if not exists (select 1 from pg_roles where rolname = 'authenticated') then
      create role authenticated nologin;
    end if;
    if not exists (select 1 from pg_roles where rolname = 'service_role') then
      create role service_role nologin bypassrls;
    end if;
  end $$;

  create schema if not exists auth;
  create schema if not exists storage;

  create table if not exists auth.users (
    id uuid primary key,
    email text,
    raw_user_meta_data jsonb not null default '{}'::jsonb
  );

  create or replace function auth.jwt()
  returns jsonb
  language sql
  stable
  as $$
    select coalesce(
      nullif(current_setting('request.jwt.claims', true), '')::jsonb,
      '{}'::jsonb
    );
  $$;

  create or replace function auth.uid()
  returns uuid
  language sql
  stable
  as $$
    select nullif(auth.jwt() ->> 'sub', '')::uuid;
  $$;

  create table if not exists storage.buckets (
    id text primary key,
    name text not null,
    public boolean not null default false,
    file_size_limit bigint,
    allowed_mime_types text[]
  );

  create table if not exists storage.objects (
    id uuid primary key default gen_random_uuid(),
    bucket_id text not null references storage.buckets (id) on delete cascade,
    name text not null,
    owner uuid
  );

  alter table storage.objects enable row level security;

  create or replace function storage.foldername(name text)
  returns text[]
  language sql
  immutable
  as $$
    select case
      when position('/' in trim(leading '/' from name)) = 0 then array[]::text[]
      else (string_to_array(trim(leading '/' from name), '/'))[
        1:array_length(string_to_array(trim(leading '/' from name), '/'), 1) - 1
      ]
    end;
  $$;

  grant usage on schema public, auth, storage
    to anon, authenticated, service_role;
  grant execute on function auth.jwt(), auth.uid(), storage.foldername(text)
    to anon, authenticated, service_role;
  grant select, insert, update, delete on table storage.objects
    to anon, authenticated, service_role;
  grant select, insert, update, delete on table storage.buckets
    to service_role;
`;

type QueryResult<T = Record<string, unknown>> = {
  rows: T[];
  affectedRows?: number;
};

type Tx = {
  query: <T = Record<string, unknown>>(
    sql: string,
    params?: unknown[],
  ) => Promise<QueryResult<T>>;
};

async function runAs<T>(
  db: PGlite,
  role: 'anon' | 'authenticated' | 'service_role',
  userId: string | null,
  sql: string,
  params: unknown[] = [],
): Promise<QueryResult<T>> {
  const claims =
    role === 'anon'
      ? JSON.stringify({ role: 'anon' })
      : role === 'service_role'
        ? JSON.stringify({ role: 'service_role' })
        : JSON.stringify({ role: 'authenticated', sub: userId });

  return db.transaction(async (tx: Tx) => {
    await tx.query(`set local role ${role}`);
    await tx.query(`select set_config('request.jwt.claims', $1, true)`, [
      claims,
    ]);
    return tx.query<T>(sql, params);
  });
}

const asUserA = <T = Record<string, unknown>>(
  db: PGlite,
  sql: string,
  params: unknown[] = [],
) => runAs<T>(db, 'authenticated', USER_A, sql, params);

const asUserB = <T = Record<string, unknown>>(
  db: PGlite,
  sql: string,
  params: unknown[] = [],
) => runAs<T>(db, 'authenticated', USER_B, sql, params);

const asAnon = <T = Record<string, unknown>>(
  db: PGlite,
  sql: string,
  params: unknown[] = [],
) => runAs<T>(db, 'anon', null, sql, params);

const asService = <T = Record<string, unknown>>(
  db: PGlite,
  sql: string,
  params: unknown[] = [],
) => runAs<T>(db, 'service_role', null, sql, params);

describe('0002_engine.sql migration & RLS policies', () => {
  let db: PGlite;
  const sql0001 = readFileSync(MIGRATION_0001_PATH, 'utf8');
  const sql0002 = readFileSync(MIGRATION_0002_PATH, 'utf8');

  beforeAll(async () => {
    db = new PGlite({ extensions: { pgcrypto } });
    await db.exec(BOOTSTRAP_SQL);
    await db.exec(sql0001);
    // Run 0002_engine.sql twice to prove full idempotency.
    await db.exec(sql0002);
    await db.exec(sql0002);

    await db.query(
      `insert into auth.users (id, email, raw_user_meta_data)
       values ($1, 'a@example.com', '{"display_name":"Alice"}'::jsonb),
              ($2, 'b@example.com', '{"display_name":"Bob"}'::jsonb)`,
      [USER_A, USER_B],
    );
  });

  afterAll(async () => {
    await db.close();
  });

  it('keeps every line of 0002_engine.sql strictly under 90 chars', () => {
    const lines = sql0002.split(/\r?\n/);
    const violations = lines
      .map((line, idx) => ({ line: idx + 1, length: line.length, text: line }))
      .filter((entry) => entry.length >= 90);
    expect(violations).toEqual([]);
  });

  it('enforces RLS on profiles', async () => {
    const aRows = await asUserA<{ id: string; display_name: string }>(
      db,
      'select id, display_name from public.profiles order by id',
    );
    expect(aRows.rows).toEqual([{ id: USER_A, display_name: 'Alice' }]);

    await asUserA(
      db,
      `update public.profiles set display_name = 'Alice 2' where id = $1`,
      [USER_A],
    );
    const updated = await asUserA<{ display_name: string }>(
      db,
      'select display_name from public.profiles where id = $1',
      [USER_A],
    );
    expect(updated.rows[0]?.display_name).toBe('Alice 2');

    const crossUpdate = await asUserA(
      db,
      `update public.profiles set display_name = 'Hacked' where id = $1`,
      [USER_B],
    );
    expect(crossUpdate.affectedRows).toBe(0);

    const bCheck = await asUserB<{ display_name: string }>(
      db,
      'select display_name from public.profiles where id = $1',
      [USER_B],
    );
    expect(bCheck.rows[0]?.display_name).toBe('Bob');

    await expect(
      asAnon(db, 'select * from public.profiles'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('enforces RLS on agent_settings including base_url', async () => {
    await asUserA(
      db,
      `insert into public.agent_settings
         (user_id, agent, provider, model, base_url)
       values ($1, 'content', 'custom', 'my-model', 'https://llm.example/v1')`,
      [USER_A],
    );

    const aSelect = await asUserA<{ base_url: string; model: string }>(
      db,
      'select model, base_url from public.agent_settings',
    );
    expect(aSelect.rows).toEqual([
      { model: 'my-model', base_url: 'https://llm.example/v1' },
    ]);

    await asUserA(
      db,
      `update public.agent_settings
       set base_url = 'https://llm2.example/v1'
       where user_id = $1 and agent = 'content'`,
      [USER_A],
    );

    const bSelect = await asUserB(db, 'select * from public.agent_settings');
    expect(bSelect.rows).toEqual([]);

    await expect(
      asUserB(
        db,
        `insert into public.agent_settings (user_id, agent, provider)
         values ($1, 'qc', 'gemini')`,
        [USER_A],
      ),
    ).rejects.toThrow(/row-level security/i);

    const bUpdate = await asUserB(
      db,
      `update public.agent_settings set model = 'evil' where user_id = $1`,
      [USER_A],
    );
    expect(bUpdate.affectedRows).toBe(0);

    const bDelete = await asUserB(
      db,
      'delete from public.agent_settings where user_id = $1',
      [USER_A],
    );
    expect(bDelete.affectedRows).toBe(0);

    await asUserA(
      db,
      `delete from public.agent_settings where user_id = $1 and agent = 'content'`,
      [USER_A],
    );

    await expect(
      asAnon(db, 'select * from public.agent_settings'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('enforces runs rules for users and allows service_role transitions', async () => {
    const inserted = await asUserA<{ id: string; mode: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'video', 'Demo reel')
       returning id, mode`,
      [USER_A],
    );
    const runId = inserted.rows[0].id;
    expect(inserted.rows[0].mode).toBe('video');

    // User A can edit DRAFT content fields.
    await asUserA(
      db,
      `update public.runs set topic = 'Updated topic' where id = $1`,
      [runId],
    );

    // User A cannot insert non-DRAFT.
    await expect(
      asUserA(
        db,
        `insert into public.runs (user_id, mode, status)
         values ($1, 'topic', 'RUNNING')`,
        [USER_A],
      ),
    ).rejects.toThrow(/new runs must start as DRAFT|row-level security/i);

    // User A cannot change status.
    await expect(
      asUserA(
        db,
        `update public.runs set status = 'APPROVED' where id = $1`,
        [runId],
      ),
    ).rejects.toThrow(/status cannot be changed|row-level security/i);

    // User A cannot change user_id.
    await expect(
      asUserA(
        db,
        `update public.runs set user_id = $2 where id = $1`,
        [runId, USER_B],
      ),
    ).rejects.toThrow(/user_id cannot be changed|row-level security/i);

    // User A cannot edit server-managed columns even on DRAFT.
    for (const [col, expr] of [
      ['approval_hash', `'abc'`],
      ['qc_report', `'{"ok":true}'::jsonb`],
      ['video_path', `'reels/a.mp4'`],
      ['stages', `'{"s1":"done"}'::jsonb`],
      ['thumbnail_path', `'reels/a.jpg'`],
      ['work_path', `'work/a'`],
      ['error_message', `'boom'`],
      ['rejected_reason', `'nope'`],
      ['approved_at', 'now()'],
      ['finished_at', 'now()'],
      ['quota_reset_at', 'now()'],
      ['work_expires_at', 'now()'],
      ['video_expires_at', 'now()'],
      ['character_snapshot', `'[{"name":"x"}]'::jsonb`],
      ['run_folder_id', `'folder-a'`],
    ]) {
      await expect(
        asUserA(
          db,
          `update public.runs set ${col} = ${expr} where id = $1`,
          [runId],
        ),
      ).rejects.toThrow(/server-managed run fields/i);
    }

    // User B cannot read or edit User A's run.
    const bRead = await asUserB(
      db,
      'select id from public.runs where id = $1',
      [runId],
    );
    expect(bRead.rows).toEqual([]);
    const bEdit = await asUserB(
      db,
      `update public.runs set topic = 'hijack' where id = $1`,
      [runId],
    );
    expect(bEdit.affectedRows).toBe(0);

    // service_role CAN transition status and update non-DRAFT runs.
    for (const status of ['RUNNING', 'PENDING_APPROVAL', 'APPROVED']) {
      await asService(
        db,
        `update public.runs
         set status = $2, approval_hash = 'hash-' || $2
         where id = $1`,
        [runId, status],
      );
      const check = await asService<{ status: string; approval_hash: string }>(
        db,
        'select status, approval_hash from public.runs where id = $1',
        [runId],
      );
      expect(check.rows[0]).toEqual({
        status,
        approval_hash: `hash-${status}`,
      });
    }

    // User A cannot edit non-DRAFT run.
    const editApproved = await asUserA(
      db,
      `update public.runs set topic = 'late edit' where id = $1`,
      [runId],
    );
    expect(editApproved.affectedRows).toBe(0);

    // User A can insert and delete their own DRAFT run.
    const draft = await asUserA<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'topic', 'Throwaway') returning id`,
      [USER_A],
    );
    const deleted = await asUserA(
      db,
      'delete from public.runs where id = $1',
      [draft.rows[0].id],
    );
    expect(deleted.affectedRows).toBe(1);

    await expect(
      asAnon(db, 'select * from public.runs'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('protects api_keys ciphertext and enforces column-level RLS', async () => {
    await asService(
      db,
      `insert into public.api_keys
         (user_id, provider, agent, ciphertext, last4, base_url)
       values
         ($1, 'gemini', null, 'enc-a-default', '1234', ''),
         ($1, 'gemini', 'content', 'enc-a-content', '5678', ''),
         ($2, 'openai', null, 'enc-b-default', '9999', 'https://api.b')`,
      [USER_A, USER_B],
    );

    // Unique partial indexes enforce uniqueness for null and non-null agent.
    await expect(
      asService(
        db,
        `insert into public.api_keys
           (user_id, provider, agent, ciphertext, last4)
         values ($1, 'gemini', null, 'dup', '0000')`,
        [USER_A],
      ),
    ).rejects.toThrow(/unique|duplicate/i);

    await expect(
      asService(
        db,
        `insert into public.api_keys
           (user_id, provider, agent, ciphertext, last4)
         values ($1, 'gemini', 'content', 'dup', '0000')`,
        [USER_A],
      ),
    ).rejects.toThrow(/unique|duplicate/i);

    // User A can select allowed metadata columns for own keys only.
    const meta = await asUserA<{
      provider: string;
      agent: string | null;
      last4: string;
    }>(
      db,
      `select id, user_id, provider, agent, last4, base_url,
              created_at, updated_at
       from public.api_keys
       order by agent nulls first`,
    );
    expect(meta.rows).toHaveLength(2);
    expect(meta.rows.map((r) => r.last4)).toEqual(['1234', '5678']);

    // User A CANNOT read ciphertext or SELECT *.
    await expect(
      asUserA(db, 'select ciphertext from public.api_keys'),
    ).rejects.toThrow(/permission denied/i);

    await expect(
      asUserA(db, 'select * from public.api_keys'),
    ).rejects.toThrow(/permission denied/i);

    // User A cannot see User B's keys.
    const bKey = await asUserA(
      db,
      `select id, provider, last4 from public.api_keys where user_id = $1`,
      [USER_B],
    );
    expect(bKey.rows).toEqual([]);

    // User A cannot write directly to api_keys.
    await expect(
      asUserA(
        db,
        `insert into public.api_keys
           (user_id, provider, ciphertext, last4)
         values ($1, 'groq', 'x', '1111')`,
        [USER_A],
      ),
    ).rejects.toThrow(/permission denied/i);
    await expect(
      asUserA(db, `update public.api_keys set last4 = '0000'`),
    ).rejects.toThrow(/permission denied/i);
    await expect(
      asUserA(db, 'delete from public.api_keys'),
    ).rejects.toThrow(/permission denied/i);

    await expect(
      asAnon(db, 'select id from public.api_keys'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('enforces jobs uniqueness, atomic claim_job, and mark_stale_jobs', async () => {
    const r1 = await asService<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'topic', 'Job Run 1') returning id`,
      [USER_A],
    );
    const r2 = await asService<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'topic', 'Job Run 2') returning id`,
      [USER_A],
    );
    const rB = await asService<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'topic', 'Job Run B') returning id`,
      [USER_B],
    );

    const jobA = await asService<{ id: string }>(
      db,
      `insert into public.jobs (user_id, run_id, type)
       values ($1, $2, 'make_reel') returning id`,
      [USER_A, r1.rows[0].id],
    );
    const jobAId = jobA.rows[0].id;

    // Duplicate active job for same run is blocked.
    await expect(
      asService(
        db,
        `insert into public.jobs (user_id, run_id, type)
         values ($1, $2, 'make_reel')`,
        [USER_A, r1.rows[0].id],
      ),
    ).rejects.toThrow(/unique|duplicate/i);

    // Second active job for same user (different run) is blocked.
    await expect(
      asService(
        db,
        `insert into public.jobs (user_id, run_id, type)
         values ($1, $2, 'make_reel')`,
        [USER_A, r2.rows[0].id],
      ),
    ).rejects.toThrow(/unique|duplicate/i);

    // Different user can queue a job concurrently.
    const jobB = await asService<{ id: string }>(
      db,
      `insert into public.jobs (user_id, run_id, type)
       values ($1, $2, 'make_reel') returning id`,
      [USER_B, rB.rows[0].id],
    );

    // User A sees only own jobs and cannot execute claim_job/mark_stale_jobs.
    const aJobs = await asUserA<{ id: string }>(
      db,
      'select id from public.jobs',
    );
    expect(aJobs.rows).toEqual([{ id: jobAId }]);

    await expect(
      asUserA(db, 'select * from public.claim_job($1)', [jobAId]),
    ).rejects.toThrow(/permission denied/i);

    await expect(
      asUserA(db, 'select public.mark_stale_jobs(10)'),
    ).rejects.toThrow(/permission denied/i);

    await expect(
      asAnon(db, 'select id from public.jobs'),
    ).rejects.toThrow(/permission denied/i);

    // Atomic claim_job claims once, increments attempts, second call is empty.
    const claim1 = await asService<{
      id: string;
      status: string;
      attempts: number;
      heartbeat_at: string | null;
      started_at: string | null;
    }>(db, 'select * from public.claim_job($1)', [jobAId]);
    expect(claim1.rows).toHaveLength(1);
    expect(claim1.rows[0].id).toBe(jobAId);
    expect(claim1.rows[0].status).toBe('running');
    expect(claim1.rows[0].attempts).toBe(1);
    expect(claim1.rows[0].heartbeat_at).toBeTruthy();
    expect(claim1.rows[0].started_at).toBeTruthy();

    const claim2 = await asService(
      db,
      'select * from public.claim_job($1)',
      [jobAId],
    );
    expect(claim2.rows).toEqual([]);

    // Claim jobB so we can verify stale vs fresh heartbeat.
    await asService(db, 'select * from public.claim_job($1)', [
      jobB.rows[0].id,
    ]);

    // Backdate jobA heartbeat past 10 minutes.
    await asService(
      db,
      `update public.jobs
       set heartbeat_at = now() - interval '15 minutes'
       where id = $1`,
      [jobAId],
    );

    const marked = await asService<{ mark_stale_jobs: number }>(
      db,
      'select public.mark_stale_jobs(10)',
    );
    expect(marked.rows[0].mark_stale_jobs).toBe(1);

    const jobACheck = await asService<{ status: string }>(
      db,
      'select status from public.jobs where id = $1',
      [jobAId],
    );
    expect(jobACheck.rows[0].status).toBe('interrupted');

    const runACheck = await asService<{
      status: string;
      error_message: string;
    }>(
      db,
      'select status, error_message from public.runs where id = $1',
      [r1.rows[0].id],
    );
    expect(runACheck.rows[0].status).toBe('INTERRUPTED');
    expect(runACheck.rows[0].error_message.length).toBeGreaterThan(0);

    // Fresh jobB stays running.
    const jobBCheck = await asService<{ status: string }>(
      db,
      'select status from public.jobs where id = $1',
      [jobB.rows[0].id],
    );
    expect(jobBCheck.rows[0].status).toBe('running');
  });

  it('enforces RLS on llm_usage', async () => {
    await asService(
      db,
      `insert into public.llm_usage
         (user_id, agent, provider, model, tokens_in, tokens_out, cost_usd)
       values
         ($1, 'content', 'gemini', 'gemini-2.5-flash', 100, 200, 0.001234),
         ($2, 'qc', 'openai', 'gpt-4o-mini', 50, 50, 0.000500)`,
      [USER_A, USER_B],
    );

    const aRows = await asUserA<{ user_id: string; provider: string }>(
      db,
      'select user_id, provider from public.llm_usage',
    );
    expect(aRows.rows).toEqual([{ user_id: USER_A, provider: 'gemini' }]);

    const bRows = await asUserB<{ user_id: string }>(
      db,
      'select user_id from public.llm_usage',
    );
    expect(bRows.rows).toEqual([{ user_id: USER_B }]);

    await expect(
      asUserA(
        db,
        `insert into public.llm_usage (user_id, agent)
         values ($1, 'content')`,
        [USER_A],
      ),
    ).rejects.toThrow(/permission denied/i);

    await expect(
      asAnon(db, 'select * from public.llm_usage'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('enforces multi-character library RLS and trigger limits', async () => {
    // Create 4 characters for User A and 1 for User B.
    const charIds: string[] = [];
    for (let i = 1; i <= 4; i++) {
      const res = await asUserA<{ id: string }>(
        db,
        `insert into public.characters
           (user_id, name, description, consent_confirmed)
         values ($1, $2, 'Host', true) returning id`,
        [USER_A, `Hero ${i}`],
      );
      charIds.push(res.rows[0].id);
    }

    const charB = await asUserB<{ id: string }>(
      db,
      `insert into public.characters (user_id, name)
       values ($1, 'Bob Hero') returning id`,
      [USER_B],
    );

    // Cross-user isolation and anon denial.
    const bChars = await asUserB<{ id: string }>(
      db,
      'select id from public.characters',
    );
    expect(bChars.rows).toEqual([{ id: charB.rows[0].id }]);

    await expect(
      asAnon(db, 'select * from public.characters'),
    ).rejects.toThrow(/permission denied/i);

    // Insert 6 images on Hero 1 (allowed).
    for (let i = 1; i <= 6; i++) {
      await asUserA(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, $4, 'image/png', 1024)`,
        [charIds[0], USER_A, `${USER_A}/c1/${i}.png`, `Angle ${i}`],
      );
    }

    // 7th image is rejected by trigger.
    await expect(
      asUserA(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, 'Extra', 'image/png', 1024)`,
        [charIds[0], USER_A, `${USER_A}/c1/7.png`],
      ),
    ).rejects.toThrow(/maximum 6 images/i);

    // SVG mime type rejected.
    await expect(
      asUserA(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, 'Svg', 'image/svg+xml', 1024)`,
        [charIds[1], USER_A, `${USER_A}/c2/bad.svg`],
      ),
    ).rejects.toThrow(/check constraint/i);

    // > 5MB rejected.
    await expect(
      asUserA(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, 'Big', 'image/jpeg', 5242881)`,
        [charIds[1], USER_A, `${USER_A}/c2/big.jpg`],
      ),
    ).rejects.toThrow(/check constraint/i);

    // Cross-user character image rejected.
    await expect(
      asUserA(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, 'Steal', 'image/webp', 1024)`,
        [charB.rows[0].id, USER_A, `${USER_A}/steal.webp`],
      ),
    ).rejects.toThrow(/character belongs to another user/i);

    const bImgs = await asUserB(db, 'select * from public.character_images');
    expect(bImgs.rows).toEqual([]);
    await expect(
      asAnon(db, 'select * from public.character_images'),
    ).rejects.toThrow(/permission denied/i);

    // Create DRAFT run and attach 3 characters (allowed).
    const run = await asUserA<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, topic)
       values ($1, 'character', 'Cast test') returning id`,
      [USER_A],
    );
    const runId = run.rows[0].id;

    for (let i = 0; i < 3; i++) {
      await asUserA(
        db,
        `insert into public.run_characters
           (run_id, character_id, user_id, sort_order)
         values ($1, $2, $3, $4)`,
        [runId, charIds[i], USER_A, i],
      );
    }

    // 4th character rejected by trigger.
    await expect(
      asUserA(
        db,
        `insert into public.run_characters
           (run_id, character_id, user_id, sort_order)
         values ($1, $2, $3, 3)`,
        [runId, charIds[3], USER_A],
      ),
    ).rejects.toThrow(/maximum 3 characters/i);

    // User B's character rejected on User A's run.
    await asUserA(
      db,
      'delete from public.run_characters where run_id = $1 and character_id = $2',
      [runId, charIds[2]],
    );
    await expect(
      asUserA(
        db,
        `insert into public.run_characters (run_id, character_id, user_id)
         values ($1, $2, $3)`,
        [runId, charB.rows[0].id, USER_A],
      ),
    ).rejects.toThrow(/character belongs to another user/i);

    // Re-add char 3, then move run to RUNNING.
    await asUserA(
      db,
      `insert into public.run_characters
         (run_id, character_id, user_id, sort_order)
       values ($1, $2, $3, 2)`,
      [runId, charIds[2], USER_A],
    );
    await asService(
      db,
      `update public.runs set status = 'RUNNING' where id = $1`,
      [runId],
    );

    // User A can still READ run_characters on non-DRAFT run.
    const rcRead = await asUserA(
      db,
      'select character_id from public.run_characters where run_id = $1',
      [runId],
    );
    expect(rcRead.rows).toHaveLength(3);

    // User A CANNOT insert, update, or delete run_characters on non-DRAFT run.
    await expect(
      asUserA(
        db,
        `insert into public.run_characters (run_id, character_id, user_id)
         values ($1, $2, $3)`,
        [runId, charIds[3], USER_A],
      ),
    ).rejects.toThrow(/row-level security|DRAFT runs/i);

    const rcUpdate = await asUserA(
      db,
      `update public.run_characters set sort_order = 9 where run_id = $1`,
      [runId],
    );
    expect(rcUpdate.affectedRows).toBe(0);

    const rcDelete = await asUserA(
      db,
      'delete from public.run_characters where run_id = $1',
      [runId],
    );
    expect(rcDelete.affectedRows).toBe(0);

    await expect(
      asAnon(db, 'select * from public.run_characters'),
    ).rejects.toThrow(/permission denied/i);
  });

  it('enforces private storage bucket policies', async () => {
    // Seed objects as service_role across all three buckets.
    await asService(
      db,
      `insert into storage.objects (bucket_id, name, owner)
       values
         ('reels', $1, $3),
         ('reels', $2, $4),
         ('uploads', $5, $3),
         ('uploads', $6, $4),
         ('work', $7, $3)`,
      [
        `${USER_A}/final.mp4`,
        `${USER_B}/final.mp4`,
        USER_A,
        USER_B,
        `${USER_A}/input.mp4`,
        `${USER_B}/input.mp4`,
        `${USER_A}/tmp.wav`,
      ],
    );

    // User A can read own reels & uploads, NOT User B, NOT work.
    const aRead = await asUserA<{ bucket_id: string; name: string }>(
      db,
      'select bucket_id, name from storage.objects order by bucket_id, name',
    );
    expect(aRead.rows).toEqual([
      { bucket_id: 'reels', name: `${USER_A}/final.mp4` },
      { bucket_id: 'uploads', name: `${USER_A}/input.mp4` },
    ]);

    // User A can insert/update/delete own folder in uploads.
    await asUserA(
      db,
      `insert into storage.objects (bucket_id, name, owner)
       values ('uploads', $1, $2)`,
      [`${USER_A}/ref.png`, USER_A],
    );
    await asUserA(
      db,
      `update storage.objects set name = $1 where bucket_id = 'uploads' and name = $2`,
      [`${USER_A}/ref2.png`, `${USER_A}/ref.png`],
    );
    const delOwn = await asUserA(
      db,
      `delete from storage.objects where bucket_id = 'uploads' and name = $1`,
      [`${USER_A}/ref2.png`],
    );
    expect(delOwn.affectedRows).toBe(1);

    // User A cannot write to User B's folder, reels, or work.
    await expect(
      asUserA(
        db,
        `insert into storage.objects (bucket_id, name, owner)
         values ('uploads', $1, $2)`,
        [`${USER_B}/evil.png`, USER_A],
      ),
    ).rejects.toThrow(/row-level security/i);

    await expect(
      asUserA(
        db,
        `insert into storage.objects (bucket_id, name, owner)
         values ('reels', $1, $2)`,
        [`${USER_A}/fake.mp4`, USER_A],
      ),
    ).rejects.toThrow(/row-level security/i);

    await expect(
      asUserA(
        db,
        `insert into storage.objects (bucket_id, name, owner)
         values ('work', $1, $2)`,
        [`${USER_A}/scratch.bin`, USER_A],
      ),
    ).rejects.toThrow(/row-level security/i);

    // Anon cannot see or insert any storage objects.
    const anonRead = await asAnon(db, 'select * from storage.objects');
    expect(anonRead.rows).toEqual([]);
    await expect(
      asAnon(
        db,
        `insert into storage.objects (bucket_id, name)
         values ('uploads', 'anon/x.png')`,
      ),
    ).rejects.toThrow(/row-level security/i);

    // Verify all buckets are private with 50MB limit.
    const buckets = await asService<{
      id: string;
      public: boolean;
      file_size_limit: number;
    }>(
      db,
      'select id, public, file_size_limit from storage.buckets order by id',
    );
    expect(buckets.rows).toEqual([
      { id: 'reels', public: false, file_size_limit: 52428800 },
      { id: 'uploads', public: false, file_size_limit: 52428800 },
      { id: 'work', public: false, file_size_limit: 52428800 },
    ]);
  });

  it('rejects server-managed fields and unsafe paths on run insert/update', async () => {
    // Verify is_safe_user_path edge cases directly.
    for (const bad of [
      null,
      '',
      ` ${USER_B}/a.mp4`,
      `${USER_B}/a.mp4 `,
      `/${USER_B}/a.mp4`,
      `${USER_B}/../${USER_A}/a.mp4`,
      `${USER_B}//a.mp4`,
      `${USER_B}\\a.mp4`,
      `${USER_B}/`,
      `${USER_A}/a.mp4`,
    ]) {
      const check = await asUserB<{ ok: boolean }>(
        db,
        'select public.is_safe_user_path($1, $2::uuid) as ok',
        [bad, USER_B],
      );
      expect(check.rows[0].ok).toBe(false);
    }
    const nullUserCheck = await asUserB<{ ok: boolean }>(
      db,
      'select public.is_safe_user_path($1, null::uuid) as ok',
      [`${USER_B}/a.mp4`],
    );
    expect(nullUserCheck.rows[0].ok).toBe(false);

    // User B cannot insert a run with any non-default server-managed field.
    for (const [col, expr] of [
      ['work_path', `'${USER_A}/work'`],
      ['video_path', `'${USER_A}/video.mp4'`],
      ['thumbnail_path', `'${USER_A}/thumb.jpg'`],
      ['video_expires_at', 'now()'],
      ['work_expires_at', 'now()'],
      ['character_snapshot', `'[{"id":"x"}]'::jsonb`],
      ['run_folder_id', `'folder-123'`],
      ['title', `'Forged title'`],
      ['caption', `'Forged caption'`],
      ['hashtags', `array['forged']::text[]`],
      ['script_result', `'Forged script'`],
      ['approval_hash', `'forged'`],
      ['approved_at', 'now()'],
      ['qc_report', `'{"ok":true}'::jsonb`],
      ['stages', `'{"done":true}'::jsonb`],
      ['quota_reset_at', 'now()'],
      ['error_message', `'forged'`],
      ['finished_at', 'now()'],
      ['rejected_reason', `'forged'`],
    ]) {
      await expect(
        asUserB(
          db,
          `insert into public.runs (user_id, mode, ${col})
           values ($1, 'topic', ${expr})`,
          [USER_B],
        ),
      ).rejects.toThrow(/server-managed run fields must be default/i);
    }

    // User B cannot insert a run with User A's or unsafe input_video_path.
    for (const badPath of [
      `${USER_A}/input.mp4`,
      `${USER_B}/../${USER_A}/input.mp4`,
      `${USER_B}//input.mp4`,
      `${USER_B}\\input.mp4`,
      `/${USER_B}/input.mp4`,
      `${USER_B}/`,
    ]) {
      await expect(
        asUserB(
          db,
          `insert into public.runs (user_id, mode, input_video_path)
           values ($1, 'video', $2)`,
          [USER_B, badPath],
        ),
      ).rejects.toThrow(/invalid input_video_path/i);
    }

    // Valid input_video_path for User B succeeds on INSERT and UPDATE.
    const created = await asUserB<{ id: string }>(
      db,
      `insert into public.runs (user_id, mode, input_video_path)
       values ($1, 'video', $2) returning id`,
      [USER_B, `${USER_B}/inputs/clip.mp4`],
    );
    const runBId = created.rows[0].id;

    await asUserB(
      db,
      `update public.runs set input_video_path = $2 where id = $1`,
      [runBId, `${USER_B}/inputs/clip2.mp4`],
    );
    await asUserB(
      db,
      `update public.runs set input_video_path = '' where id = $1`,
      [runBId],
    );

    // User B cannot update input_video_path to User A's path or unsafe paths.
    for (const badPath of [
      `${USER_A}/input.mp4`,
      `${USER_B}/../${USER_A}/input.mp4`,
      `${USER_B}//input.mp4`,
      `${USER_B}\\input.mp4`,
      `/${USER_B}/input.mp4`,
    ]) {
      await expect(
        asUserB(
          db,
          `update public.runs set input_video_path = $2 where id = $1`,
          [runBId, badPath],
        ),
      ).rejects.toThrow(/invalid input_video_path/i);
    }

    // User B cannot update run_folder_id.
    await expect(
      asUserB(
        db,
        `update public.runs set run_folder_id = 'stolen' where id = $1`,
        [runBId],
      ),
    ).rejects.toThrow(/server-managed run fields/i);
  });

  it('rejects cross-user and traversal character_images.storage_path', async () => {
    const charB = await asUserB<{ id: string }>(
      db,
      `insert into public.characters (user_id, name)
       values ($1, 'Path Test Char') returning id`,
      [USER_B],
    );
    const charBId = charB.rows[0].id;

    const badPaths = [
      `${USER_A}/char/1.png`,
      `${USER_B}/../${USER_A}/char/1.png`,
      `${USER_B}//char/1.png`,
      `${USER_B}\\char\\1.png`,
      `/${USER_B}/char/1.png`,
      `${USER_B}/`,
      '',
    ];

    for (const badPath of badPaths) {
      await expect(
        asUserB(
          db,
          `insert into public.character_images
             (character_id, user_id, storage_path, label, mime_type, size_bytes)
           values ($1, $2, $3, 'Bad', 'image/png', 1024)`,
          [charBId, USER_B, badPath],
        ),
      ).rejects.toThrow(/invalid storage_path/i);
    }

    // service_role is also guarded against unsafe storage_path.
    await expect(
      asService(
        db,
        `insert into public.character_images
           (character_id, user_id, storage_path, label, mime_type, size_bytes)
         values ($1, $2, $3, 'BadSvc', 'image/png', 1024)`,
        [charBId, USER_B, `${USER_A}/char/bad.png`],
      ),
    ).rejects.toThrow(/invalid storage_path/i);

    // Valid insert succeeds; updating storage_path to unsafe value fails.
    const img = await asUserB<{ id: string }>(
      db,
      `insert into public.character_images
         (character_id, user_id, storage_path, label, mime_type, size_bytes)
       values ($1, $2, $3, 'Good', 'image/png', 1024) returning id`,
      [charBId, USER_B, `${USER_B}/char/good.png`],
    );

    for (const badPath of badPaths) {
      await expect(
        asUserB(
          db,
          `update public.character_images set storage_path = $2 where id = $1`,
          [img.rows[0].id, badPath],
        ),
      ).rejects.toThrow(/invalid storage_path/i);
    }
  });

  it('rejects claiming stale queued jobs and protects terminal runs', async () => {
    const users = [
      '33333333-3333-4333-8333-333333333333',
      '44444444-4444-4444-8444-444444444444',
      '55555555-5555-4555-8555-555555555555',
      '66666666-6666-4666-8666-666666666666',
    ];
    for (const [idx, uid] of users.entries()) {
      await db.query(
        `insert into auth.users (id, email) values ($1, $2)`,
        [uid, `u${idx + 3}@example.com`],
      );
    }

    const createRunAndStaleQueuedJob = async (
      uid: string,
      runStatus: string,
    ) => {
      const r = await asService<{ id: string }>(
        db,
        `insert into public.runs (user_id, mode, topic, status)
         values ($1, 'topic', $2, $3) returning id`,
        [uid, `Stale ${runStatus}`, runStatus],
      );
      const j = await asService<{ id: string }>(
        db,
        `insert into public.jobs (user_id, run_id, type, status, created_at)
         values ($1, $2, 'make_reel', 'queued', now() - interval '16 minutes')
         returning id`,
        [uid, r.rows[0].id],
      );
      return { runId: r.rows[0].id, jobId: j.rows[0].id };
    };

    const queuedCase = await createRunAndStaleQueuedJob(users[0], 'DRAFT');
    const cancelledCase = await createRunAndStaleQueuedJob(users[1], 'CANCELLED');
    const approvedCase = await createRunAndStaleQueuedJob(users[2], 'APPROVED');
    const pendingCase = await createRunAndStaleQueuedJob(
      users[3],
      'PENDING_APPROVAL',
    );

    // Late worker cannot claim a job queued for 16 minutes.
    const lateClaim = await asService(
      db,
      'select * from public.claim_job($1)',
      [queuedCase.jobId],
    );
    expect(lateClaim.rows).toEqual([]);

    // Non-service callers cannot execute mark_stale_jobs(int, int).
    await expect(
      asUserA(db, 'select public.mark_stale_jobs(10, 15)'),
    ).rejects.toThrow(/permission denied/i);

    // Old 1-arg signature must not exist (no overload ambiguity).
    const overloads = await asService<{ count: string }>(
      db,
      `select count(*)::text as count
       from pg_proc p
       join pg_namespace n on n.oid = p.pronamespace
       where n.nspname = 'public' and p.proname = 'mark_stale_jobs'`,
    );
    expect(Number(overloads.rows[0].count)).toBe(1);

    // mark_stale_jobs(10, 15) interrupts all 4 stale queued jobs.
    const marked = await asService<{ mark_stale_jobs: number }>(
      db,
      'select public.mark_stale_jobs(10, 15)',
    );
    expect(marked.rows[0].mark_stale_jobs).toBe(4);

    for (const c of [queuedCase, cancelledCase, approvedCase, pendingCase]) {
      const jc = await asService<{ status: string; error: string }>(
        db,
        'select status, error from public.jobs where id = $1',
        [c.jobId],
      );
      expect(jc.rows[0].status).toBe('interrupted');
      expect(jc.rows[0].error.length).toBeGreaterThan(0);
    }

    // Active DRAFT run becomes INTERRUPTED; protected statuses stay unchanged.
    const statusOf = async (id: string) =>
      (
        await asService<{ status: string }>(
          db,
          'select status from public.runs where id = $1',
          [id],
        )
      ).rows[0].status;

    expect(await statusOf(queuedCase.runId)).toBe('INTERRUPTED');
    expect(await statusOf(cancelledCase.runId)).toBe('CANCELLED');
    expect(await statusOf(approvedCase.runId)).toBe('APPROVED');
    expect(await statusOf(pendingCase.runId)).toBe('PENDING_APPROVAL');
  });

  it('splits 0002_engine.sql into idempotent <=200-line paste parts', async () => {
    const partNames = readdirSync(PASTE_DIR)
      .filter((name) => /^0002_part\d+\.sql$/.test(name))
      .sort((a, b) => {
        const na = Number(a.match(/\d+/g)?.[1] ?? 0);
        const nb = Number(b.match(/\d+/g)?.[1] ?? 0);
        return na - nb;
      });

    expect(partNames.length).toBeGreaterThan(1);

    const partContents = partNames.map((name) => {
      const buf = readFileSync(resolve(PASTE_DIR, name));
      const text = buf.toString('utf8');
      const lineCount = text.split(/\r?\n/).filter((_, i, arr) => {
        return !(i === arr.length - 1 && text.endsWith('\n'));
      }).length;
      expect(lineCount, `${name} line count`).toBeLessThanOrEqual(200);
      return { name, buf, text };
    });

    // Exact byte-for-byte concatenation must match 0002_engine.sql.
    const expectedBuf = readFileSync(MIGRATION_0002_PATH);
    const joinedBuf = Buffer.concat(partContents.map((p) => p.buf));
    expect(joinedBuf.equals(expectedBuf)).toBe(true);

    // Every part runs individually in order on a fresh DB, and twice cleanly.
    const freshDb = new PGlite({ extensions: { pgcrypto } });
    try {
      await freshDb.exec(BOOTSTRAP_SQL);
      await freshDb.exec(sql0001);
      for (const pass of [1, 2]) {
        for (const part of partContents) {
          await expect(
            freshDb.exec(part.text),
            `${part.name} pass ${pass}`,
          ).resolves.toBeDefined();
        }
      }
    } finally {
      await freshDb.close();
    }
  });
});
