SET LOCAL search_path TO upstream_data, pg_catalog;

-- A trading user can have several accounts and meters. These are already
-- aggregated by the platform and must never be interpreted as meter readings.
CREATE TABLE user_hourly (
    observed_date date NOT NULL,
    user_code text NOT NULL CHECK (user_code <> ''),
    user_name text NOT NULL CHECK (user_name <> ''),
    total_mwh numeric NOT NULL CHECK (total_mwh >= 0),
    hours_mwh numeric[] NOT NULL CHECK (
        array_ndims(hours_mwh) = 1 AND array_lower(hours_mwh, 1) = 1
        AND cardinality(hours_mwh) = 24 AND array_position(hours_mwh, NULL) IS NULL
        AND 0 <= ALL(hours_mwh)
    ),
    batch_id bigint NOT NULL,
    source_dataset text GENERATED ALWAYS AS ('user_hourly'::text) STORED,
    PRIMARY KEY (observed_date, user_code),
    FOREIGN KEY (batch_id, source_dataset) REFERENCES sync_batches(id, dataset)
);
CREATE INDEX user_hourly_history ON user_hourly(user_code, observed_date);
