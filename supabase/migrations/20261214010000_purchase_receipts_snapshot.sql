-- Leave earlier generations intact. Their writer inserts the original columns
-- positionally, so only append nullable fields and never copy live headers here.
ALTER TABLE chaika.purchase_receipts_prepared_lines
    ADD COLUMN document_number text,
    ADD COLUMN last_seen_at timestamptz,
    ADD COLUMN origin_id uuid,
    ADD COLUMN outgoing_id uuid,
    ADD COLUMN route_signature bytea;
