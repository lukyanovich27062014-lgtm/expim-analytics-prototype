"""HTTP-сервер прототипа: JSON API + статический интерфейс. Только стандартная библиотека Python."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import db
from .fifo import available_qty, recalc_fifo
from .integrations import sync_from_mocks
from .reports import detail, financial_report

STATIC = Path(__file__).resolve().parent.parent / "static"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LOCK = threading.Lock()  # SQLite + один процесс: сериализуем записи
METRICS = {"profit", "revenue", "cogs", "expenses", "margin", "stock", "commission", "logistics", "ads"}


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _int(value, name, minimum=0):
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ApiError(f"Поле «{name}» должно быть целым числом")
    if v < minimum:
        raise ApiError(f"Поле «{name}» должно быть не меньше {minimum}")
    return v


def _money(value, name):
    try:
        v = round(float(str(value).replace(",", ".").replace(" ", "")) * 100)
    except (TypeError, ValueError):
        raise ApiError(f"Поле «{name}» должно быть числом")
    if v < 0:
        raise ApiError(f"Поле «{name}» не может быть отрицательным")
    return v


def _date(value, name="Дата"):
    if not value or not DATE_RE.match(str(value)):
        raise ApiError(f"Поле «{name}» должно быть датой ГГГГ-ММ-ДД")
    return value


def make_handler(conn):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # тихий режим
            pass

        def _send(self, status, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _period(self, q):
            date_from = q.get("from", ["0000-01-01"])[0] or "0000-01-01"
            date_to = q.get("to", ["9999-12-31"])[0] or "9999-12-31"
            return date_from, date_to

        def do_GET(self):
            url = urlparse(self.path)
            q = parse_qs(url.query)
            try:
                if url.path in ("/", "/index.html"):
                    return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                if url.path == "/api/report":
                    return self._send(200, financial_report(conn, *self._period(q)))
                if url.path == "/api/detail":
                    metric = q.get("metric", ["profit"])[0]
                    if metric not in METRICS:
                        raise ApiError("Неизвестный показатель")
                    product = q.get("product", [""])[0]
                    mp = q.get("marketplace", [""])[0]
                    product = _int(product, "Товар") if product not in ("", "0") else None
                    mp = _int(mp, "Площадка") if mp not in ("", "0") else None
                    return self._send(200, detail(conn, metric, *self._period(q), product, mp))
                if url.path == "/api/refs":
                    return self._send(200, {
                        "products": [dict(r) for r in conn.execute("SELECT id, sku, name FROM products ORDER BY name")],
                        "marketplaces": [dict(r) for r in conn.execute("SELECT id, code, name FROM marketplaces ORDER BY name")],
                    })
                if url.path == "/api/purchases":
                    df, dt = self._period(q)
                    return self._send(200, [dict(r) for r in conn.execute(
                        "SELECT pu.id, pu.date, p.name AS product, pu.qty, pu.unit_cost, pu.qty * pu.unit_cost AS total "
                        "FROM purchases pu JOIN products p ON p.id = pu.product_id "
                        "WHERE pu.date BETWEEN ? AND ? ORDER BY pu.date DESC, pu.id DESC", (df, dt))])
                if url.path == "/api/sales":
                    df, dt = self._period(q)
                    return self._send(200, detail(conn, "revenue", df, dt)["sales"])
                if url.path == "/api/imports":
                    return self._send(200, [dict(r) for r in conn.execute(
                        "SELECT l.*, m.name AS marketplace FROM import_log l JOIN marketplaces m ON m.id = l.marketplace_id "
                        "ORDER BY l.id DESC LIMIT 20")])
                return self._send(404, {"error": "Не найдено"})
            except ApiError as e:
                return self._send(e.status, {"error": str(e)})
            except Exception:
                return self._send(500, {"error": "Внутренняя ошибка сервера"})

        def _same_origin(self):
            """Защита от CSRF: запись принимаем только JSON-запросом с нашей же страницы.

            Чужой сайт не может отправить application/json без CORS-предзапроса, а Origin,
            если браузер его прислал, обязан совпадать с адресом сервера.
            """
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return False
            origin = self.headers.get("Origin")
            return origin is None or urlparse(origin).netloc == self.headers.get("Host")

        def do_POST(self):
            url = urlparse(self.path)
            if not self._same_origin():
                return self._send(403, {"error": "Запрос отклонён: нужен JSON с той же страницы"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "Некорректный JSON"})
            try:
                with LOCK:
                    if url.path == "/api/purchases":
                        product_id = _int(body.get("product_id"), "Товар", 1)
                        cur = conn.execute(
                            "INSERT INTO purchases (product_id, date, qty, unit_cost) VALUES (?, ?, ?, ?)",
                            (product_id, _date(body.get("date")), _int(body.get("qty"), "Количество", 1),
                             _money(body.get("unit_cost"), "Цена закупки")))
                        conn.commit()
                        recalc_fifo(conn)
                        return self._send(201, {"id": cur.lastrowid})
                    if url.path == "/api/sales":
                        product_id = _int(body.get("product_id"), "Товар", 1)
                        mp_id = _int(body.get("marketplace_id"), "Площадка", 1)
                        date = _date(body.get("date"))
                        qty = _int(body.get("qty"), "Количество", 1)
                        avail = available_qty(conn, product_id, date)
                        if qty > avail:
                            raise ApiError(f"Недостаточно остатка на {date}: доступно {avail} шт.")
                        cur = conn.execute(
                            "INSERT INTO sales (product_id, marketplace_id, date, qty, unit_price, source) "
                            "VALUES (?, ?, ?, ?, ?, 'manual')",
                            (product_id, mp_id, date, qty, _money(body.get("unit_price"), "Цена продажи")))
                        sale_id = cur.lastrowid
                        for t in ("commission", "logistics", "ads"):
                            if body.get(t) not in (None, "", 0, "0"):
                                conn.execute(
                                    "INSERT INTO expenses (sale_id, product_id, marketplace_id, date, type, amount) "
                                    "VALUES (?, ?, ?, ?, ?, ?)",
                                    (sale_id, product_id, mp_id, date, t, _money(body[t], t)))
                        conn.commit()
                        recalc_fifo(conn)
                        return self._send(201, {"id": sale_id})
                    if url.path == "/api/sync":
                        return self._send(200, sync_from_mocks(conn))
                    if url.path == "/api/reset":
                        db.reset(conn)
                        return self._send(200, {"ok": True})
                return self._send(404, {"error": "Не найдено"})
            except ApiError as e:
                conn.rollback()
                return self._send(e.status, {"error": str(e)})
            except Exception:
                conn.rollback()
                return self._send(500, {"error": "Внутренняя ошибка сервера"})

    return Handler


def main(host="127.0.0.1", port=8000, db_path=db.DEFAULT_DB):
    conn = db.connect(db_path)
    db.ensure_ready(conn)
    server = ThreadingHTTPServer((host, port), make_handler(conn))
    print(f"EXPIM аналитика: http://{host}:{port}  (Ctrl+C — остановить)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
