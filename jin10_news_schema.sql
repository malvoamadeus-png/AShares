-- Jin10 快讯表（Supabase Postgres）
create table if not exists public.jin10_news (
  news_id text primary key,
  news_time timestamp without time zone,
  title text not null,
  importance integer not null default 0,
  created_at timestamp without time zone not null default now()
);

create index if not exists idx_jin10_news_time on public.jin10_news (news_time desc);
create index if not exists idx_jin10_news_importance_time on public.jin10_news (importance, news_time desc);

-- 快讯简报表（重要：每小时；普通：每3小时）
create table if not exists public.jin10_news_brief (
  id bigserial primary key,
  brief_type text not null,
  period_start timestamp without time zone not null,
  period_end timestamp without time zone not null,
  importance integer not null default 0,
  news_count integer not null default 0,
  summary text not null,
  model_name text,
  created_at timestamp without time zone not null default now(),
  unique (brief_type, period_start)
);

create index if not exists idx_jin10_news_brief_type_time
  on public.jin10_news_brief (brief_type, period_start desc);

-- Phase 2 粗筛事件 JSON（2步AI管线中间产物）
ALTER TABLE public.jin10_news_brief ADD COLUMN IF NOT EXISTS phase2_events text;
