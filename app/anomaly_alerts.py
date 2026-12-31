"""Proactive Telegram anomaly detection and deduplicated alert delivery."""

import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import psycopg

from app.documents.config import DocumentSettings
from app.documents.telegram import Telegram
from app.documents.telegram_cleanup import TelegramError
from app.low_markup_delivery import bot_id, connect
from app.operation_settings import settings_schema
from app.purchase_digest_delivery import _lock
from app.purchase_receipt_matching import PROCUREMENT_GROUP
from app.purchase_stock_capture import OBSERVED_SQL
from app.sync_references import SyncError
from app.web.coverage import ZONE
from app.web.purchase_prices import household_product_ids
from app.web.purchase_receipts_prepared import prepared_queries
from app.web.sync_policy import read_policy

log = logging.getLogger(__name__)
LOCK = "chaika:anomaly-alerts"


def primary_dashboard(db):
    return (
        os.environ.get("RESTCONTROL_RUNTIME_MODE") != "tenant"
        and getattr(db, "tenant_runtime", None) is None
        and settings_schema(db) == "chaika"
    )


def allowed_sections(db, actor, department_id):
    """Administration alone grants neither financial data nor whole-venue access."""
    row = db.execute(
        "SELECT u.sections,u.all_departments FROM chaika.web_users u WHERE u.id=%s AND u.active "
        "AND u.is_portal_admin AND NOT u.password_change_required "
        "AND u.warehouse_scope_mode='all' AND (u.all_departments OR EXISTS ("
        "SELECT 1 FROM chaika.web_department_access a WHERE a.user_id=u.id "
        "AND a.source_id='primary' AND a.department_id=%s))",
        (actor, department_id),
    ).fetchone()
    if not row:
        return set()
    sections = set(row["sections"])
    if not row["all_departments"]:
        # Repository.status only exposes the network schedule to unrestricted accounts.
        sections.discard("status")
    return sections


def required_sections(negative_stock, sync_failure):
    required = {"sales", "purchase-prices"}
    if negative_stock:
        required.add("balances")
    if sync_failure:
        required.add("status")
    return required


def active_venue(policy, department_id):
    return (
        department_id != PROCUREMENT_GROUP
        and str(department_id) not in policy.archived_departments
        and policy.permits([department_id])
    )


@dataclass(frozen=True)
class Anomaly:
    kind: str
    fingerprint: str
    title: str
    details: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class _VenueStores:
    store_ids: tuple[UUID, ...]
    unrestricted = False


def _venue_stores(db, department_id):
    # A nested restaurant has its own rules and destination, even when it shares
    # an organizational parent. Traverse folders, never another venue.
    rows = db.execute(
        """
        WITH RECURSIVE tree(id) AS (
            SELECT id FROM chaika.corporate_nodes
            WHERE source_id='primary' AND id=%s AND type='DEPARTMENT' AND id<>%s
            UNION
            SELECT n.id FROM chaika.corporate_nodes n JOIN tree t ON t.id=n.parent_id
            WHERE n.source_id='primary'
              AND n.type NOT IN ('DEPARTMENT','CENTRALSTORE','MANUFACTURE')
        )
        SELECT s.id FROM chaika.stores s JOIN tree t ON t.id=s.parent_id
        WHERE s.source_id='primary' AND s.present_in_latest ORDER BY s.id
        """,
        (department_id, PROCUREMENT_GROUP),
    ).fetchall()
    return _VenueStores(tuple(row["id"] for row in rows))


def _price_jumps(db, stores, business_date, threshold):
    if not stores.store_ids:
        return []
    # Published direct and matched legal-entity receipts only. On a stale
    # generation prepared_queries also rechecks every current line and route.
    spec = {
        "guard": (
            "NOT EXISTS (SELECT 1 FROM chaika.incoming_invoice_items item "
            "WHERE (item.source_id,item.document_id)=(t.source_id,t.id) "
            "AND item.present_in_latest AND NOT coalesce("
            "coalesce(item.store_id,t.default_store_id)=ANY(%s::uuid[]),false))"
        ),
        "params": [list(stores.store_ids)],
    }
    prepared = prepared_queries(db, stores, spec, household_product_ids(db), warehouse=True)
    if prepared is None:
        # No publication yet. Never fall back to unscoped network prices.
        return []
    source, args = prepared.lines
    start = datetime.combine(business_date, time.min, ZONE)
    end = start + timedelta(days=1)
    # Use first availability (including late postings) for the alert date.
    # Compare each lot against the immediately preceding weighted warehouse
    # price. Simultaneous invoices are peers, never each other's benchmark.
    return db.execute(
        f"""
        WITH lots AS MATERIALIZED (
            SELECT p.document_id,p.store_id,p.product_id,p.amount_unit_id AS unit_id,p.date,
                   sum(p.sum) AS value,sum(p.amount) AS quantity,
                   bool_and(p.amount IS NOT NULL AND p.amount>0 AND p.sum>=0) AS valid,
                   max({OBSERVED_SQL}) AS observed
            FROM ({source}) p
            JOIN chaika.incoming_invoices t ON t.source_id='primary' AND t.id=p.document_id
            LEFT JOIN chaika.purchase_digest_receipt_pairs pair
              ON (pair.source_id,pair.incoming_id)=(t.source_id,t.id)
            WHERE p.amount_unit_id IS NOT NULL AND p.date<%s AND t.status='PROCESSED'
              AND {OBSERVED_SQL}<%s
            GROUP BY p.document_id,p.store_id,p.product_id,p.amount_unit_id,p.date
        ), history AS (
            SELECT store_id,product_id,unit_id,date,
                   lag(CASE WHEN bool_and(valid) THEN sum(value)/nullif(sum(quantity),0) END)
                     OVER (PARTITION BY store_id,product_id,unit_id ORDER BY date)
                     AS previous_price
            FROM lots GROUP BY store_id,product_id,unit_id,date
        ), changes AS (
            SELECT l.*,h.previous_price,l.value/nullif(l.quantity,0) AS current_price
            FROM lots l JOIN history h USING(store_id,product_id,unit_id,date)
            WHERE l.valid AND l.observed>=%s AND h.previous_price>0
        )
        SELECT c.*, (c.current_price/c.previous_price-1)*100 AS percent,
               coalesce(p.name,'Товар') AS product,coalesce(u.name,'ед.') AS unit,
               coalesce(s.name,'Склад') AS store
        FROM changes c
        JOIN chaika.stores s ON s.source_id='primary' AND s.id=c.store_id
        LEFT JOIN chaika.products p ON p.source_id='primary' AND p.id=c.product_id
        LEFT JOIN chaika.measure_units u ON u.source_id='primary' AND u.id=c.unit_id
        WHERE (c.current_price/c.previous_price-1)*100 >= %s
        ORDER BY percent DESC,c.store_id,c.product_id,c.unit_id,c.document_id LIMIT 5
        """,
        [*args, end.date().isoformat(), end, start, threshold],
    ).fetchall()


def _negative_stock(db, stores):
    if not stores.store_ids:
        return []
    return db.execute(
        """
        WITH latest AS (
            SELECT last_snapshot_id,covered_store_ids FROM chaika.store_balance_reports
            WHERE source_id='primary' ORDER BY accounting_timestamp DESC LIMIT 1
        )
        SELECT i.store_id,i.product_id,coalesce(s.name,'Склад') AS store,
               coalesce(p.name,'Товар') AS product,sum(i.amount) AS amount
        FROM latest r JOIN chaika.store_balance_items i ON i.snapshot_id=r.last_snapshot_id
        JOIN chaika.stores s ON s.source_id='primary' AND s.id=i.store_id
        LEFT JOIN chaika.products p ON p.source_id='primary' AND p.id=i.product_id
        WHERE i.store_id=ANY(%s::uuid[])
          AND (r.covered_store_ids IS NULL OR i.store_id=ANY(r.covered_store_ids))
        GROUP BY i.store_id,i.product_id,s.name,p.name
        HAVING sum(i.amount)<0 AND bool_and(i.origin_snapshot_id IS NULL)
        ORDER BY amount,i.store_id,i.product_id LIMIT 5
        """,
        (list(stores.store_ids),),
    ).fetchall()


def detect_department_anomalies(
    db,
    department_id,
    department_name: str,
    *,
    business_date: date,
    price_jump_percent: Decimal,
    discount_percent_max: Decimal,
    return_sum_max: Decimal,
    negative_stock_enabled: bool,
    sync_failure_enabled: bool,
) -> list[Anomaly]:
    if not primary_dashboard(db):
        raise SyncError("anomaly_alerts_primary_only")
    anomalies: list[Anomaly] = []

    # 1. Sales anomalies (high discount % or high return sum) on business_date
    sales_row = db.execute(
        "SELECT SUM(x.revenue) FILTER (WHERE r.kind='daily') AS revenue, "
        "COALESCE(SUM(x.discount) FILTER (WHERE r.kind='discounts'), "
        "SUM(x.discount) FILTER (WHERE r.kind='daily')) AS discount, "
        "COALESCE(SUM(x.return_sum) FILTER (WHERE r.kind='returns'), "
        "SUM(x.return_sum) FILTER (WHERE r.kind='daily')) AS return_sum "
        "FROM chaika.sales_report_days d "
        "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
        "JOIN chaika.sales_reports r ON r.set_id=s.id "
        "JOIN chaika.sales_report_rows x ON x.report_id=r.id "
        "WHERE d.source_id='primary' AND d.business_date=%s "
        "AND r.kind IN ('daily','discounts','returns') AND x.department_id=%s "
        "AND x.origin_report_id IS NULL",
        (business_date, department_id),
    ).fetchone()
    if sales_row:
        revenue = Decimal(sales_row["revenue"] or 0)
        discount = Decimal(sales_row["discount"] or 0)
        return_sum = abs(Decimal(sales_row["return_sum"] or 0))
        gross = revenue + discount
        discount_pct = (discount / gross * Decimal(100)) if gross > 0 else Decimal(0)
        issues = []
        if sales_row["revenue"] is not None and gross > 0 and discount_pct >= discount_percent_max:
            issues.append(f"скидки {discount_pct:.1f}% ({discount:,.0f} ₽)")
        if return_sum_max > 0 and return_sum >= return_sum_max:
            issues.append(f"возвраты {return_sum:,.0f} ₽")
        if issues:
            text = (
                f"⚠️ Аномалия продаж · {department_name} ({business_date:%d.%m.%Y})\n"
                + "\n".join(f"• {item}" for item in issues)
            )
            anomalies.append(
                Anomaly(
                    kind="sales_anomaly",
                    fingerprint=_digest(f"sales:{business_date}:{issues}"),
                    title="Аномалия продаж",
                    details=text,
                )
            )

    stores = _venue_stores(db, department_id)
    price_rows = _price_jumps(db, stores, business_date, price_jump_percent)
    if price_rows:
        lines = [
            f"• {r['product']} ({r['store']}): +{Decimal(r['percent']):.1f}% "
            f"({Decimal(r['previous_price']):,.1f} → "
            f"{Decimal(r['current_price']):,.1f} ₽/{r['unit']})"
            for r in price_rows
        ]
        fp = _digest(
            "price:"
            + "|".join(
                f"{r['store_id']}:{r['document_id']}:{r['product_id']}:{r['unit_id']}"
                for r in price_rows
            )
        )
        anomalies.append(
            Anomaly(
                kind="price_jump",
                fingerprint=fp,
                title="Скачок закупочных цен",
                details=(
                    f"📈 Рост закупочных цен ≥ {price_jump_percent:g}% · {department_name} "
                    f"({business_date:%d.%m.%Y})\n"
                    + "\n".join(lines)
                ),
            )
        )

    # 3. Negative stock balances for stores belonging to this department
    if negative_stock_enabled and (neg := _negative_stock(db, stores)):
        lines = [
            f"• {r['product']} ({r['store']}): {Decimal(r['amount']):,.2f}" for r in neg
        ]
        # The snapshot UUID changes every hour even if the shortage is unchanged.
        fp = _digest(
            "neg:" + "|".join(sorted(f"{r['store_id']}:{r['product_id']}" for r in neg))
        )
        anomalies.append(
            Anomaly(
                kind="negative_stock",
                fingerprint=fp,
                title="Отрицательные остатки",
                details=f"📦 Отрицательные остатки · {department_name}\n" + "\n".join(lines),
            )
        )

    # 4. Failed scheduled sync jobs
    if sync_failure_enabled:
        from app.scheduler import JOBS

        labels = {j.key: j.label for j in JOBS if j.key != "anomaly_alerts"}
        failed = db.execute(
            "SELECT DISTINCT ON (job) job, status FROM chaika.scheduled_sync_runs "
            "WHERE job=ANY(%s::text[]) ORDER BY job, slot DESC",
            (list(labels),),
        ).fetchall()
        broken = [r for r in failed if r["status"] == "failed"]
        if broken:
            # Never forward error strings or per-job payloads to a venue chat.
            lines = [f"• {labels[r['job']]}" for r in broken[:6]]
            fp = _digest("sync:" + "|".join(r["job"] for r in broken))
            anomalies.append(
                Anomaly(
                    kind="sync_failure",
                    fingerprint=fp,
                    title="Сбой синхронизации iiko",
                    details="🚨 Сбой фоновой синхронизации iiko\n" + "\n".join(lines),
                )
            )

    return anomalies


def _can_deliver(db, rule):
    return required_sections(
        rule["negative_stock_enabled"], rule["sync_failure_enabled"]
    ) <= allowed_sections(db, rule["updated_by"], rule["department_id"])


def _current(db, rule):
    identifier = rule["department_id"]
    return (
        db.execute(
            "SELECT 1 FROM chaika.anomaly_alert_rules r JOIN chaika.corporate_nodes n "
            "ON n.source_id='primary' AND n.id=r.department_id AND n.type='DEPARTMENT' "
            "WHERE r.department_id=%s AND r.enabled AND r.revision=%s "
            "AND r.chat_id=%s AND r.bot_id=%s AND r.updated_by=%s",
            (identifier, rule["revision"], rule["chat_id"], rule["bot_id"], rule["updated_by"]),
        ).fetchone()
        and active_venue(read_policy(db), identifier)
        and _can_deliver(db, rule)
    )


def _send(db, bot, rule, item, alert_date):
    # The worker owns an autocommit connection. Commit the claim before HTTP.
    key = alert_date, rule["department_id"], item.kind, item.fingerprint
    claimed = db.execute(
        "INSERT INTO chaika.anomaly_alert_deliveries "
        "(alert_date,department_id,alert_kind,fingerprint,chat_id,bot_id,state) "
        "VALUES(%s,%s,%s,%s,%s,%s,'sending') "
        "ON CONFLICT DO NOTHING RETURNING alert_kind",
        (*key, rule["chat_id"], rule["bot_id"]),
    ).fetchone()
    if not claimed:
        return None
    state, msg_id, err = "unknown", None, "telegram_invalid_response"
    try:
        res = bot.call(
            "sendMessage",
            chat_id=rule["chat_id"],
            text=item.details[:4000],
            link_preview_options={"is_disabled": True},
        )
        chat = res.get("chat") if isinstance(res, dict) else None
        if (
            isinstance(chat, dict)
            and type(chat.get("id")) is int
            and chat["id"] == rule["chat_id"]
            and type(res.get("message_id")) is int
            and 0 < res["message_id"] < 2**63
        ):
            state, msg_id, err = "sent", res["message_id"], None
    except TelegramError as exc:
        if exc.code == 429:
            state, err = "failed", "telegram_rate_limited"
        elif 400 <= exc.code < 500 and exc.description:
            state, err = "failed", "telegram_rejected"
        else:
            err = "telegram_uncertain"
    except Exception:
        # A timeout can follow acceptance. No automatic replay of this claim.
        err = "telegram_uncertain"
    db.execute(
        "UPDATE chaika.anomaly_alert_deliveries SET state=%s,message_id=%s,error_code=%s,"
        "updated_at=now() WHERE alert_date=%s AND department_id=%s AND alert_kind=%s "
        "AND fingerprint=%s AND state='sending' AND chat_id=%s AND bot_id=%s",
        (state, msg_id, err, *key, rule["chat_id"], rule["bot_id"]),
    )
    return state


def _process(db, bot, rule, alert_date, stop):
    identifier = rule["department_id"]
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL statement_timeout='15s'")
        if not _can_deliver(db, rule):
            raise SyncError("anomaly_alerts_access_revoked")
        items = detect_department_anomalies(
            db,
            identifier,
            rule["name"],
            business_date=alert_date - timedelta(days=1),
            price_jump_percent=rule["price_jump_percent"],
            discount_percent_max=rule["discount_percent_max"],
            return_sum_max=rule["return_sum_max"],
            negative_stock_enabled=rule["negative_stock_enabled"],
            sync_failure_enabled=rule["sync_failure_enabled"],
        )
    sent = 0
    for item in items:
        if stop.is_set():
            raise SyncError("anomaly_alerts_interrupted")
        # A settings edit either wins before this check or waits for the receipt.
        with _lock(db, f"{LOCK}:{identifier}") as acquired:
            if not acquired or not _current(db, rule):
                break
            state = _send(db, bot, rule, item, alert_date)
            if state == "sent":
                sent += 1
            elif state is not None:
                raise SyncError("anomaly_alerts_delivery_incomplete")
    return sent


def run_anomaly_alerts(settings, stop, *, now: datetime | None = None) -> int:
    if os.environ.get("RESTCONTROL_RUNTIME_MODE") == "tenant":
        return 0
    alert_date = (now or datetime.now(ZONE)).astimezone(ZONE).date()
    with connect(settings) as db, _lock(db, LOCK) as acquired:
        if not acquired or not primary_dashboard(db):
            return 0
        db.execute(
            "UPDATE chaika.anomaly_alert_deliveries SET state='unknown',"
            "error_code='interrupted',updated_at=now() WHERE state='sending'"
        )
        policy = read_policy(db)
        rules = db.execute(
            "SELECT r.*,n.name FROM chaika.anomaly_alert_rules r JOIN chaika.corporate_nodes n "
            "ON n.id=r.department_id AND n.source_id='primary' AND n.type='DEPARTMENT' "
            "WHERE r.enabled ORDER BY r.department_id"
        ).fetchall()
        targets = [r for r in rules if active_venue(policy, r["department_id"])]
        if not targets:
            return 0
        config = DocumentSettings()
        token = config.bot_token.get_secret_value()
        if not token:
            raise SyncError("anomaly_alerts_bot_not_configured")
        identity = bot_id(token)
        bot = Telegram(
            token,
            transport=httpx.HTTPTransport(local_address=config.telegram_local_address)
            if config.telegram_local_address
            else None,
        )
        sent_count, failed = 0, False
        try:
            for rule in targets:
                if stop.is_set():
                    raise SyncError("anomaly_alerts_interrupted")
                if rule["bot_id"] != identity:
                    failed = True
                    continue
                try:
                    sent_count += _process(db, bot, rule, alert_date, stop)
                except (psycopg.Error, SyncError, ValueError, ArithmeticError) as exc:
                    if stop.is_set():
                        raise SyncError("anomaly_alerts_interrupted") from None
                    log.warning("Anomaly calculation or delivery failed: %s", type(exc).__name__)
                    failed = True
        finally:
            bot.close()
        if failed:
            raise SyncError("anomaly_alerts_delivery_incomplete")
        return sent_count
