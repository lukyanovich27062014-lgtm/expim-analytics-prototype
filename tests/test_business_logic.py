"""Тесты ключевой бизнес-логики. Запуск: python3 -m unittest -v

Ожидаемые числа посчитаны вручную по данным ТЗ:
  Товар А: партии 1×800 (01.12) и 3×1000 (03.12)
    Ozon 05.12, 2 шт → FIFO 800 + 1000 = 1800
    WB   06.12, 1 шт → 1000
    остаток 1 шт × 1000 = 1000
  Товар Б: партия 5×600; Ozon 07.12, 2 шт → 1200; остаток 3 × 600 = 1800
  Выручка 3000 + 1500 + 2400 = 6900; себестоимость 4000; расходы 550 + 300 + 440 = 1290
  Прибыль 1610; маржинальность 23,3 %; деньги в остатках 2800
"""
import unittest

from app import db
from app.fifo import Batch, Sale, allocate, available_qty, recalc_fifo
from app.integrations import import_events, parse_wb, SaleEvent
from app.reports import financial_report

R = 100  # рубль в копейках


def fresh():
    conn = db.connect(":memory:")
    db.ensure_ready(conn)
    return conn


class FifoTest(unittest.TestCase):
    def test_sale_spans_two_batches(self):
        allocs, remaining = allocate(
            [Batch(1, "2026-12-01", 1, 800), Batch(2, "2026-12-03", 3, 1000)],
            [Sale(10, "2026-12-05", 2)])
        self.assertEqual([(a.purchase_id, a.qty, a.unit_cost) for a in allocs], [(1, 1, 800), (2, 1, 1000)])
        self.assertEqual(remaining, {1: 0, 2: 2})

    def test_cannot_sell_from_future_batch(self):
        # Партия пришла позже продажи — списывать из неё нельзя, фиксируется нехватка
        allocs, _ = allocate([Batch(1, "2026-12-10", 5, 500)], [Sale(10, "2026-12-05", 1)])
        self.assertEqual([(a.purchase_id, a.qty) for a in allocs], [(None, 1)])

    def test_backdated_purchase_changes_cost(self):
        # Закупку «задним числом» поставили раньше: FIFO должен списать сначала её
        batches = [Batch(1, "2026-12-03", 3, 1000)]
        sales = [Sale(10, "2026-12-05", 1)]
        self.assertEqual(allocate(batches, sales)[0][0].unit_cost, 1000)
        batches.append(Batch(2, "2026-12-01", 1, 800))
        self.assertEqual(allocate(batches, sales)[0][0].unit_cost, 800)


class ReportTest(unittest.TestCase):
    def test_totals_match_manual_calculation(self):
        t = financial_report(fresh(), "2026-12-01", "2026-12-31")["total"]
        self.assertEqual(t["revenue"], 6900 * R)
        self.assertEqual(t["cogs"], 4000 * R)
        self.assertEqual(t["expenses"], 1290 * R)
        self.assertEqual(t["profit"], 1610 * R)
        self.assertEqual(t["margin"], 23.3)
        self.assertEqual(t["stock_value"], 2800 * R)

    def test_period_filter(self):
        # Только 05.12: одна продажа Ozon товара А
        t = financial_report(fresh(), "2026-12-05", "2026-12-05")["total"]
        self.assertEqual((t["revenue"], t["cogs"], t["expenses"]), (3000 * R, 1800 * R, 550 * R))

    def test_new_purchase_and_sale_recalculate(self):
        conn = fresh()
        conn.execute("INSERT INTO purchases (product_id, date, qty, unit_cost) VALUES (2, '2026-12-08', 2, 70000)")
        conn.execute("INSERT INTO sales (product_id, marketplace_id, date, qty, unit_price) VALUES (2, 2, '2026-12-09', 4, 120000)")
        recalc_fifo(conn)
        t = financial_report(conn, "2026-12-01", "2026-12-31")["total"]
        # Б: 4 шт по FIFO — из старой партии по 600 (её остаток 3 шт) + 1 из новой по 700 = 2500
        self.assertEqual(t["cogs"], (4000 + 2500) * R)
        # Остаток Б: 1 шт × 700; А: 1 × 1000
        self.assertEqual(t["stock_value"], (1000 + 700) * R)

    def test_available_qty_protects_later_sales(self):
        conn = fresh()
        # Товара А на 04.12 было 4 шт, но 05.12 и 06.12 уже продано 3 → задним числом можно продать только 1
        self.assertEqual(available_qty(conn, 1, "2026-12-04"), 1)


class IntegrationTest(unittest.TestCase):
    def test_reimport_is_idempotent_and_updates_changes(self):
        conn = fresh()
        payload = {"data": [{"srid": "WB-SRID-55501", "sale_dt": "2026-12-06", "nm_id": "77001", "quantity": 1,
                             "retail_price_withdisc_rub": 1500, "ppvz_sales_commission": 150,
                             "delivery_rub": 50, "advert_rub": 100}]}
        stats = import_events(conn, "wb", parse_wb(payload))
        self.assertEqual((stats["inserted"], stats["unchanged"]), (0, 1))
        # Площадка задним числом изменила комиссию
        payload["data"][0]["ppvz_sales_commission"] = 180
        stats = import_events(conn, "wb", parse_wb(payload))
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0], 3)
        t = financial_report(conn, "2026-12-01", "2026-12-31")["total"]
        self.assertEqual(t["expenses"], 1320 * R)

    def test_unknown_listing_is_reported_not_lost(self):
        conn = fresh()
        stats = import_events(conn, "wb", [SaleEvent("X1", "2026-12-06", "99999", 1, 100)])
        self.assertEqual(stats["unknown_listing"], ["99999"])


if __name__ == "__main__":
    unittest.main()
