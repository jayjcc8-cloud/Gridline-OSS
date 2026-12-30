-- A check can succeed without changing any normalized data. Keep that distinction.
SET LOCAL search_path TO upstream_data, pg_catalog;
CREATE TABLE sync_checks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset text NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    platform_updated_at timestamptz,
    status text NOT NULL CHECK (status IN ('created','updated','unchanged','no_data','failed')),
    batch_id bigint,
    FOREIGN KEY (batch_id, dataset) REFERENCES sync_batches(id, dataset),
    CHECK ((status IN ('created','updated','unchanged')) = (batch_id IS NOT NULL))
);
CREATE INDEX sync_checks_recent ON sync_checks (dataset, id DESC);
