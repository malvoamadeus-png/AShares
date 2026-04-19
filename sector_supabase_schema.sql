create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create table if not exists public.sector_daily_ranking (
  id bigserial primary key,
  trade_date date not null,
  rank integer not null check (rank > 0),
  code text not null,
  name text not null,
  change_pct double precision,
  turnover_pct double precision,
  created_at timestamptz not null default now(),
  unique (trade_date, rank),
  unique (trade_date, code)
);

create index if not exists idx_sector_daily_ranking_trade_date
  on public.sector_daily_ranking (trade_date desc);

create index if not exists idx_sector_daily_ranking_name
  on public.sector_daily_ranking (trade_date desc, name);


create table if not exists public.sector_stock_daily (
  id bigserial primary key,
  trade_date date not null,
  sector_code text not null,
  sector_name text not null,
  stock_code text not null,
  stock_name text not null,
  stock_change_f3 double precision,
  created_at timestamptz not null default now(),
  unique (trade_date, sector_code, stock_code)
);

create index if not exists idx_sector_stock_daily_trade_sector
  on public.sector_stock_daily (trade_date desc, sector_code, stock_change_f3 desc);

create index if not exists idx_sector_stock_daily_trade_stock
  on public.sector_stock_daily (trade_date desc, stock_code);


create table if not exists public.sector_research_daily (
  id bigserial primary key,
  trade_date date not null,
  sector_code text not null,
  sector_name text not null,
  model_name text not null,
  classification_check text not null default '',
  today_reason text not null default '',
  historical_cases text not null default '',
  sustainability_judgement text not null default '',
  future_triggers text not null default '',
  upstream_downstream_rotation text not null default '',
  raw_json text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (trade_date, sector_code)
);

create index if not exists idx_sector_research_daily_trade_date
  on public.sector_research_daily (trade_date desc);

create index if not exists idx_sector_research_daily_sector
  on public.sector_research_daily (trade_date desc, sector_code);

do $$
begin
  if not exists (
    select 1
    from pg_trigger
    where tgname = 'trg_sector_research_daily_set_updated_at'
  ) then
    create trigger trg_sector_research_daily_set_updated_at
    before update on public.sector_research_daily
    for each row
    execute function public.set_updated_at();
  end if;
end
$$;


create table if not exists public.sector_research_meta (
  id bigserial primary key,
  trade_date date not null,
  sector_code text not null,
  request_id text,
  latency_ms integer,
  input_tokens integer,
  output_tokens integer,
  status text not null,
  error_message text,
  created_at timestamptz not null default now()
);

create index if not exists idx_sector_research_meta_trade_sector
  on public.sector_research_meta (trade_date desc, sector_code, created_at desc);

create index if not exists idx_sector_research_meta_status_created
  on public.sector_research_meta (status, created_at desc);


create table if not exists public.industry_sector_momentum_daily (
  id bigserial primary key,
  trade_date date not null,
  direction text not null check (direction in ('up', 'down')),
  rank integer not null check (rank > 0),
  code text not null,
  name text not null,
  change_pct double precision,
  turnover_pct double precision,
  created_at timestamptz not null default now(),
  unique (trade_date, direction, rank),
  unique (trade_date, direction, code)
);

create index if not exists idx_industry_sector_momentum_daily_trade_direction
  on public.industry_sector_momentum_daily (trade_date desc, direction, rank);
