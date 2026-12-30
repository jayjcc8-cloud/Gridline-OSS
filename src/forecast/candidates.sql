CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.candidates (
    candidate_id text PRIMARY KEY,
    generated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS candidates_business_day ON forecast.candidates (
    (payload->>'market'), (payload->>'portfolio'), (payload->>'delivery_date'), generated_at DESC
);
