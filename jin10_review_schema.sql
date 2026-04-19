-- 事件复盘表：每条 = 一个事件在一个窗口中的三层验证结果
CREATE TABLE IF NOT EXISTS public.jin10_review (
    id                      bigserial PRIMARY KEY,
    review_date             date NOT NULL,
    brief_type              text NOT NULL,
    period_start            timestamp without time zone NOT NULL,
    event_title             text NOT NULL,
    predicted_direction     text,
    -- Layer 1: 事件兑现
    layer1_result           text,
    layer1_reason           text,
    -- Layer 2: 板块映射
    layer2_predicted_sector text,
    layer2_actual_sectors   text,
    layer2_result           text,
    layer2_reason           text,
    -- Layer 3: 个股验证
    layer3_predicted_stocks jsonb,
    layer3_actual_performance jsonb,
    layer3_result           text,
    layer3_reason           text,
    -- 综合
    overall_score           integer DEFAULT 0,
    created_at              timestamp without time zone NOT NULL DEFAULT now(),
    UNIQUE (review_date, brief_type, period_start, event_title)
);

CREATE INDEX IF NOT EXISTS idx_jin10_review_date
    ON public.jin10_review (review_date DESC);
CREATE INDEX IF NOT EXISTS idx_jin10_review_brief
    ON public.jin10_review (brief_type, review_date DESC);

-- 智慧规则表：从历史复盘中沉淀的方法论
CREATE TABLE IF NOT EXISTS public.jin10_wisdom (
    id              bigserial PRIMARY KEY,
    category        text NOT NULL,
    rule_text       text NOT NULL,
    derived_from    text,
    hit_count       integer NOT NULL DEFAULT 0,
    miss_count      integer NOT NULL DEFAULT 0,
    confidence      real NOT NULL DEFAULT 0.5,
    status          text NOT NULL DEFAULT 'active',
    created_at      timestamp without time zone NOT NULL DEFAULT now(),
    updated_at      timestamp without time zone NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_jin10_wisdom_category
    ON public.jin10_wisdom (category, status);

-- wisdom 表扩展：支持案例型智慧
ALTER TABLE public.jin10_wisdom ADD COLUMN IF NOT EXISTS wisdom_type text NOT NULL DEFAULT 'rule';
ALTER TABLE public.jin10_wisdom ADD COLUMN IF NOT EXISTS evidence_chain jsonb DEFAULT '[]'::jsonb;
ALTER TABLE public.jin10_wisdom ADD COLUMN IF NOT EXISTS source_events jsonb DEFAULT '[]'::jsonb;
