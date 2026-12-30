-- A receipt must match the exact product, including the contract year.
SET LOCAL search_path TO upstream_data, pg_catalog;
ALTER TABLE sync_batches ADD CONSTRAINT sync_batch_product UNIQUE (id, dataset);

ALTER TABLE customer_hourly
    DROP CONSTRAINT customer_hourly_batch_id_fkey,
    ADD COLUMN source_dataset text GENERATED ALWAYS AS ('customer_hourly'::text) STORED,
    ADD FOREIGN KEY (batch_id, source_dataset) REFERENCES sync_batches(id, dataset);
ALTER TABLE market_hourly
    DROP CONSTRAINT market_hourly_batch_id_fkey,
    ADD COLUMN source_dataset text GENERATED ALWAYS AS ('market_price_volume'::text) STORED,
    ADD FOREIGN KEY (batch_id, source_dataset) REFERENCES sync_batches(id, dataset);
ALTER TABLE retail_contracts
    DROP CONSTRAINT retail_contracts_batch_id_fkey,
    ADD COLUMN source_dataset text GENERATED ALWAYS AS ('retail_contracts_' || product_year::text) STORED,
    ADD FOREIGN KEY (batch_id, source_dataset) REFERENCES sync_batches(id, dataset);

-- One writer stores a complete compressed hourly batch. Readers only advance
-- the per-market/product cursor after local publication has committed.
CREATE TABLE weather_batches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    market text NOT NULL,
    product text NOT NULL CHECK (product IN ('observations', 'forecasts')),
    source_version text NOT NULL,
    acquired_at timestamptz NOT NULL,
    location_sha256 text NOT NULL CHECK (location_sha256 ~ '^[0-9a-f]{64}$'),
    state jsonb NOT NULL,
    row_count integer NOT NULL CHECK (row_count > 0),
    rows_gzip bytea NOT NULL,
    UNIQUE (market, product, source_version)
);
CREATE INDEX weather_batches_poll ON weather_batches (market, product, id);
