-- ---------------------------------------------------------------------------
-- 7. llm_usage (token/cost tracking, service_role writes, owner reads)
-- ---------------------------------------------------------------------------

create table if not exists public.llm_usage (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users (id) on delete cascade,
  run_id uuid references public.runs (id) on delete set null,
  agent text not null default '',
  provider text not null default '',
  model text not null default '',
  tokens_in int not null default 0,
  tokens_out int not null default 0,
  cost_usd numeric(12, 6),
  latency_ms int not null default 0,
  success boolean not null default true,
  backup_used boolean not null default false,
  error text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists idx_llm_usage_user_created
  on public.llm_usage (user_id, created_at desc);

alter table public.llm_usage enable row level security;

revoke all on table public.llm_usage from anon, authenticated;
grant select on table public.llm_usage to authenticated;
grant all on table public.llm_usage to service_role;

drop policy if exists "llm_usage_select_own" on public.llm_usage;
create policy "llm_usage_select_own"
  on public.llm_usage
  for select
  to authenticated
  using (auth.uid() = user_id);

