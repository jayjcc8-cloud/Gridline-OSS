CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.periods (
    period_id text PRIMARY KEY,
    generated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    header jsonb NOT NULL,
    calendar jsonb NOT NULL,
    evidence jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS periods_by_horizon ON forecast.periods ((header->>'horizon'), generated_at DESC);
