"""Proactive Telegram anomaly detection and deduplicated alert delivery."""

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import httpx
import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.documents.config import DocumentSettings
from app.documents.telegram import Telegram
from app.documents.telegram_cleanup import TelegramError
from app.low_markup_delivery import bot_id, table
from app.operation_settings import load_settings, settings_schema
from app.sync_references import SyncError
from app.web.coverage import ZONE


@dataclass(frozen=True)
class Anomaly:
    kind: str
    fingerprint: str
    title: str
    details: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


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
    anomalies: list[Anomaly] = []

    # 1. Sales anomalies (high discount % or high return sum) on business_date
    sales_row = db.execute(
        "SELECT COALESCE(SUM(x.revenue), 0) AS revenue, "
        "COALESCE(SUM(x.discount), 0) AS discount, "
        "COALESCE(SUM(x.return_sum), 0) AS return_sum "
        "FROM chaika.sales_report_days d "
        "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
        "JOIN chaika.sales_reports r ON r.set_id=s.id "
        "JOIN chaika.sales_report_rows x ON x.report_id=r.id "
        "WHERE d.source_id='primary' AND d.business_date=%s "
        "AND r.kind='daily' AND x.department_id=%s",
        (business_date, department_id),
    ).fetchone()
    if sales_row:
        revenue = Decimal(sales_row["revenue"] or 0)
        discount = Decimal(sales_row["discount"] or 0)
        return_sum = Decimal(sales_row["return_sum"] or 0)
        gross = revenue + discount
        discount_pct = (discount / gross * Decimal(100)) if gross > 0 else Decimal(0)
        issues = []
        if gross > 0 and discount_pct >= price_to_dec(discount_percent_max):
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

    # 2. Sharp purchase price jumps in prepared purchase_prices cache (if populated)
    try:
        price_rows = db.execute(
            "SELECT product, unit, percent, current_price, previous_price "
            "FROM chaika.purchase_prices_prepared "
            "WHERE department_id=%s AND percent IS NOT NULL AND percent >= %s "
            "ORDER BY percent DESC LIMIT 5",
            (department_id, price_jump_percent),
        ).fetchall()
    except psycopg.Error:
        price_rows = []
    if price_rows:
        lines = [
            f"• {r['product']}: +{Decimal(r['percent']):.1f}% "
            f"({Decimal(r['previous_price']):,.1f} → "
            f"{Decimal(r['current_price']):,.1f} ₽/{r['unit']})"
            for r in price_rows
        ]
        fp = _digest("price:" + "|".join(f"{r['product']}:{r['percent']}" for r in price_rows))
        anomalies.append(
            Anomaly(
                kind="price_jump",
                fingerprint=fp,
                title="Скачок закупочных цен",
                details=(
                    f"📈 Рост закупочных цен ≥ {price_jump_percent:.0f}% · {department_name}\n"
                    + "\n".join(lines)
                ),
            )
        )

    # 3. Negative stock balances for stores belonging to this department
    if negative_stock_enabled:
        latest = db.execute(
            "SELECT id, accounting_timestamp FROM chaika.store_balance_reports "
            "WHERE source_id='primary' ORDER BY accounting_timestamp DESC LIMIT 1"
        ).fetchone()
        if latest:
            neg = db.execute(
                "SELECT COALESCE(s.name, r.store_id::text) AS store, "
                "COALESCE(p.name, r.product_id::text) AS product, r.amount "
                "FROM chaika.store_balance_rows r "
                "JOIN chaika.stores s ON s.source_id='primary' AND s.id=r.store_id "
                "LEFT JOIN chaika.products p ON p.source_id='primary' AND p.id=r.product_id "
                "WHERE r.report_id=%s AND s.parent_id=%s AND r.amount < 0 "
                "ORDER BY r.amount ASC LIMIT 5",
                (latest["id"], department_id),
            ).fetchall()
            if neg:
                lines = [
                    f"• {r['product']} ({r['store']}): {Decimal(r['amount']):,.2f}"
                    for r in neg
                ]
                fp = _digest(f"neg:{latest['id']}:" + "|".join(r["product"] for r in neg))
                anomalies.append(
                    Anomaly(
                        kind="negative_stock",
                        fingerprint=fp,
                        title="Отрицательные остатки",
                        details=(
                            f"📦 Отрицательные остатки · {department_name}\n" + "\n".join(lines)
                        ),
                    )
                )

    # 4. Failed scheduled sync jobs
    if sync_failure_enabled:
        failed = db.execute(
            "SELECT DISTINCT ON (job) job, slot, status, error_code "
            "FROM chaika.scheduled_sync_runs ORDER BY job, slot DESC"
        ).fetchall()
        broken = [r for r in failed if r["status"] == "failed"]
        if broken:
            lines = [f"• {r['job']} ({r['error_code'] or 'ошибка'})" for r in broken[:6]]
            fp = _digest("sync:" + "|".join(f"{r['job']}:{r['slot']}" for r in broken))
            anomalies.append(
                Anomaly(
                    kind="sync_failure",
                    fingerprint=fp,
                    title="Сбой синхронизации iiko",
                    details="🚨 Сбой фоновой синхронизации iiko\n" + "\n".join(lines),
                )
            )

    return anomalies


def price_to_dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def run_anomaly_alerts(settings, stop, *, now: datetime | None = None) -> int:
    now = now or datetime.now(ZONE)
    alert_date = now.date()
    yesterday = alert_date - timedelta(days=1)
    sent_count = 0
    with psycopg.connect(
        settings.database_url.get_secret_value(),
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=10,
    ) as db:
        lock = settings_schema(db) + ":anomaly-alerts"
        acquired = db.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired", (lock,)
        ).fetchone()["acquired"]
        if not acquired:
            return 0
        try:
            selection = load_settings(db)["sync"]
            rules = db.execute(
                sql.SQL(
                    "SELECT r.*, n.name FROM {} r JOIN {} n "
                    "ON n.id=r.department_id AND n.source_id='primary' "
                    "WHERE r.enabled ORDER BY r.department_id"
                ).format(table(db, "anomaly_alert_rules"), table(db, "corporate_nodes"))
            ).fetchall()
            active_rules = [
                r
                for r in rules
                if selection["mode"] == "all"
                or str(r["department_id"]) in selection["department_ids"]
            ]
            if not active_rules:
                return 0
            doc_settings = DocumentSettings()
            token = doc_settings.bot_token.get_secret_value()
            if not token:
                return 0
            identity = bot_id(token)
            ledger = table(db, "anomaly_alert_deliveries")
            bot = Telegram(
                token,
                transport=httpx.HTTPTransport(local_address=doc_settings.telegram_local_address)
                if doc_settings.telegram_local_address
                else None,
            )
            try:
                for rule in active_rules:
                    if stop.is_set():
                        raise SyncError("anomaly_alerts_interrupted")
                    if rule["bot_id"] != identity:
                        continue
                    items = detect_department_anomalies(
                        db,
                        rule["department_id"],
                        rule["name"],
                        business_date=yesterday,
                        price_jump_percent=Decimal(rule["price_jump_percent"]),
                        discount_percent_max=Decimal(rule["discount_percent_max"]),
                        return_sum_max=Decimal(rule["return_sum_max"]),
                        negative_stock_enabled=bool(rule["negative_stock_enabled"]),
                        sync_failure_enabled=bool(rule["sync_failure_enabled"]),
                    )
                    for item in items:
                        if stop.is_set():
                            raise SyncError("anomaly_alerts_interrupted")
                        inserted = db.execute(
                            sql.SQL(
                                "INSERT INTO {} "
                                "(alert_date,department_id,alert_kind,fingerprint,chat_id,"
                                "bot_id,state) VALUES(%s,%s,%s,%s,%s,%s,'sending') "
                                "ON CONFLICT DO NOTHING RETURNING alert_kind"
                            ).format(ledger),
                            (
                                alert_date,
                                rule["department_id"],
                                item.kind,
                                item.fingerprint,
                                rule["chat_id"],
                                identity,
                            ),
                        ).fetchone()
                        if not inserted:
                            continue
                        state, msg_id, err = "sent", None, None
                        try:
                            res = bot.call(
                                "sendMessage",
                                chat_id=rule["chat_id"],
                                text=item.details[:4000],
                            )
                            if isinstance(res, dict) and isinstance(res.get("message_id"), int):
                                msg_id = res["message_id"]
                            else:
                                state, err = "unknown", "telegram_invalid_response"
                        except TelegramError as exc:
                            state = "failed" if exc.code == 429 else "unknown"
                            err = "telegram_rate_limited" if exc.code == 429 else "telegram_error"
                        except Exception:
                            state, err = "unknown", "telegram_uncertain"
                        db.execute(
                            sql.SQL(
                                "UPDATE {} SET state=%s,message_id=%s,error_code=%s,"
                                "updated_at=now() WHERE alert_date=%s AND department_id=%s "
                                "AND alert_kind=%s AND fingerprint=%s"
                            ).format(ledger),
                            (
                                state,
                                msg_id,
                                err,
                                alert_date,
                                rule["department_id"],
                                item.kind,
                                item.fingerprint,
                            ),
                        )
                        if state == "sent":
                            sent_count += 1
            finally:
                bot.close()
        finally:
            db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (lock,))
    return sent_count
