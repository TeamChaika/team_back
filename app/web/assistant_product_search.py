"""Resolve one item in authorized incoming invoices before doing any arithmetic."""

import re

from app.web.purchase_prices import ELIGIBLE, JOIN

# Stemming handles cases; adjective -> product nouns need a small explicit vocabulary.
_ALIASES = {
    "говяж": "говядина",
    "говядин": "говядина",
    "свин": "свинина",
    "курин": "курица",
    "куриц": "курица",
    "баран": "баранина",
    "картош": "картофель",
    "помидор": "томат",
    "моцарел": "моцарелла",
    "моццарел": "моцарелла",
}
_SEMI = re.compile(r"\b(?:п\s*[/\\.-]?\s*ф|полуфабрикат\w*)\b", re.I)


def words(text):
    text = _SEMI.sub(" полуфабрикат ", text.casefold().replace("ё", "е"))
    tokens = re.findall(r"[а-яa-z0-9]+", text)
    return [
        next((alias for stem, alias in _ALIASES.items() if token.startswith(stem)), token)
        for token in tokens
    ]


def product_choice(db, args, spec, product_id=None, store_id=None):
    """Only rank products which are present in an accessible, processed invoice."""
    query = " ".join(args.query.split())
    tokens = words(query)
    if not tokens and not product_id:
        return None, {"error": "Уточните товар или артикул."}
    # PostgreSQL tokenizes and stems singular/plural forms in both the query and catalog.
    # No user input is interpreted as tsquery syntax or as a SQL wildcard.
    text = " ".join(tokens)
    filters = [ELIGIBLE, "i.product_id=p.id", "(" + spec["guard"] + ")"]
    params = list(spec["params"])
    if store_id:
        filters.append("coalesce(i.store_id,t.default_store_id)=%s")
        params.append(store_id)
    match = """p.code=%s OR to_tsvector('russian',p.name) @@ plainto_tsquery('russian',%s)
                 OR to_tsvector('russian',p.name) @@ plainto_tsquery('russian',%s)"""
    values = [query, text, query]
    if product_id:
        if tokens:
            match = "p.id=%s AND (" + match + ")"
            values = [product_id, *values]
        else:
            match, values = "p.id=%s", [product_id]
    sql = f"""SELECT p.id,p.name,p.code FROM chaika.products p
            WHERE p.source_id='primary' AND ({match})
            AND EXISTS (SELECT 1 FROM {JOIN} WHERE {" AND ".join(filters)})
            ORDER BY (p.code=%s) DESC NULLS LAST,length(p.name),p.name,p.id LIMIT 41"""
    rows = db.execute(sql, [*values, *params, query]).fetchall()
    exact = [
        p
        for p in rows
        if query and query.casefold() in ((p["code"] or "").casefold(), p["name"].casefold())
    ]
    if exact:
        rows = exact
    elif "полуфабрикат" not in tokens and not product_id:
        rows = [p for p in rows if not _SEMI.search(p["name"])]
    if not rows:
        return None, {
            "error": "В доступных накладных товар не найден. Уточните название или артикул."
        }
    if len(rows) > 1:
        return None, {
            "error": "Уточните артикул. Товары с разными названиями не объединены.",
            "candidates": [{"name": r["name"], "code": r["code"]} for r in rows[:8]],
        }
    return rows[0], None
