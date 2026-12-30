CREATE SCHEMA IF NOT EXISTS modeling;
CREATE TABLE IF NOT EXISTS modeling.datasets (
    dataset_id text PRIMARY KEY,
    generated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    manifest jsonb NOT NULL
);

-- A user-day holds its 24 hourly inputs and targets together, with one copy of each reference curve.
CREATE TABLE IF NOT EXISTS modeling.user_days (
    dataset_id text NOT NULL REFERENCES modeling.datasets,
    delivery_date date NOT NULL,
    user_code text COLLATE "C" NOT NULL,
    split text NOT NULL CHECK (split IN ('train', 'backtest')),
    data jsonb NOT NULL,
    PRIMARY KEY (dataset_id, delivery_date, user_code)
);
CREATE INDEX IF NOT EXISTS model_user_days_by_user ON modeling.user_days (dataset_id, user_code, delivery_date);
