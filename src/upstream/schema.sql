CREATE SCHEMA IF NOT EXISTS upstream_data;
SET LOCAL search_path TO upstream_data, pg_catalog;

-- One immutable, normalized snapshot for each distinct upstream content hash.
-- Raw workbooks are retained separately; they are evidence, not query inputs.
CREATE TABLE IF NOT EXISTS sync_batches (
    id bigserial PRIMARY KEY,
    dataset text NOT NULL,
    endpoint text NOT NULL,
    fetched_at timestamptz NOT NULL,
    source_filename text NOT NULL,
    raw_sha256 text NOT NULL CHECK (raw_sha256 ~ '^[0-9a-f]{64}$'),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    row_count integer NOT NULL CHECK (row_count >= 0),
    date_from date,
    date_to date,
    checks jsonb NOT NULL DEFAULT '{}'::jsonb,
    payload jsonb NOT NULL,
    UNIQUE (dataset, content_sha256)
);

CREATE INDEX IF NOT EXISTS sync_batches_latest
    ON sync_batches (dataset, id DESC);

-- Current child tables are replaced from one batch in the same transaction.
-- Historical values remain available in sync_batches.payload.
CREATE TABLE IF NOT EXISTS customer_hourly (
    observed_date date PRIMARY KEY,
    total numeric NOT NULL,
    hours numeric[] NOT NULL CHECK (
        array_ndims(hours) = 1 AND array_lower(hours, 1) = 1
        AND cardinality(hours) = 24
    ),
    batch_id bigint NOT NULL REFERENCES sync_batches(id)
);

CREATE TABLE IF NOT EXISTS market_hourly (
    observed_date date PRIMARY KEY,
    prices numeric[] NOT NULL CHECK (
        array_ndims(prices) = 1 AND array_lower(prices, 1) = 1
        AND cardinality(prices) = 24
    ),
    energy numeric[] NOT NULL CHECK (
        array_ndims(energy) = 1 AND array_lower(energy, 1) = 1
        AND cardinality(energy) = 24
    ),
    batch_id bigint NOT NULL REFERENCES sync_batches(id)
);

CREATE TABLE IF NOT EXISTS retail_contracts (
    product_year smallint NOT NULL CHECK (product_year IN (2026, 2027)),
    contract_no text NOT NULL,
    user_code text,
    user_name text,
    status text,
    start_date date,
    end_date date,
    payload jsonb NOT NULL,
    batch_id bigint NOT NULL REFERENCES sync_batches(id),
    PRIMARY KEY (product_year, contract_no)
);

CREATE INDEX IF NOT EXISTS retail_contracts_user
    ON retail_contracts (product_year, user_code);
