CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.sample_changes (
    seq bigserial PRIMARY KEY, id uuid NOT NULL UNIQUE, market text NOT NULL,
    revision integer NOT NULL, day date NOT NULL, user_code text NOT NULL,
    hour smallint NOT NULL CHECK (hour BETWEEN 0 AND 23), value text,
    actor text NOT NULL, reason text NOT NULL, previous uuid,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS sample_changes_market_revision_day_user_code_hour_seq_idx ON forecast.sample_changes (market, revision, day, user_code, hour, seq DESC);
