CREATE TABLE IF NOT EXISTS forecast.generations (
    request_id text PRIMARY KEY,
    command_hash text NOT NULL,
    candidate_id text NOT NULL REFERENCES forecast.candidates(candidate_id),
    actor text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS generations_candidate_id_created_at_idx ON forecast.generations (candidate_id, created_at DESC);
