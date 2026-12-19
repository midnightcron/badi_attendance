-- TimescaleDB schema for badi occupancy data.
-- Runs automatically when the postgres container first starts (empty data dir).

-- ── Raw readings hypertable ──────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS occupancy (
    ts                  TIMESTAMPTZ NOT NULL,
    occupancy_oerlikon  INTEGER,
    occupancy_city      INTEGER
);

SELECT create_hypertable(
    'occupancy', 'ts',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists => TRUE
);

-- Index on individual locations for dashboard queries
CREATE INDEX IF NOT EXISTS idx_occ_oerlikon ON occupancy (ts) WHERE occupancy_oerlikon IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_occ_city     ON occupancy (ts) WHERE occupancy_city IS NOT NULL;

-- ── Continuous aggregate: per-weekday × 15-min slot ──────────────────────────
-- Replaces the Python aggregator.py loop. TimescaleDB refreshes this hourly.

CREATE MATERIALIZED VIEW IF NOT EXISTS occupancy_15min
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('15 minutes', ts)   AS bucket,
    EXTRACT(DOW FROM ts)::int       AS dow,
    AVG(occupancy_oerlikon)         AS avg_oerlikon,
    STDDEV(occupancy_oerlikon)      AS std_oerlikon,
    COUNT(occupancy_oerlikon)       AS cnt_oerlikon,
    AVG(occupancy_city)             AS avg_city,
    STDDEV(occupancy_city)          AS std_city,
    COUNT(occupancy_city)           AS cnt_city
FROM occupancy
GROUP BY bucket, dow
WITH NO DATA;

SELECT add_continuous_aggregate_policy(
    'occupancy_15min',
    start_offset      => INTERVAL '90 days',
    end_offset        => INTERVAL '1 hour',
    schedule_interval => INTERVAL '1 hour',
    if_not_exists     => TRUE
);

-- ── Compression policy ───────────────────────────────────────────────────────
-- Compress chunks older than 7 days. ~21k rows/day at 2 int columns → trivial.

-- Compression must be enabled before the policy; without it the policy was never
-- created and nothing got compressed (fixed Dec 2026: 630 MB -> 40 MB).
ALTER TABLE occupancy SET (timescaledb.compress, timescaledb.compress_orderby = 'ts DESC');

SELECT add_compression_policy(
    'occupancy',
    INTERVAL '7 days',
    if_not_exists => TRUE
);

-- ── Write optimisation ───────────────────────────────────────────────────────
-- Tolerate losing ~200ms of readings on a hard crash (power outage).
-- For occupancy data this is fully acceptable.

ALTER SYSTEM SET synchronous_commit = 'off';
SELECT pg_reload_conf();

-- ── Daily rollup and opening hours ───────────────────────────────────────────
-- Created and filled by the nightly exporter (src/exporter/rollups.py): opening_hours
-- (public hours per location and weekday, dow 0 = Monday) and occupancy_daily (one
-- row per Zurich day and location, over public opening hours). Note the counter also
-- counts club training outside public hours (e.g. Oerlikon Mon/Tue/Thu 20-22).
-- calendar_days (Zurich school and public holidays) and forecast_slots (p25, median,
-- p75 per location, day kind, weekday and 15-min slot from the last 8 matching days)
-- are also maintained nightly by the exporter (rollups.refresh_forecast).
-- Lane plans (src/exporter/plans.py): lane_plans, lane_plan_cells, lane_plan_legend, and
-- special_hours (holiday opening hours), parsed from the archived Sportamt PDFs.
-- Groups (src/exporter/groups.py): detect_classes() (SQL function, also used live by the
-- API), class_events (school class arrivals) and estimate_params (club swimmers per lane).
