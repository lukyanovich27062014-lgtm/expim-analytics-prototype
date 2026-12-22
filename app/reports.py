"""Отчёты. Главный запрос — REPORT_SQL: финрезультат в разрезе «товар × площадка» за период."""

# SQL-запрос отчётности (требование ТЗ). Ключи строк берутся и из продаж, и из расходов,
# чтобы расходы без продаж в периоде (например, реклама) не потерялись.
REPORT_SQL = """
WITH s AS (
    SELECT s.id, s.product_id, s.marketplace_id, s.qty, s.qty * s.unit_price AS revenue
    FROM sales s
    WHERE s.date BETWEEN :date_from AND :date_to
),
cogs AS (
    SELECT s.product_id, s.marketplace_id,
           SUM(s.qty)                                   AS qty,
           SUM(s.revenue)                               AS revenue,
           COALESCE(SUM(f.cost), 0)                     AS cogs,
           COALESCE(SUM(f.short_qty), 0)                AS short_qty
    FROM s
    LEFT JOIN (
        SELECT sale_id,
               SUM(qty * unit_cost)                                   AS cost,
               SUM(CASE WHEN purchase_id IS NULL THEN qty ELSE 0 END) AS short_qty
        FROM fifo_allocations GROUP BY sale_id
    ) f ON f.sale_id = s.id
    GROUP BY s.product_id, s.marketplace_id
),
exp AS (
    SELECT product_id, marketplace_id,
           SUM(CASE WHEN type = 'commission' THEN amount ELSE 0 END) AS commission,
           SUM(CASE WHEN type = 'logistics'  THEN amount ELSE 0 END) AS logistics,
           SUM(CASE WHEN type = 'ads'        THEN amount ELSE 0 END) AS ads,
           SUM(CASE WHEN type NOT IN ('commission','logistics','ads') THEN amount ELSE 0 END) AS other,
           SUM(amount)                                               AS expenses
    FROM expenses
    WHERE date BETWEEN :date_from AND :date_to
    GROUP BY product_id, marketplace_id
),
keys AS (
    SELECT product_id, marketplace_id FROM cogs
    UNION
    SELECT product_id, marketplace_id FROM exp
)
SELECT p.id AS product_id, p.name AS product, m.id AS marketplace_id, m.name AS marketplace,
       COALESCE(c.qty, 0)        AS qty,
       COALESCE(c.revenue, 0)    AS revenue,
       COALESCE(c.cogs, 0)       AS cogs,
       COALESCE(e.commission, 0) AS commission,
       COALESCE(e.logistics, 0)  AS logistics,
       COALESCE(e.ads, 0)        AS ads,
       COALESCE(e.other, 0)      AS other,
       COALESCE(e.expenses, 0)   AS expenses,
       COALESCE(c.revenue, 0) - COALESCE(c.cogs, 0) - COALESCE(e.expenses, 0) AS profit,
       COALESCE(c.short_qty, 0)  AS short_qty
FROM keys k
JOIN products p     ON p.id = k.product_id
JOIN marketplaces m ON m.id = k.marketplace_id
LEFT JOIN cogs c ON c.product_id = k.product_id AND c.marketplace_id = k.marketplace_id
LEFT JOIN exp e  ON e.product_id = k.product_id AND e.marketplace_id = k.marketplace_id
ORDER BY p.name, m.name
"""

# Остатки на дату: по каждой партии — сколько из неё ещё не списано продажами до этой даты включительно
STOCK_SQL = """
SELECT pu.id AS purchase_id, p.id AS product_id, p.name AS product, pu.date, pu.qty, pu.unit_cost,
       pu.qty - COALESCE((
           SELECT SUM(f.qty) FROM fifo_allocations f JOIN sales s ON s.id = f.sale_id
           WHERE f.purchase_id = pu.id AND s.date <= :date_to
       ), 0) AS remaining
FROM purchases pu JOIN products p ON p.id = pu.product_id
WHERE pu.date <= :date_to
ORDER BY p.name, pu.date, pu.id
"""

FIELDS = ("qty", "revenue", "cogs", "commission", "logistics", "ads", "other", "expenses", "profit", "short_qty")


def _sum(rows, key=None):
    groups = {}
    for r in rows:
        k = r[key] if key else "total"
        g = groups.setdefault(k, {f: 0 for f in FIELDS} | ({key: k} if key else {}))
        for f in FIELDS:
            g[f] += r[f]
    for g in groups.values():
        g["margin"] = round(g["profit"] / g["revenue"] * 100, 1) if g["revenue"] else None
    return list(groups.values())


def financial_report(conn, date_from: str, date_to: str) -> dict:
    params = {"date_from": date_from, "date_to": date_to}
    rows = [dict(r) for r in conn.execute(REPORT_SQL, params)]
    for r in rows:
        r["margin"] = round(r["profit"] / r["revenue"] * 100, 1) if r["revenue"] else None
    stock = [dict(r) for r in conn.execute(STOCK_SQL, params)]
    stock_by_product = {}
    for b in stock:
        if b["remaining"] <= 0:
            continue
        g = stock_by_product.setdefault(b["product"], {"product": b["product"], "qty": 0, "value": 0})
        g["qty"] += b["remaining"]
        g["value"] += b["remaining"] * b["unit_cost"]
    total = _sum(rows)[0] if rows else {f: 0 for f in FIELDS} | {"margin": None}
    total["stock_value"] = sum(g["value"] for g in stock_by_product.values())
    total["stock_qty"] = sum(g["qty"] for g in stock_by_product.values())
    return {
        "period": params,
        "total": total,
        "rows": rows,
        "by_product": sorted(_sum(rows, "product"), key=lambda g: -g["profit"]),
        "by_marketplace": sorted(_sum(rows, "marketplace"), key=lambda g: -g["profit"]),
        "stock": list(stock_by_product.values()),
        "stock_batches": [b for b in stock if b["remaining"] > 0],
    }


def detail(conn, metric: str, date_from: str, date_to: str, product_id=None, marketplace_id=None) -> dict:
    """Расшифровка показателя: из каких операций он сложился."""
    cond, args = ["s.date BETWEEN ? AND ?"], [date_from, date_to]
    if product_id:
        cond.append("s.product_id = ?"); args.append(product_id)
    if marketplace_id:
        cond.append("s.marketplace_id = ?"); args.append(marketplace_id)
    where = " AND ".join(cond)
    out = {"metric": metric, "sales": [], "expenses": [], "batches": []}
    if metric in ("revenue", "cogs", "profit", "margin"):
        for s in conn.execute(
                f"SELECT s.id, s.date, p.name AS product, m.name AS marketplace, s.qty, s.unit_price, "
                f"s.qty * s.unit_price AS revenue, s.external_id, s.source FROM sales s "
                f"JOIN products p ON p.id = s.product_id JOIN marketplaces m ON m.id = s.marketplace_id "
                f"WHERE {where} ORDER BY s.date, s.id", args):
            s = dict(s)
            s["allocations"] = [dict(a) for a in conn.execute(
                "SELECT f.purchase_id, pu.date AS purchase_date, f.qty, f.unit_cost, f.qty * f.unit_cost AS cost "
                "FROM fifo_allocations f LEFT JOIN purchases pu ON pu.id = f.purchase_id "
                "WHERE f.sale_id = ? ORDER BY pu.date", (s["id"],))]
            s["cogs"] = sum(a["cost"] for a in s["allocations"])
            out["sales"].append(s)
    if metric in ("expenses", "profit", "margin", "commission", "logistics", "ads"):
        econd = where.replace("s.", "e.")
        eargs = list(args)
        if metric in ("commission", "logistics", "ads"):
            econd += " AND e.type = ?"; eargs.append(metric)
        out["expenses"] = [dict(e) for e in conn.execute(
            f"SELECT e.date, p.name AS product, m.name AS marketplace, e.type, e.amount, e.external_id "
            f"FROM expenses e JOIN products p ON p.id = e.product_id JOIN marketplaces m ON m.id = e.marketplace_id "
            f"WHERE {econd} ORDER BY e.date, e.type", eargs)]
    if metric == "stock":
        sargs = {"date_to": date_to}
        out["batches"] = [dict(b) for b in conn.execute(STOCK_SQL, sargs)
                          if b["remaining"] > 0 and (not product_id or b["product_id"] == int(product_id))]
    return out
