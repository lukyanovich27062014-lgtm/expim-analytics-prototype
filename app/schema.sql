-- Схема БД прототипа управленческой аналитики EXPIM.
-- Ядро: товары → партии закупок → продажи → FIFO-распределение себестоимости → расходы.
-- Все суммы хранятся в копейках (INTEGER), чтобы не терять точность на округлениях.

PRAGMA foreign_keys = ON;

-- Справочник товаров (наш внутренний SKU — единый ключ для всех модулей)
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY,
    sku         TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL
);

-- Площадки продаж (Ozon, WB, в будущем — свой сайт, Яндекс Маркет и т.д.)
CREATE TABLE IF NOT EXISTS marketplaces (
    id          INTEGER PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,   -- 'ozon', 'wb'
    name        TEXT NOT NULL
);

-- Сопоставление нашего товара с карточкой на площадке: у одного товара разные ID на Ozon и WB
CREATE TABLE IF NOT EXISTS marketplace_listings (
    id              INTEGER PRIMARY KEY,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    external_id     TEXT NOT NULL,       -- offer_id / sku Ozon, nmID WB
    UNIQUE (marketplace_id, external_id)
);

-- Поступления: каждая закупка — отдельная партия со своей ценой (основа FIFO)
CREATE TABLE IF NOT EXISTS purchases (
    id          INTEGER PRIMARY KEY,
    product_id  INTEGER NOT NULL REFERENCES products(id),
    date        TEXT NOT NULL,           -- ISO 'YYYY-MM-DD'
    qty         INTEGER NOT NULL CHECK (qty > 0),
    unit_cost   INTEGER NOT NULL CHECK (unit_cost >= 0),  -- копейки
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Продажи. external_id + marketplace_id — ключ идемпотентности при повторной загрузке из API
CREATE TABLE IF NOT EXISTS sales (
    id              INTEGER PRIMARY KEY,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    date            TEXT NOT NULL,
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_price      INTEGER NOT NULL CHECK (unit_price >= 0),  -- копейки
    external_id     TEXT,                -- posting_number Ozon / srid WB; NULL для ручного ввода
    source          TEXT NOT NULL DEFAULT 'manual',  -- 'manual' | 'ozon_api' | 'wb_api'
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (marketplace_id, external_id)
);

-- Возвраты (в прототипе — только схема; в UI не реализованы)
CREATE TABLE IF NOT EXISTS returns (
    id          INTEGER PRIMARY KEY,
    sale_id     INTEGER NOT NULL REFERENCES sales(id),
    date        TEXT NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty > 0),
    external_id TEXT
);

-- Расходы. Привязаны к продаже (комиссия, логистика) или только к товару/площадке (реклама, хранение)
CREATE TABLE IF NOT EXISTS expenses (
    id              INTEGER PRIMARY KEY,
    sale_id         INTEGER REFERENCES sales(id),
    product_id      INTEGER NOT NULL REFERENCES products(id),
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    date            TEXT NOT NULL,
    type            TEXT NOT NULL CHECK (type IN ('commission','logistics','ads','storage','other')),
    amount          INTEGER NOT NULL,    -- копейки
    external_id     TEXT,
    UNIQUE (marketplace_id, type, external_id)
);

-- Результат расчёта FIFO: какая продажа из какой партии сколько штук списала и по какой цене.
-- Таблица целиком пересчитывается из purchases + sales, поэтому правки «задним числом» безопасны.
CREATE TABLE IF NOT EXISTS fifo_allocations (
    id          INTEGER PRIMARY KEY,
    sale_id     INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    purchase_id INTEGER REFERENCES purchases(id),  -- NULL = продано больше, чем было на остатке
    qty         INTEGER NOT NULL,
    unit_cost   INTEGER NOT NULL
);

-- Сырые ответы API площадок: журнал загрузок для аудита и повторной обработки
CREATE TABLE IF NOT EXISTS import_log (
    id              INTEGER PRIMARY KEY,
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    period_from     TEXT NOT NULL,
    period_to       TEXT NOT NULL,
    received        INTEGER NOT NULL,    -- сколько операций пришло
    inserted        INTEGER NOT NULL,
    updated         INTEGER NOT NULL,
    unchanged       INTEGER NOT NULL,
    payload_hash    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_sales_date ON sales(date);
CREATE INDEX IF NOT EXISTS idx_sales_product ON sales(product_id, date);
CREATE INDEX IF NOT EXISTS idx_purchases_product ON purchases(product_id, date);
CREATE INDEX IF NOT EXISTS idx_expenses_sale ON expenses(sale_id);
CREATE INDEX IF NOT EXISTS idx_fifo_sale ON fifo_allocations(sale_id);
