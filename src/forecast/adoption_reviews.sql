CREATE SCHEMA IF NOT EXISTS forecast;
CREATE TABLE IF NOT EXISTS forecast.adoption_reviews (
    adoption_id text NOT NULL, settlement_revision integer NOT NULL,
    result jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (adoption_id, settlement_revision)
);
