CREATE TABLE IF NOT EXISTS forecast.adjustments (
    candidate_id text NOT NULL REFERENCES forecast.candidates,
    revision integer NOT NULL CHECK (revision > 0),
    request_id text NOT NULL,
    command jsonb NOT NULL,
    edited_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    current_at_edit text,
    PRIMARY KEY (candidate_id, revision),
    UNIQUE (candidate_id, request_id)
);

CREATE TABLE IF NOT EXISTS forecast.adoptions (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    adoption_id text UNIQUE NOT NULL,
    candidate_id text NOT NULL REFERENCES forecast.candidates,
    market text NOT NULL,
    portfolio text NOT NULL,
    delivery_date date NOT NULL,
    mode text NOT NULL CHECK (mode IN ('trial','official')),
    request_id text NOT NULL,
    command jsonb NOT NULL,
    snapshot jsonb NOT NULL,
    UNIQUE (candidate_id, request_id)
);

CREATE INDEX IF NOT EXISTS adoptions_by_scope ON forecast.adoptions
    (market, portfolio, delivery_date, mode, sequence DESC);
