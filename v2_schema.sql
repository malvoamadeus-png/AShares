create extension if not exists pgcrypto;

-- V1 下线：按确认直接移除旧复盘/智慧三表
drop table if exists public.jin10_news_brief cascade;
drop table if exists public.jin10_review cascade;
drop table if exists public.jin10_wisdom cascade;

create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create table if not exists public.raw_news (
  raw_news_id uuid primary key default gen_random_uuid(),
  source text not null,
  source_message_id text not null,
  source_type text not null check (
    source_type in (
      'flash_news',
      'company_filing',
      'policy_document',
      'industry_media',
      'commodity_data',
      'market_data',
      'social_signal'
    )
  ),
  published_at timestamptz not null,
  ingested_at timestamptz not null default now(),
  title text not null,
  content text,
  url text,
  language text not null default 'zh',
  region text not null default 'CN',
  importance_hint integer not null default 0,
  dedupe_hash text not null,
  entities_raw jsonb not null default '[]'::jsonb,
  raw_payload jsonb not null default '{}'::jsonb,
  unique (source, source_message_id)
);

create index if not exists idx_raw_news_published_at
  on public.raw_news (published_at desc);

create index if not exists idx_raw_news_source_published_at
  on public.raw_news (source, published_at desc);

create index if not exists idx_raw_news_dedupe_hash
  on public.raw_news (dedupe_hash);


create table if not exists public.theme_memory (
  theme_key text primary key,
  theme_name text not null,
  state text not null check (
    state in (
      'hot',
      'warm',
      'cooling',
      'cold'
    )
  ),
  score integer not null check (score >= 0 and score <= 10),
  last_event_at timestamptz not null,
  last_escalation_at timestamptz,
  cooling_streak integer not null default 0 check (cooling_streak >= 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create unique index if not exists idx_theme_memory_theme_key
  on public.theme_memory (theme_key);

create index if not exists idx_theme_memory_state_updated
  on public.theme_memory (state, updated_at desc);


create table if not exists public.event_cards (
  event_id uuid primary key default gen_random_uuid(),
  version integer not null default 1 check (version >= 1),
  is_latest boolean not null default true,
  superseded_by uuid references public.event_cards (event_id),
  event_title text not null,
  event_summary text not null,
  event_date date not null,
  event_status text not null check (
    event_status in (
      'active',
      'pending_more_evidence',
      'rejected',
      'archived'
    )
  ),
  lifecycle_stage text not null check (
    lifecycle_stage in (
      'raw_ingested',
      'normalized',
      'candidate_detected',
      'typed',
      'hypothesis_built',
      'mapped',
      'watching',
      'validated',
      'archived'
    )
  ),
  importance_level text not null check (
    importance_level in (
      'low',
      'medium',
      'high',
      'critical'
    )
  ),
  novelty_level text not null check (
    novelty_level in (
      'old_story',
      'known_story_new_detail',
      'meaningful_new_story',
      'structural_new_story'
    )
  ),
  market_scope text not null check (
    market_scope in (
      'single_stock',
      'sector',
      'industry_chain',
      'cross_market',
      'macro_mapping'
    )
  ),
  event_type_primary text not null,
  event_type_secondary text,
  theme_key text,
  theme_delta text check (
    theme_delta in (
      'escalation',
      'continuation',
      'deescalation',
      'noise'
    )
  ),
  theme_state_snapshot jsonb not null default '{}'::jsonb,
  delta_reason text,
  trigger_facts jsonb not null default '[]'::jsonb,
  counter_facts jsonb not null default '[]'::jsonb,
  source_refs jsonb not null default '[]'::jsonb,
  primary_entities jsonb not null default '[]'::jsonb,
  secondary_entities jsonb not null default '[]'::jsonb,
  event_tags jsonb not null default '[]'::jsonb,
  confidence_initial numeric(5,4),
  parent_theme_id uuid,
  related_event_ids jsonb not null default '[]'::jsonb,
  rejection_reason text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

alter table public.event_cards
  add column if not exists theme_key text;

alter table public.event_cards
  add column if not exists theme_delta text;

alter table public.event_cards
  add column if not exists theme_state_snapshot jsonb not null default '{}'::jsonb;

alter table public.event_cards
  add column if not exists delta_reason text;

do $$
begin
  if not exists (
    select 1
    from pg_constraint
    where conname = 'chk_event_cards_theme_delta'
      and conrelid = 'public.event_cards'::regclass
  ) then
    alter table public.event_cards
      add constraint chk_event_cards_theme_delta check (
        theme_delta is null
        or theme_delta in ('escalation', 'continuation', 'deescalation', 'noise')
      );
  end if;
end
$$;

create index if not exists idx_event_cards_status_updated
  on public.event_cards (event_status, updated_at desc);

create index if not exists idx_event_cards_stage_updated
  on public.event_cards (lifecycle_stage, updated_at desc);

create index if not exists idx_event_cards_event_date
  on public.event_cards (event_date desc);

create index if not exists idx_event_cards_type_primary_date
  on public.event_cards (event_type_primary, event_date desc);

create index if not exists idx_event_cards_market_scope_date
  on public.event_cards (market_scope, event_date desc);

create index if not exists idx_event_cards_theme_key_updated
  on public.event_cards (theme_key, updated_at desc);


create table if not exists public.event_source_refs (
  id bigserial primary key,
  event_id uuid not null references public.event_cards (event_id) on delete cascade,
  raw_news_id uuid not null references public.raw_news (raw_news_id) on delete cascade,
  ref_role text not null default 'supporting_fact',
  is_primary boolean not null default false,
  created_at timestamptz not null default now(),
  unique (event_id, raw_news_id)
);

create index if not exists idx_event_source_refs_event_id
  on public.event_source_refs (event_id);

create index if not exists idx_event_source_refs_raw_news_id
  on public.event_source_refs (raw_news_id);


create table if not exists public.hypothesis_cards (
  hypothesis_id uuid primary key default gen_random_uuid(),
  event_id uuid not null references public.event_cards (event_id) on delete cascade,
  version integer not null default 1 check (version >= 1),
  is_latest boolean not null default true,
  superseded_by uuid references public.hypothesis_cards (hypothesis_id),
  thesis_type text not null check (
    thesis_type in (
      'theme_ignition',
      'single_stock_repricing',
      'industry_chain_pass_through',
      'supply_shock_trade',
      'policy_expectation_trade',
      'price_elasticity_trade',
      'order_realization_trade',
      'observation_only'
    )
  ),
  hypothesis_title text not null,
  thesis_summary text not null,
  mechanism_chain jsonb not null default '[]'::jsonb,
  why_this_path text not null,
  why_not_other_paths text,
  historical_analog_refs jsonb not null default '[]'::jsonb,
  required_confirmations jsonb not null default '[]'::jsonb,
  invalidating_conditions jsonb not null default '[]'::jsonb,
  expected_market_behavior jsonb not null default '[]'::jsonb,
  impact_scope text not null check (
    impact_scope in (
      'single_stock_only',
      'leading_names_first',
      'sector_diffusion_possible',
      'industry_chain_wide'
    )
  ),
  time_horizon text not null check (
    time_horizon in (
      'intraday',
      't_plus_1_to_3',
      'one_week',
      'multi_week',
      'structural_tracking'
    )
  ),
  priority_level text not null check (
    priority_level in (
      'watch',
      'important',
      'urgent',
      'must_review'
    )
  ),
  tradeability_level text not null check (
    tradeability_level in (
      'noise',
      'observe_only',
      'conditional_trade',
      'high_conviction_if_confirmed'
    )
  ),
  evidence_refs jsonb not null default '[]'::jsonb,
  created_by text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists idx_hypothesis_event_id
  on public.hypothesis_cards (event_id, created_at desc);

create index if not exists idx_hypothesis_priority_created
  on public.hypothesis_cards (priority_level, created_at desc);

create index if not exists idx_hypothesis_tradeability_created
  on public.hypothesis_cards (tradeability_level, created_at desc);


create table if not exists public.stock_role_mappings (
  mapping_id uuid primary key default gen_random_uuid(),
  event_id uuid not null references public.event_cards (event_id) on delete cascade,
  hypothesis_id uuid not null references public.hypothesis_cards (hypothesis_id) on delete cascade,
  stock_code text not null,
  stock_name text not null,
  role_type text not null check (
    role_type in (
      'theme_leader',
      'high_recognition',
      'core_component',
      'system_integrator',
      'resource_upstream',
      'price_elasticity',
      'order_realization',
      'policy_anchor',
      'follow_up_candidate',
      'comparison_baseline'
    )
  ),
  role_subtype text,
  role_reason text not null,
  selection_basis text not null,
  exposure_type text,
  historical_behavior text,
  watch_metrics jsonb not null default '[]'::jsonb,
  disqualifying_risks jsonb not null default '[]'::jsonb,
  priority_rank integer not null check (priority_rank > 0),
  mapping_confidence text not null check (
    mapping_confidence in (
      'low',
      'medium',
      'high'
    )
  ),
  created_at timestamptz not null default now()
);

create unique index if not exists idx_stock_role_unique_mapping
  on public.stock_role_mappings (
    hypothesis_id,
    stock_code,
    role_type,
    coalesce(role_subtype, '')
  );

create index if not exists idx_stock_role_hypothesis_rank
  on public.stock_role_mappings (hypothesis_id, priority_rank);

create index if not exists idx_stock_role_stock_code_created
  on public.stock_role_mappings (stock_code, created_at desc);

create index if not exists idx_stock_role_role_type_created
  on public.stock_role_mappings (role_type, created_at desc);


create table if not exists public.watch_tasks (
  task_id uuid primary key default gen_random_uuid(),
  event_id uuid not null references public.event_cards (event_id) on delete cascade,
  hypothesis_id uuid not null references public.hypothesis_cards (hypothesis_id) on delete cascade,
  task_type text not null check (
    task_type in (
      'price_watch',
      'policy_watch',
      'commodity_watch',
      'company_filing_watch',
      'leading_stock_watch',
      'market_board_watch',
      'supply_chain_watch',
      'geopolitical_watch',
      'theme_rotation_watch',
      'review_watch'
    )
  ),
  task_subject text not null,
  task_goal text not null,
  task_frequency text not null check (
    task_frequency in (
      '1m',
      '5m',
      '15m',
      '1h',
      'daily',
      'weekly'
    )
  ),
  task_source text not null,
  trigger_condition text not null,
  stop_condition text not null,
  task_status text not null check (
    task_status in (
      'active',
      'paused',
      'completed',
      'expired',
      'cancelled'
    )
  ),
  priority_level text not null check (
    priority_level in (
      'low',
      'medium',
      'high',
      'critical'
    )
  ),
  severity_if_missed text,
  owner_module text,
  derived_from_logic text,
  latest_snapshot jsonb not null default '{}'::jsonb,
  last_checked_at timestamptz,
  next_run_at timestamptz not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create unique index if not exists idx_watch_tasks_unique_subject
  on public.watch_tasks (hypothesis_id, task_type, task_subject);

create index if not exists idx_watch_tasks_status_next_run
  on public.watch_tasks (task_status, next_run_at);

create index if not exists idx_watch_tasks_event_id
  on public.watch_tasks (event_id);

create index if not exists idx_watch_tasks_hypothesis_id
  on public.watch_tasks (hypothesis_id);

create index if not exists idx_watch_tasks_priority_status
  on public.watch_tasks (priority_level, task_status, next_run_at);


create table if not exists public.watch_task_runs (
  id bigserial primary key,
  task_id uuid not null references public.watch_tasks (task_id) on delete cascade,
  run_started_at timestamptz not null,
  run_finished_at timestamptz,
  run_status text not null check (
    run_status in (
      'success',
      'partial',
      'failed',
      'skipped'
    )
  ),
  snapshot jsonb not null default '{}'::jsonb,
  diff_summary text,
  triggered_update boolean not null default false,
  created_event_id uuid references public.event_cards (event_id),
  created_at timestamptz not null default now()
);

create index if not exists idx_watch_task_runs_task_started
  on public.watch_task_runs (task_id, run_started_at desc);

create index if not exists idx_watch_task_runs_status_started
  on public.watch_task_runs (run_status, run_started_at desc);


do $$
begin
  if not exists (
    select 1
    from pg_trigger
    where tgname = 'trg_theme_memory_set_updated_at'
  ) then
    create trigger trg_theme_memory_set_updated_at
    before update on public.theme_memory
    for each row
    execute function public.set_updated_at();
  end if;
end
$$;

do $$
begin
  if not exists (
    select 1
    from pg_trigger
    where tgname = 'trg_event_cards_set_updated_at'
  ) then
    create trigger trg_event_cards_set_updated_at
    before update on public.event_cards
    for each row
    execute function public.set_updated_at();
  end if;
end
$$;

do $$
begin
  if not exists (
    select 1
    from pg_trigger
    where tgname = 'trg_watch_tasks_set_updated_at'
  ) then
    create trigger trg_watch_tasks_set_updated_at
    before update on public.watch_tasks
    for each row
    execute function public.set_updated_at();
  end if;
end
$$;

do $$
begin
  if not exists (
    select 1
    from pg_trigger
    where tgname = 'trg_hypothesis_cards_set_updated_at'
  ) then
    create trigger trg_hypothesis_cards_set_updated_at
    before update on public.hypothesis_cards
    for each row
    execute function public.set_updated_at();
  end if;
end
$$;
