CREATE SCHEMA IF NOT EXISTS hn_settlement;
SET LOCAL search_path TO hn_settlement, pg_catalog;

-- One revision per archived workbook. The revision order is inferred from the
-- workbook date range and kind; it is not a platform receipt timestamp.
CREATE TABLE IF NOT EXISTS archive_files (
    revision integer PRIMARY KEY CHECK (revision > 0),
    sha256 text NOT NULL UNIQUE,
    kind text NOT NULL,
    archive_path text NOT NULL,
    primary_sheet text NOT NULL,
    dates jsonb NOT NULL,
    date_from date NOT NULL,
    date_to date NOT NULL,
    available_at timestamptz NOT NULL,
    availability_basis text NOT NULL,
    confirmation_status jsonb NOT NULL,
    quality jsonb NOT NULL,
    checks jsonb NOT NULL,
    row_count integer NOT NULL CHECK (row_count >= 0),
    alternate_paths jsonb NOT NULL DEFAULT '[]',
    imported_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS semantics_confirmations (
    confirmation_id text PRIMARY KEY,
    version text NOT NULL,
    status text NOT NULL CHECK (status IN ('APPLIED', 'SUPERSEDED')),
    confirmation_status text NOT NULL,
    imported_at timestamptz NOT NULL,
    unit text NOT NULL,
    measure_type text NOT NULL,
    interval_semantics text NOT NULL,
    time_zone_status text NOT NULL,
    availability_status text NOT NULL,
    statement text,
    details jsonb NOT NULL,
    supersedes text,
    superseded_by text
);

-- Meter-day versions. A later file that covers a reading day closes every
-- open row for that day, including meters missing from the new file.
CREATE TABLE IF NOT EXISTS meter_day_versions (
    reading_date date NOT NULL,
    user_code text NOT NULL,
    account text NOT NULL,
    meter text NOT NULL,
    first_revision integer NOT NULL REFERENCES archive_files(revision),
    next_revision integer REFERENCES archive_files(revision),
    status text NOT NULL,
    settlement_batch text,
    user_name text,
    meter_name text,
    daily_amount numeric,
    amounts numeric[] NOT NULL,
    source_file text NOT NULL,
    source_row integer NOT NULL,
    PRIMARY KEY (reading_date, user_code, account, meter, first_revision),
    CHECK (first_revision < next_revision),
    CHECK (array_ndims(amounts) = 1 AND array_lower(amounts, 1) = 1 AND cardinality(amounts) = 24)
);

CREATE INDEX IF NOT EXISTS meter_day_versions_open
    ON meter_day_versions (reading_date, user_code)
    WHERE next_revision IS NULL;
CREATE INDEX IF NOT EXISTS meter_day_versions_revision
    ON meter_day_versions (first_revision, next_revision);
CREATE INDEX IF NOT EXISTS meter_day_versions_user
    ON meter_day_versions (user_code, reading_date);

-- Each workbook replaces entire reading dates. Keep its coverage, including zero,
-- so a historical revision can find the most recent file for each date.
CREATE TABLE IF NOT EXISTS archive_day_coverage (
    revision integer NOT NULL REFERENCES archive_files(revision),
    reading_date date NOT NULL,
    covered_users integer NOT NULL CHECK (covered_users >= 0),
    PRIMARY KEY (revision, reading_date)
);

CREATE TABLE IF NOT EXISTS archive_import (
    singleton boolean PRIMARY KEY CHECK (singleton),
    fingerprint text NOT NULL,
    manifest jsonb NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now()
);
