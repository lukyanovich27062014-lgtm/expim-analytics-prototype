"""Интеграция с площадками (в прототипе — имитация ответов API из data/mock_*.json).

Архитектура: у каждой площадки свой адаптер, который переводит «её» формат
в общий вид SaleEvent. Дальше всё одинаково: сопоставление карточки с нашим товаром,
идемпотентная запись (повторная загрузка не создаёт дублей, изменения — обновляют),
пересчёт FIFO, запись в журнал загрузок.
"""
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from .fifo import recalc_fifo

DATA = Path(__file__).resolve().parent.parent / "data"


def rub(value) -> int:
    """Рубли (как в API) → копейки (как в БД)."""
    return round(float(value) * 100)


@dataclass
class SaleEvent:
    external_id: str
    date: str
    listing_id: str            # ID карточки на площадке
    qty: int
    unit_price: int            # копейки
    expenses: dict = field(default_factory=dict)  # {'commission': коп., ...}


def parse_ozon(payload: dict) -> list[SaleEvent]:
    events = []
    for op in payload["result"]["operations"]:
        exp = {s["name"]: rub(-s["price"]) for s in op.get("services", [])}
        events.append(SaleEvent(op["posting_number"], op["operation_date"], op["offer_id"],
                                int(op["quantity"]), rub(op["price"]), exp))
    return events


def parse_wb(payload: dict) -> list[SaleEvent]:
    events = []
    for row in payload["data"]:
        exp = {"commission": rub(row["ppvz_sales_commission"]),
               "logistics": rub(row["delivery_rub"]),
               "ads": rub(row.get("advert_rub", 0))}
        events.append(SaleEvent(row["srid"], row["sale_dt"], str(row["nm_id"]),
                                int(row["quantity"]), rub(row["retail_price_withdisc_rub"]), exp))
    return events


ADAPTERS = {"ozon": parse_ozon, "wb": parse_wb}


def import_events(conn, marketplace: str, events: list[SaleEvent], payload_hash: str = "") -> dict:
    mp_id = conn.execute("SELECT id FROM marketplaces WHERE code = ?", (marketplace,)).fetchone()[0]
    stats = {"received": len(events), "inserted": 0, "updated": 0, "unchanged": 0, "unknown_listing": []}
    for ev in events:
        row = conn.execute(
            "SELECT product_id FROM marketplace_listings WHERE marketplace_id = ? AND external_id = ?",
            (mp_id, ev.listing_id)).fetchone()
        if row is None:
            # Карточка не сопоставлена с нашим товаром — не теряем, а показываем в отчёте загрузки
            stats["unknown_listing"].append(ev.listing_id)
            continue
        product_id = row[0]
        existing = conn.execute(
            "SELECT id, date, qty, unit_price, product_id FROM sales WHERE marketplace_id = ? AND external_id = ?",
            (mp_id, ev.external_id)).fetchone()
        if existing is None:
            cur = conn.execute(
                "INSERT INTO sales (product_id, marketplace_id, date, qty, unit_price, external_id, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (product_id, mp_id, ev.date, ev.qty, ev.unit_price, ev.external_id, f"{marketplace}_api"))
            sale_id = cur.lastrowid
            stats["inserted"] += 1
        else:
            sale_id = existing[0]
            old_exp = dict(conn.execute(
                "SELECT type, amount FROM expenses WHERE sale_id = ?", (sale_id,)).fetchall())
            if tuple(existing[1:]) == (ev.date, ev.qty, ev.unit_price, product_id) and old_exp == ev.expenses:
                stats["unchanged"] += 1
                continue
            # Площадка изменила операцию задним числом — обновляем и пересчитываем
            conn.execute("UPDATE sales SET date = ?, qty = ?, unit_price = ?, product_id = ?, "
                         "updated_at = datetime('now') WHERE id = ?",
                         (ev.date, ev.qty, ev.unit_price, product_id, sale_id))
            conn.execute("DELETE FROM expenses WHERE sale_id = ?", (sale_id,))
            stats["updated"] += 1
        conn.executemany(
            "INSERT INTO expenses (sale_id, product_id, marketplace_id, date, type, amount, external_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(sale_id, product_id, mp_id, ev.date, t, amount, ev.external_id)
             for t, amount in ev.expenses.items()])
    dates = [e.date for e in events] or [""]
    conn.execute(
        "INSERT INTO import_log (marketplace_id, period_from, period_to, received, inserted, updated, unchanged, payload_hash) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (mp_id, min(dates), max(dates), stats["received"], stats["inserted"], stats["updated"],
         stats["unchanged"], payload_hash))
    conn.commit()
    recalc_fifo(conn)
    return stats


def sync_from_mocks(conn) -> dict:
    """Имитация ночной синхронизации: читаем «ответы API» и загружаем их."""
    result = {}
    for code, parser in ADAPTERS.items():
        raw = (DATA / f"mock_{code}.json").read_bytes()
        payload = json.loads(raw)
        result[code] = import_events(conn, code, parser(payload), hashlib.sha256(raw).hexdigest()[:16])
    return result
