CREATE SCHEMA IF NOT EXISTS trading;
CREATE TABLE IF NOT EXISTS trading.position_versions (
    market text NOT NULL,
    portfolio text NOT NULL,
    delivery_date date NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    request_id uuid UNIQUE NOT NULL,
    source text NOT NULL,
    actor text NOT NULL,
    hourly_mwh numeric[] NOT NULL CHECK (array_length(hourly_mwh, 1) = 24 AND array_position(hourly_mwh, NULL) IS NULL),
    adoption_id text,
    saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (market, portfolio, delivery_date, revision)
);
