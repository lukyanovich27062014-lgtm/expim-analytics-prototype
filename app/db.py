"""Подключение к SQLite, создание схемы и начальные данные из тестового задания."""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "expim.db"


def connect(path: str | Path = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn) -> None:
    conn.executescript((Path(__file__).parent / "schema.sql").read_text(encoding="utf-8"))


def seed(conn) -> None:
    """Справочники + поступления из ТЗ, затем продажи и расходы через имитацию API площадок."""
    from .integrations import sync_from_mocks
    from .fifo import recalc_fifo

    data = json.loads((ROOT / "data" / "seed.json").read_text(encoding="utf-8"))
    conn.executemany("INSERT INTO products (sku, name) VALUES (?, ?)",
                     [(p["sku"], p["name"]) for p in data["products"]])
    conn.executemany("INSERT INTO marketplaces (code, name) VALUES (?, ?)",
                     [(m["code"], m["name"]) for m in data["marketplaces"]])
    for l in data["listings"]:
        conn.execute(
            "INSERT INTO marketplace_listings (product_id, marketplace_id, external_id) "
            "SELECT p.id, m.id, ? FROM products p, marketplaces m WHERE p.sku = ? AND m.code = ?",
            (l["external_id"], l["sku"], l["marketplace"]))
    for pur in data["purchases"]:
        conn.execute(
            "INSERT INTO purchases (product_id, date, qty, unit_cost) "
            "SELECT id, ?, ?, ? FROM products WHERE sku = ?",
            (pur["date"], pur["qty"], pur["unit_cost"] * 100, pur["sku"]))
    conn.commit()
    sync_from_mocks(conn)
    recalc_fifo(conn)


def reset(conn) -> None:
    tables = ["fifo_allocations", "expenses", "returns", "sales", "purchases",
              "marketplace_listings", "import_log", "marketplaces", "products"]
    for t in tables:
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.commit()
    init_schema(conn)
    seed(conn)


def ensure_ready(conn) -> None:
    init_schema(conn)
    if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        seed(conn)
