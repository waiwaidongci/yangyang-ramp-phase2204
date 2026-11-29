-- 换潮位钟后的放单账本：潮次、对钟范围、补录、放单与事件线索。
-- 写操作在服务层以 clock_cycles 行锁（SELECT ... FOR UPDATE）按潮次串行化。
CREATE TABLE clock_cycles (
    cycle_id text PRIMARY KEY CHECK (char_length(cycle_id) BETWEEN 2 AND 64),
    curve_run_id uuid NOT NULL REFERENCES runs(id),
    covered_minutes jsonb NOT NULL CHECK (jsonb_typeof(covered_minutes) = 'array'),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE clock_syncs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cycle_id text NOT NULL REFERENCES clock_cycles(cycle_id) ON DELETE CASCADE,
    lower_offset integer CHECK (lower_offset BETWEEN -744 AND 744),
    upper_offset integer CHECK (upper_offset BETWEEN -744 AND 744),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (lower_offset IS NULL OR upper_offset IS NULL OR lower_offset <= upper_offset)
);
CREATE TABLE clock_backfills (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cycle_id text NOT NULL REFERENCES clock_cycles(cycle_id) ON DELETE CASCADE,
    backfill_id text NOT NULL,
    new_minute integer NOT NULL CHECK (new_minute BETWEEN 0 AND 744),
    status text NOT NULL CHECK (status IN ('released','suspended','in_range','conflict')),
    adjudication jsonb NOT NULL,
    order_no text,
    posted_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cycle_id, backfill_id)
);
CREATE TABLE clock_orders (
    order_no text PRIMARY KEY,
    cycle_id text NOT NULL REFERENCES clock_cycles(cycle_id) ON DELETE CASCADE,
    source text NOT NULL CHECK (source IN ('legacy','backfill')),
    curve_run_id uuid NOT NULL REFERENCES runs(id),
    new_minute integer CHECK (new_minute IS NULL OR new_minute BETWEEN 0 AND 744),
    occupied_minutes jsonb NOT NULL CHECK (jsonb_typeof(occupied_minutes) = 'array'),
    status text NOT NULL CHECK (status IN ('released','claimed')),
    offset_basis jsonb,
    backfill_id text,
    claimed_by uuid REFERENCES users(id),
    claimed_at timestamptz,
    lineage jsonb NOT NULL CHECK (jsonb_typeof(lineage) = 'array'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cycle_id, backfill_id),
    CHECK ((source = 'legacy') = (new_minute IS NULL AND backfill_id IS NULL)),
    CHECK ((status = 'claimed') = (claimed_at IS NOT NULL AND claimed_by IS NOT NULL))
);
CREATE TABLE clock_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cycle_id text NOT NULL REFERENCES clock_cycles(cycle_id) ON DELETE CASCADE,
    seq integer NOT NULL,
    event text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cycle_id, seq)
);
