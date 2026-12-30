-- Keep every acquisition in order. Upstream can legitimately revert to a
-- previously seen payload; that replay must become current without overwriting
-- the earlier receipt. Idempotency compares against the latest batch instead.
SET LOCAL search_path TO upstream_data, pg_catalog;
ALTER TABLE sync_batches DROP CONSTRAINT IF EXISTS sync_batches_dataset_content_sha256_key;
