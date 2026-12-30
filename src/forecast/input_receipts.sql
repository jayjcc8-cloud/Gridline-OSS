CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.input_receipts (
    kind text NOT NULL CHECK (kind IN ('candidate','period','adjustment','adoption','review')),
    subject_id text NOT NULL,
    revision integer NOT NULL CHECK (revision >= 0),
    inputs jsonb NOT NULL,
    backend_sha256 text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (kind, subject_id, revision)
);
