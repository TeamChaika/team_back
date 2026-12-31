"""Posted corrections only. Values in kopecks, quantities in thousandths of the source unit."""

import re
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby

from app.services.stock_inventory import months
from app.services.stock_ledger import inventory_line, number

KITCHEN, BAR = "Кухня", "Бар"
SPECIAL = {
    "терияки": KITCHEN,
    "хангри выпечка": KITCHEN,
    "двор склад в елена": BAR,
    "плов маркет": BAR,
}


def department(name):
    key = " ".join(name.casefold().split())
    if re.search("посуд|хоз|упаков", key):
        return None
    if key in SPECIAL:
        return SPECIAL[key]
    if re.search(r"\bкухн", key):
        return KITCHEN
    if re.search(r"\bбар\b", key):
        return BAR
    return None


def cents(v):
    return int((number(v) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def runs(period, seen):
    streak = current = 0
    for month in period:
        current = current + 1 if month in seen else 0
        streak = max(streak, current)
    return streak, current


def _item(key, entries, period, names):
    product, unit = key
    name, code = names.get(product, ("Товар вне справочника", ""))
    entries.sort(key=lambda e: (e["day"], e["doc"], e["store"]))
    down = [e for e in entries if e["qty"] > 0]
    up = [e for e in entries if e["qty"] < 0]
    dq, dv = sum(e["qty"] for e in down), sum(e["value"] for e in down)
    sq, sv = -sum(e["qty"] for e in up), -sum(e["value"] for e in up)
    q, v = dq - sq, dv - sv
    loss = v if q > 0 and v > 0 else 0
    seen = sorted({e["day"][:7] for e in down})
    streak, recent = runs(period, seen)
    return dict(
        id=product,
        name=name,
        code=code or "",
        unit=unit,
        dq=dq,
        dv=dv,
        sq=sq,
        sv=sv,
        q=q,
        v=v,
        loss=loss,
        matched=min(dv, sv),
        residual=max(v, 0) - loss,
        count=len(seen),
        months=seen,
        streak=streak,
        recent=recent,
        lines=entries,
    )


def totals(items):
    result = {k: sum(t[k] for t in items) for k in ("dv", "sv", "loss", "matched", "residual")}
    regular = [t for t in items if t["count"] >= 3]
    result.update(
        products=len(items),
        repeated=len(regular),
        remaining=sum(bool(t["loss"]) for t in regular),
        regular=sum(t["loss"] for t in regular),
    )
    return result


# Additional checks for known catalogue transitions. Require the same unit,
# opposite period balances and simultaneous opposite corrections as for name matches.
CROSS_CHECK = {
    frozenset(pair)
    for pair in (
        ("87447", "95229"),
        ("92259", "89792"),
        ("149057", "146427"),
        ("96508", "87525"),
        ("91487", "91756"),
        ("90168", "86787"),
        ("97607", "84801"),
    )
}
STOP_WORDS = set(
    "напиток вино шампанское игристое пиво красное белое сухое водка сыр фрукты соус".split()
)


def tokens(item):
    return {
        word
        for word in re.findall("[а-яa-z]{3,}", item["name"].casefold().replace("ё", "е"))
        if word not in STOP_WORDS
    }


def coincidences(items):
    # Index eligible surpluses by actual document and unit, never by month alone.
    index = defaultdict(set)
    words = [tokens(t) for t in items]
    found = []

    def key(t, e):
        return e["store_id"], e["day"], e["doc"], t["unit"]

    for i, t in enumerate(items):
        if t["q"] < 0 and t["v"] < 0:
            for e in t["lines"]:
                if e["qty"] < 0 and e["doc"]:
                    index[key(t, e)].add(i)
    for i, t in enumerate(items):
        if not t["loss"]:
            continue
        hits = defaultdict(set)
        for e in t["lines"]:
            if e["qty"] > 0 and e["doc"]:
                for j in index.get(key(t, e), ()):
                    hits[j].add((e["day"], e["doc"], e["store"]))
        for j, docs in hits.items():
            b = items[j]
            code_pair = frozenset((t["code"], b["code"])) in CROSS_CHECK
            similar = abs(t["q"] + b["q"]) * 4 <= max(t["q"], -b["q"])
            if code_pair or (words[i] & words[j] and (similar or len(docs) >= 2)):
                found.append(
                    dict(
                        a=i,
                        b=j,
                        docs=sorted(docs),
                        reason="Сверить карточки" if code_pair else "Похожие названия",
                    )
                )
    return sorted(found, key=lambda p: (-items[p["a"]]["loss"], -len(p["docs"]), p["b"]))


def _build_group(meta, items, period, active):
    items.sort(key=lambda t: (-t["loss"], -t["count"], -t["dv"], t["name"], t["id"]))
    calendar = {
        m: dict(month=m, dv=0, sv=0, regular=0, documents=set(), lack=set()) for m in period
    }
    for t in items:
        for e in t["lines"]:
            row = calendar[e["day"][:7]]
            row["documents"].add((e["day"], e["doc"], e["store"]))
            if e["qty"] > 0:
                row["lack"].add((t["id"], t["unit"]))
                row["dv"] += e["value"]
                if t["count"] >= 3:
                    row["regular"] += e["value"]
            else:
                row["sv"] -= e["value"]
    last = max((i for i, m in enumerate(period) if calendar[m]["documents"]), default=-1)
    for t in items:
        t["recent"] = runs(period[: last + 1], t["months"])[1]
    for row in calendar.values():
        row["documents"] = sorted(row["documents"])
        row["lack"] = len(row["lack"])
    return dict(
        venue=meta["venue"],
        venue_id=meta["venue_id"],
        side=meta["side"],
        stores=sorted(active),
        docs=sum(len(d["documents"]) for d in calendar.values()),
        months=list(calendar.values()),
        items=items,
        pairs=coincidences(items),
        **totals(items),
    )


def calculate(start, end, stores, report, names, excluded):
    records = defaultdict(lambda: defaultdict(list))
    active = defaultdict(set)
    meta = {}
    period = [str(m)[:7] for m in months(start, end)]
    for raw in report["rows"]:
        store = stores[raw["store"]]
        day = date.fromisoformat(raw["day"])
        if not start <= day <= end:
            raise ValueError("Invalid date")
        if raw["product"] in excluded:
            continue
        line = inventory_line(raw)
        q = -int(line["qty"] * 1000)
        if not q:
            continue
        value = -cents(line["value"])
        if q * value < 0:
            raise ValueError("Inconsistent sign")
        key = (store["venue_id"], store["side"])
        meta[key] = store
        active[key].add(raw["store"])
        line.update(store_id=raw["store"], store=store["name"], qty=q, value=value)
        records[key][raw["product"], raw["unit"]].append(line)
    groups = []
    for key, rows in records.items():
        items = [_item(k, entries, period, names) for k, entries in rows.items()]
        groups.append(_build_group(meta[key], items, period, active[key]))
    groups.sort(key=lambda g: (g["venue"], g["side"]))
    return dict(
        start=str(start),
        end=str(end),
        oldest=report["oldest"],
        latest=report["latest"],
        stores=list(stores.values()),
        groups=groups,
        totals=totals([t for g in groups for t in g["items"]]),
    )


def overview(report):
    return {
        **report,
        "groups": [
            {**g, "items": [{k: v for k, v in t.items() if k != "lines"} for t in g["items"]]}
            for g in report["groups"]
        ],
    }


def merged_months(groups):
    series = sorted((r for g in groups for r in g["months"]), key=lambda r: r["month"])
    for month, rows in groupby(series, key=lambda r: r["month"]):
        data = list(rows)
        yield dict(
            month=month,
            docs=sum(len(r["documents"]) for r in data),
            dv=sum(r["dv"] for r in data),
            sv=sum(r["sv"] for r in data),
        )
