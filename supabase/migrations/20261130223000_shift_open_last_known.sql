-- One last-known open-order aggregate per configured cash register.
CREATE TABLE chaika.shift_open_last_known (
    source text PRIMARY KEY CHECK (
        source IN ('Italiaof2', 'POS5', 'POS-W10', 'POS-TERIYAKI', 'POS-PANORAMA')
    ),
    department_id uuid NOT NULL,
    observed_at timestamptz NOT NULL CHECK (isfinite(observed_at)),
    order_count integer NOT NULL CHECK (order_count >= 0),
    total double precision CHECK (
        total NOT IN ('-Infinity'::double precision, 'Infinity'::double precision, 'NaN'::double precision)
    )
);

ALTER TABLE chaika.shift_open_last_known ENABLE ROW LEVEL SECURITY;
ALTER TABLE chaika.shift_open_last_known FORCE ROW LEVEL SECURITY;
REVOKE ALL ON chaika.shift_open_last_known FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON chaika.shift_open_last_known TO chaika_backend;
GRANT UPDATE (department_id, observed_at, order_count, total)
    ON chaika.shift_open_last_known TO chaika_backend;
CREATE POLICY backend_access ON chaika.shift_open_last_known
    TO chaika_backend USING (true) WITH CHECK (true);
