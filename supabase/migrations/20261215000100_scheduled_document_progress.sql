-- No document data. Entries by ISO date and export are null for success, or
-- contain a fixed failure code and the UTC time of the next permitted read.
ALTER TABLE chaika.scheduled_sync_runs ADD COLUMN document_progress jsonb;
