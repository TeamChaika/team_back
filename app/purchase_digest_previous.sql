-- headers is already cut off by first visibility (including both legs of a
-- purchase through a legal entity). The warehouse's actual receipt date,
-- never the source invoice's date or the time of import, orders its costs.
wanted AS (
    SELECT DISTINCT store_id,pid,uid FROM candidates WHERE reason IS NULL AND good
), local_prices AS (
    SELECT w.store_id,w.pid,w.uid,h.stamp,
           count(DISTINCT h.doc) AS documents,
           bool_and(i.amount IS NOT NULL AND i.amount>0 AND i.sum IS NOT NULL AND i.sum>=0) AS valid,
           sum(i.amount) AS quantity,sum(i.sum) AS value,max(h.observed) AS observed
    FROM wanted w
    JOIN {schema}.incoming_invoice_items i ON i.source_id='primary'
        AND i.product_id=w.pid AND i.amount_unit_id=w.uid AND i.present_in_latest
    JOIN {schema}.incoming_invoices t ON (t.source_id,t.id)=(i.source_id,i.document_id)
        AND coalesce(i.store_id,t.default_store_id)=w.store_id
    JOIN headers h ON h.doc=t.id AND h.reason IS NULL
    WHERE coalesce(i.details->>'is_additional_expense','false')<>'true'
    GROUP BY w.store_id,w.pid,w.uid,h.stamp
), prior_prices AS (
    -- Invoices with identical timestamps are peers. Each gets the same
    -- strictly earlier benchmark; no artificial ordering by document ID.
    SELECT store_id,pid,uid,stamp,
           lag(CASE WHEN valid THEN quantity END) OVER seq AS prev_qty,
           lag(CASE WHEN valid THEN value END) OVER seq AS prev_cost,
           lag(stamp) OVER seq AS prev_date,lag(documents) OVER seq AS prev_count,
           max(observed) OVER seq AS observed_through
    FROM local_prices
    WINDOW seq AS (PARTITION BY store_id,pid,uid ORDER BY stamp
                   ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
), compared AS (
    SELECT c.*,p.prev_qty,p.prev_cost,p.prev_date,coalesce(p.prev_count,0) AS prev_count,
           greatest(p.observed_through,c.observed) AT TIME ZONE 'Europe/Moscow' AS stock_required_at
    FROM candidates c LEFT JOIN prior_prices p USING (store_id,pid,uid,stamp)
)
