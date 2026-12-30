-- Monthly restaurant revenue, food cost and average check targets.
CREATE TABLE chaika.monthly_plans (
    department_id uuid NOT NULL,
    month date NOT NULL CHECK(month = date_trunc('month', month)::date),
    revenue_target numeric(14, 2) CHECK(revenue_target IS NULL OR revenue_target >= 0),
    food_cost_pct_target numeric(5, 2)
        CHECK(food_cost_pct_target IS NULL OR food_cost_pct_target BETWEEN 0 AND 100),
    avg_check_target numeric(12, 2) CHECK(avg_check_target IS NULL OR avg_check_target >= 0),
    updated_by uuid NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(department_id, month)
);
CREATE INDEX monthly_plans_month_idx ON chaika.monthly_plans(month, department_id);

ALTER TABLE chaika.monthly_plans ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON chaika.monthly_plans FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON chaika.monthly_plans TO chaika_backend;
CREATE POLICY backend_access ON chaika.monthly_plans TO chaika_backend
    USING(true) WITH CHECK(true);
