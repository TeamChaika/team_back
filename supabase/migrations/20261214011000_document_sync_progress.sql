-- One checkpoint per date and export. Never contains document data or upstream messages.
CREATE TABLE chaika.document_sync_progress (
    job text NOT NULL CHECK (job IN ('documents', 'document_history')),
    document_date date NOT NULL,
    resource text NOT NULL CHECK (
        resource IN ('incoming_invoices', 'writeoffs', 'outgoing_invoices', 'transfers')
    ),
    slot timestamptz NOT NULL,
    error_code text,
    next_retry_at timestamptz,
    CHECK ((error_code IS NULL) = (next_retry_at IS NULL)),
    PRIMARY KEY (job, document_date, resource)
);
ALTER TABLE chaika.document_sync_progress ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON chaika.document_sync_progress FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON chaika.document_sync_progress TO chaika_backend;
CREATE POLICY backend_access ON chaika.document_sync_progress TO chaika_backend
    USING (true) WITH CHECK (true);
