CREATE INDEX clock_syncs_cycle ON clock_syncs (cycle_id, id);
CREATE INDEX clock_backfills_cycle ON clock_backfills (cycle_id, id);
CREATE INDEX clock_orders_cycle ON clock_orders (cycle_id, status);
CREATE INDEX clock_events_cycle ON clock_events (cycle_id, seq);
