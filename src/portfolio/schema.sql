CREATE SCHEMA IF NOT EXISTS portfolio;

CREATE TABLE IF NOT EXISTS portfolio.roster_batches (
    market text NOT NULL,
    portfolio text NOT NULL,
    batch_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('baseline', 'change')),
    baseline_id text NOT NULL,
    baseline_date date,
    known_at timestamptz NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now(),
    normalized_source_sha256 text NOT NULL,
    document jsonb NOT NULL,
    PRIMARY KEY (market, portfolio, batch_id)
);

CREATE TABLE IF NOT EXISTS portfolio.roster_versions (
    roster_version text PRIMARY KEY,
    frozen jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
