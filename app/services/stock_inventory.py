"""Collector-local, replace-only monthly mirror of posted iiko inventory corrections."""

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.services.stock_ledger import CORRECTION, DAY, ZONE, Transactions, posting, transactions

log = logging.getLogger(__name__)


def month_end(day):
    return (day.replace(day=28) + 4 * DAY).replace(day=1) - DAY


def months(first, last):
    current = first.replace(day=1)
    while current <= last:
        yield current
        current = month_end(current) + DAY


class InventoryCache:
    def __init__(self, auth, folder: Path):
        self.auth, self.folder = auth, folder
        self.lock = asyncio.Lock()

    def path(self, first):
        return self.folder / f"{first:%Y-%m}.json"

    def snapshot(self, first, now):
        try:
            path = self.path(first)
            if path.stat().st_size > 48 * 1024 * 1024:
                return None
            data = json.loads(path.read_bytes())
            age = (now - datetime.fromisoformat(data["checked"])).total_seconds()
            if (
                data["through"] == str(min(now.date(), month_end(first)))
                and 0 <= age < (3600 if first == now.date().replace(day=1) else 86400)
                and isinstance(data["rows"], list)
            ):
                return data
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def replace(self, first, data):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with NamedTemporaryFile(dir=self.folder, delete=False, mode="w", encoding="utf-8") as file:
            tmp = Path(file.name)
            try:
                json.dump(data, file, default=str, ensure_ascii=False, separators=(",", ":"))
                file.close()
                os.replace(tmp, self.path(first))
            finally:
                tmp.unlink(missing_ok=True)

    async def month(self, first):
        async with self.lock:
            now = datetime.now(ZONE)
            data = await asyncio.to_thread(self.snapshot, first, now)
            if data is not None:
                return data
            last = min(now.date(), month_end(first))
            raw = await transactions(self.auth, Transactions(first, last))
            rows = []
            for row in raw:
                if row["TransactionType"] != CORRECTION:
                    raise ValueError("Wrong transaction type")
                # Counter-accounts with no item are not warehouse postings.
                if row.get("Product.Id") and row.get("Account.Id"):
                    rows.append(posting(row, first, last))
            data = dict(checked=now.isoformat(), through=str(last), rows=rows)
            await asyncio.to_thread(self.replace, first, data)
            return data

    async def read(self, req):
        allowed = set(map(str, req.stores))
        rows = []
        times = []
        for first in months(req.start, req.end):
            data = await self.month(first)
            times.append(data["checked"])
            rows.extend(
                r
                for r in data["rows"]
                if r["store"] in allowed and str(req.start) <= r["day"] <= str(req.end)
            )
            if len(rows) > 120000:
                raise ValueError("Too many inventory entries")
        return {"rows": rows, "oldest": min(times), "latest": max(times)}

    async def refresh(self):
        # Warm the latest 13 calendar months. Each read yields the existing
        # primary session to other jobs before another month is considered.
        await asyncio.sleep(90)
        while True:
            first = datetime.now(ZONE).date().replace(day=1)
            for _ in range(13):
                if self.auth.status().state == "unknown":
                    break
                try:
                    await self.month(first)
                except Exception as exc:
                    log.warning(
                        "inventory mirror unavailable month=%s category=%s",
                        first,
                        type(exc).__name__,
                    )
                    break
                first = (first - DAY).replace(day=1)
                await asyncio.sleep(25)
            await asyncio.sleep(900)
