"""Расчёт себестоимости продаж методом FIFO.

Чистая функция `allocate` не зависит от БД — её удобно тестировать.
`recalc_fifo` полностью пересобирает таблицу fifo_allocations из purchases + sales:
если площадка задним числом поправила продажу или добавили старую закупку,
пересчёт всегда даёт корректный результат, а не «латает» старый.
"""
from dataclasses import dataclass


@dataclass
class Batch:
    id: int
    date: str
    qty: int
    unit_cost: int  # копейки


@dataclass
class Sale:
    id: int
    date: str
    qty: int


@dataclass
class Allocation:
    sale_id: int
    purchase_id: int | None  # None — продано больше, чем было на остатке
    qty: int
    unit_cost: int


def allocate(batches: list[Batch], sales: list[Sale]) -> tuple[list[Allocation], dict[int, int]]:
    """Списывает продажи с партий по FIFO.

    Партии и продажи сортируются по (дата, id). Продажа может списываться только
    с партий, поступивших не позже даты продажи. Возвращает распределения и
    остатки по партиям {purchase_id: оставшееся количество}.
    """
    batches = sorted(batches, key=lambda b: (b.date, b.id))
    sales = sorted(sales, key=lambda s: (s.date, s.id))
    remaining = {b.id: b.qty for b in batches}
    result: list[Allocation] = []
    for sale in sales:
        need = sale.qty
        for b in batches:
            if need == 0:
                break
            if b.date > sale.date or remaining[b.id] == 0:
                continue
            take = min(need, remaining[b.id])
            remaining[b.id] -= take
            need -= take
            result.append(Allocation(sale.id, b.id, take, b.unit_cost))
        if need > 0:
            # Нехватка остатка: фиксируем явно, себестоимость 0 — в интерфейсе это видно как ошибка данных
            result.append(Allocation(sale.id, None, need, 0))
    return result, remaining


def recalc_fifo(conn) -> int:
    """Пересчитывает FIFO по всем товарам. Возвращает число продаж с нехваткой остатка."""
    conn.execute("DELETE FROM fifo_allocations")
    shortages = 0
    for (product_id,) in conn.execute("SELECT id FROM products").fetchall():
        batches = [Batch(*r) for r in conn.execute(
            "SELECT id, date, qty, unit_cost FROM purchases WHERE product_id = ?", (product_id,))]
        sales = [Sale(*r) for r in conn.execute(
            "SELECT id, date, qty FROM sales WHERE product_id = ?", (product_id,))]
        allocations, _ = allocate(batches, sales)
        conn.executemany(
            "INSERT INTO fifo_allocations (sale_id, purchase_id, qty, unit_cost) VALUES (?, ?, ?, ?)",
            [(a.sale_id, a.purchase_id, a.qty, a.unit_cost) for a in allocations])
        shortages += len({a.sale_id for a in allocations if a.purchase_id is None})
    conn.commit()
    return shortages


def available_qty(conn, product_id: int, date: str) -> int:
    """Сколько штук товара можно продать на дату, не сломав уже учтённые продажи.

    Проверяем пробным расчётом: добавляем гипотетическую продажу и смотрим,
    появляется ли нехватка у неё или у любой более поздней продажи.
    """
    batches = [Batch(*r) for r in conn.execute(
        "SELECT id, date, qty, unit_cost FROM purchases WHERE product_id = ?", (product_id,))]
    sales = [Sale(*r) for r in conn.execute(
        "SELECT id, date, qty FROM sales WHERE product_id = ?", (product_id,))]
    base, _ = allocate(batches, sales)
    already_short = {a.sale_id for a in base if a.purchase_id is None}
    total_in = sum(b.qty for b in batches if b.date <= date)
    lo, hi = 0, total_in
    while lo < hi:  # бинарный поиск максимального количества без новых нехваток
        mid = (lo + hi + 1) // 2
        allocs, _ = allocate(batches, sales + [Sale(10**12, date, mid)])
        if {a.sale_id for a in allocs if a.purchase_id is None} - already_short:
            hi = mid - 1
        else:
            lo = mid
    return lo
