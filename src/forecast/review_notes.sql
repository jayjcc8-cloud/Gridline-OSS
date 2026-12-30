CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.review_notes (
    review_id text PRIMARY KEY, note text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(), updated_by text);
