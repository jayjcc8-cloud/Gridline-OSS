CREATE SCHEMA IF NOT EXISTS gd_settlement;
SET LOCAL search_path TO gd_settlement, pg_catalog;

CREATE TABLE IF NOT EXISTS archive_snapshots (
    snapshot_id text PRIMARY KEY,
    generated_at timestamptz,
    ingested_at timestamptz,
    date_from date,
    date_to date,
    summary jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS settlement_batches (
    snapshot_id text PRIMARY KEY REFERENCES archive_snapshots,
    revision integer NOT NULL UNIQUE CHECK (revision > 0)
);
CREATE TABLE IF NOT EXISTS source_files (
    snapshot_id text REFERENCES settlement_batches,
    source_file text,
    sha256 text NOT NULL,
    details jsonb NOT NULL,
    PRIMARY KEY (snapshot_id, source_file)
);
CREATE TABLE IF NOT EXISTS settlement_day_versions (
    electricity_user_code text NOT NULL,
    reading_date date NOT NULL,
    first_revision integer NOT NULL REFERENCES settlement_batches(revision),
    next_revision integer REFERENCES settlement_batches(revision),
    record_status text NOT NULL,
    value_sum_raw numeric,
    details jsonb NOT NULL,
    PRIMARY KEY (reading_date, electricity_user_code, first_revision),
    CHECK (first_revision < next_revision)
);
CREATE TABLE IF NOT EXISTS settlement_curve_versions (
    electricity_user_code text NOT NULL,
    reading_date date NOT NULL,
    first_revision integer NOT NULL REFERENCES settlement_batches(revision),
    next_revision integer REFERENCES settlement_batches(revision),
    amounts numeric[] NOT NULL,
    PRIMARY KEY (reading_date, electricity_user_code, first_revision),
    CHECK (first_revision < next_revision),
    CHECK (array_ndims(amounts) = 1 AND array_lower(amounts, 1) = 1 AND cardinality(amounts) = 24)
);
CREATE TABLE IF NOT EXISTS semantics_confirmations (
    confirmation_id text PRIMARY KEY, confirmed_at date, confirmed_by text, scope text,
    unit text, measure_type text, interval_semantics text, time_zone_status text,
    availability_status text, statement text, status text, details jsonb, imported_at timestamptz,
    version text, supersedes text, superseded_by text
);
CREATE TABLE IF NOT EXISTS retained_files (
    registered_sha256 text PRIMARY KEY, retained_file text NOT NULL,
    retained_sha256 text NOT NULL, evidence text NOT NULL,
    sheet text NOT NULL, hour_columns text[] NOT NULL,
    recovery_record text, reconciled_hourly_rows integer
);
CREATE TABLE IF NOT EXISTS archive_import (
    singleton boolean PRIMARY KEY CHECK (singleton),
    fingerprint text NOT NULL, exports jsonb NOT NULL, imported_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS settlement_user_names (
    snapshot_id text NOT NULL REFERENCES settlement_batches,
    user_code text NOT NULL, company_name text NOT NULL,
    PRIMARY KEY (snapshot_id, user_code)
);
CREATE TABLE IF NOT EXISTS user_name_import (
    singleton boolean PRIMARY KEY CHECK (singleton), source_sha256 text NOT NULL
);

-- Published first-pass attributes from the legacy customer archive.
CREATE TABLE IF NOT EXISTS profile_releases (
    release_id text PRIMARY KEY,
    snapshot_id text NOT NULL REFERENCES settlement_batches,
    published_at timestamptz NOT NULL,
    entry_count integer NOT NULL CHECK (entry_count >= 0)
);
CREATE TABLE IF NOT EXISTS profile_entries (
    release_id text NOT NULL REFERENCES profile_releases,
    electricity_user_code text NOT NULL,
    city text, city_status text, city_confidence text, city_basis text,
    district text, industry text, industry_status text, industry_basis text,
    credit_code text, credit_code_status text, credit_code_basis text,
    PRIMARY KEY (release_id, electricity_user_code)
);
