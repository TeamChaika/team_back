-- Configurable proactive Telegram anomaly alerts and deduplicated delivery log.
CREATE TABLE chaika.anomaly_alert_rules (
    department_id uuid PRIMARY KEY,
    chat_id bigint NOT NULL CHECK(chat_id < 0),
    chat_title text NOT NULL,
    bot_id text NOT NULL CHECK(bot_id ~ '^[1-9][0-9]{0,19}$'),
    enabled boolean NOT NULL DEFAULT false,
    price_jump_percent numeric(6, 2) NOT NULL DEFAULT 15
        CHECK(price_jump_percent BETWEEN 1 AND 500),
    discount_percent_max numeric(5, 2) NOT NULL DEFAULT 10
        CHECK(discount_percent_max BETWEEN 1 AND 100),
    return_sum_max numeric(14, 2) NOT NULL DEFAULT 5000
        CHECK(return_sum_max >= 0),
    negative_stock_enabled boolean NOT NULL DEFAULT true,
    sync_failure_enabled boolean NOT NULL DEFAULT true,
    revision integer NOT NULL DEFAULT 1 CHECK(revision > 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by uuid NOT NULL
);

CREATE TABLE chaika.anomaly_alert_deliveries (
    alert_date date NOT NULL,
    department_id uuid NOT NULL,
    alert_kind text NOT NULL
        CHECK(alert_kind IN ('price_jump', 'sales_anomaly', 'negative_stock', 'sync_failure')),
    fingerprint text NOT NULL,
    chat_id bigint NOT NULL CHECK(chat_id < 0),
    bot_id text NOT NULL,
    state text NOT NULL CHECK(state IN ('sending', 'sent', 'unknown', 'failed')),
    message_id bigint,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(alert_date, department_id, alert_kind, fingerprint)
);
CREATE INDEX anomaly_deliveries_dept_idx
    ON chaika.anomaly_alert_deliveries(department_id, alert_date DESC);

ALTER TABLE chaika.anomaly_alert_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE chaika.anomaly_alert_deliveries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON chaika.anomaly_alert_rules, chaika.anomaly_alert_deliveries
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON chaika.anomaly_alert_rules, chaika.anomaly_alert_deliveries
    TO chaika_backend;
CREATE POLICY backend_access ON chaika.anomaly_alert_rules TO chaika_backend
    USING(true) WITH CHECK(true);
CREATE POLICY backend_access ON chaika.anomaly_alert_deliveries TO chaika_backend
    USING(true) WITH CHECK(true);
