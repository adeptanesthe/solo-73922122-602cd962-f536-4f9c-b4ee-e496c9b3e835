"""SQLite 连接与建表。

三张表：
- orders      ：合成委托（录入原单 + 拆并股参数 + 切换后的新限价）
- trades      ：入账成功的成交回报（同委托内成交号唯一）
- report_audit：每次回报提交的审计痕迹（含被退回的，不影响账面）

所有金额、价格、报价单位均为整数「分」，股数也是整数；
除法定价在 Python 内以整除完成，数据库不存浮点。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    side             TEXT    NOT NULL CHECK (side IN ('BUY', 'SELL')),
    original_qty     INTEGER NOT NULL CHECK (original_qty > 0),
    original_limit   INTEGER NOT NULL CHECK (original_limit > 0),
    old_shares       INTEGER NOT NULL CHECK (old_shares > 0),
    new_shares       INTEGER NOT NULL CHECK (new_shares > 0),
    next_tick        INTEGER NOT NULL CHECK (next_tick > 0),
    switched         INTEGER NOT NULL DEFAULT 0 CHECK (switched IN (0, 1)),
    adjusted_limit   INTEGER,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trades (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL REFERENCES orders(id),
    trade_no   TEXT    NOT NULL,
    day        INTEGER NOT NULL CHECK (day IN (0, 1)),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    price      INTEGER NOT NULL CHECK (price > 0),
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (order_id, trade_no)
);

CREATE TABLE IF NOT EXISTS report_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER,
    trade_no   TEXT,
    day        INTEGER,
    qty        INTEGER,
    price      INTEGER,
    status     TEXT    NOT NULL CHECK (status IN ('ACCEPTED', 'DUPLICATE', 'REJECTED')),
    reason     TEXT,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or config.DB_PATH
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    # WAL 让写事务与查询互不阻塞；外键强制开启
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: str | None = None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE 立即取写锁，保证成交回报校验+入账的原子性。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
