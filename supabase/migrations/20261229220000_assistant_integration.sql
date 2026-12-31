-- Primary Dashboard only. The dedicated Fernet key is kept outside PostgreSQL.
CREATE TABLE chaika.assistant_integration (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    revision integer NOT NULL CHECK (revision > 0),
    encrypted_config bytea NOT NULL CHECK (octet_length(encrypted_config) BETWEEN 1 AND 8192),
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by uuid NOT NULL
);
ALTER TABLE chaika.assistant_integration ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON chaika.assistant_integration FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON chaika.assistant_integration TO chaika_backend;
CREATE POLICY backend_access ON chaika.assistant_integration TO chaika_backend
    USING (true) WITH CHECK (true);
