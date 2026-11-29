"""拆并股隔夜挂单演练的核心业务规则（纯整数运算）。

规则速览（价格/报价单位均为整数分）：
  比例 ratio = new_shares / old_shares
  次日额度   = floor((原股数 - 旧日已成交) * new_shares / old_shares)
  新限价原值 = floor(原限价 * new_shares / old_shares)
  买单取档   = floor(新限价原值 / tick) * tick   （向下取档）
  卖单取档   = ceil (新限价原值 / tick) * tick   （向上取档）
  可续挂     = 新限价 >= 一个报价档（至少一档）
  续挂量     = 次日额度 - 次日已成交
"""
from __future__ import annotations

import sqlite3

from . import db
from .schemas import OrderCreate, OrderView, SwitchAck, TradeAck, TradeReport


class RuleError(Exception):
    """业务规则退回（HTTP 层映射为 422），账面不变。"""


class ConflictError(Exception):
    """同成交号但内容变更（HTTP 层映射为 409），账面不变。"""


class NotFoundError(Exception):
    """委托不存在（HTTP 层映射为 404）。"""


# ---------- 纯函数：换算规则，便于单测直接验证 ----------

def next_day_quota(order: sqlite3.Row, old_filled: int) -> int:
    """原股数扣旧日成交，乘比例后向下取整。"""
    remaining_old = order["original_qty"] - old_filled
    if remaining_old < 0:
        # 正常路径下旧日成交已被超额校验拦住，这里只是防御
        raise RuleError("旧日成交已超过原单股数，无法换算次日额度")
    return (remaining_old * order["new_shares"]) // order["old_shares"]


def adjusted_price(order: sqlite3.Row) -> tuple[int, str]:
    """返回 (取档后的新限价, 取整方向)。买向下、卖向上。"""
    raw = (order["original_limit"] * order["new_shares"]) // order["old_shares"]
    tick = order["next_tick"]
    if order["side"] == "BUY":
        return (raw // tick) * tick, "floor"
    # ceil(raw / tick) * tick，纯整数写法避免浮点
    return ((raw + tick - 1) // tick) * tick, "ceil"


# ---------- 汇总查询 ----------

def _filled_sum(conn: sqlite3.Connection, order_id: int, day: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) AS s FROM trades WHERE order_id = ? AND day = ?",
        (order_id, day),
    ).fetchone()
    return int(row["s"])


def _order_or_404(conn: sqlite3.Connection, order_id: int) -> sqlite3.Row:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise NotFoundError(f"委托 {order_id} 不存在")
    return order


def _audit_insert(
    conn: sqlite3.Connection,
    order_id: int | None,
    rep: TradeReport,
    status: str,
    reason: str | None,
) -> None:
    conn.execute(
        "INSERT INTO report_audit(order_id, trade_no, day, qty, price, status, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (order_id, rep.trade_no, rep.day, rep.qty, rep.price, status, reason),
    )


def _audit_persist(
    order_id: int | None,
    rep: TradeReport,
    status: str,
    reason: str | None,
) -> None:
    """业务事务回滚后补记审计（此时写锁已释放），保证退回也留痕。"""
    audit_conn = db.connect()
    try:
        _audit_insert(audit_conn, order_id, rep, status, reason)
        audit_conn.commit()
    finally:
        audit_conn.close()


# ---------- 委托 ----------

def create_order(conn: sqlite3.Connection, payload: OrderCreate) -> int:
    cur = conn.execute(
        "INSERT INTO orders(side, original_qty, original_limit, old_shares,"
        " new_shares, next_tick) VALUES (?, ?, ?, ?, ?, ?)",
        (
            payload.side,
            payload.original_qty,
            payload.original_limit,
            payload.old_shares,
            payload.new_shares,
            payload.next_tick,
        ),
    )
    return int(cur.lastrowid)


def get_order_view(conn: sqlite3.Connection, order_id: int) -> OrderView:
    order = _order_or_404(conn, order_id)
    old_filled = _filled_sum(conn, order_id, 0)
    new_filled = _filled_sum(conn, order_id, 1)

    quota = listable = listed = adjusted = None
    if order["switched"] == 1:
        quota = next_day_quota(order, old_filled)
        adjusted = order["adjusted_limit"]
        listable = adjusted >= order["next_tick"]
        listed = max(quota - new_filled, 0) if listable else None

    return OrderView(
        id=order["id"],
        side=order["side"],
        original_qty=order["original_qty"],
        original_limit=order["original_limit"],
        old_shares=order["old_shares"],
        new_shares=order["new_shares"],
        next_tick=order["next_tick"],
        switched=bool(order["switched"]),
        adjusted_limit=adjusted,
        old_filled=old_filled,
        new_filled=new_filled,
        next_day_quota=quota,
        listable=listable,
        listed_qty=listed,
    )


def list_orders(conn: sqlite3.Connection) -> list[OrderView]:
    ids = [r["id"] for r in conn.execute("SELECT id FROM orders ORDER BY id")]
    return [get_order_view(conn, oid) for oid in ids]


# ---------- 切换：整批同时切到新价和新量 ----------

def switch(conn: sqlite3.Connection, order_id: int) -> SwitchAck:
    with db.transaction(conn):
        order = _order_or_404(conn, order_id)
        if order["switched"] == 1:
            raise RuleError("该委托已完成拆并股切换，不能重复切换")
        old_filled = _filled_sum(conn, order_id, 0)
        quota = next_day_quota(order, old_filled)
        new_price, direction = adjusted_price(order)
        listable = new_price >= order["next_tick"]
        conn.execute(
            "UPDATE orders SET switched = 1, adjusted_limit = ? WHERE id = ?",
            (new_price, order_id),
        )
        note = (
            "可续挂" if listable else "换算后新限价不足一个报价档，次日不可续挂"
        )
        return SwitchAck(
            order_id=order_id,
            switched=True,
            adjusted_limit=new_price,
            listable=listable,
            next_day_quota=quota,
            rounding=direction,  # type: ignore[arg-type]
            note=note,
        )


# ---------- 成交回报入账 ----------

class _Reject(Exception):
    """内部信号：触发回滚，并在回滚后补记一条 REJECTED 审计。"""

    def __init__(self, http_exc: Exception, reason: str):
        super().__init__(reason)
        self.http_exc = http_exc
        self.reason = reason


def report_trade(conn: sqlite3.Connection, order_id: int, rep: TradeReport) -> TradeAck:
    try:
        with db.transaction(conn):
            order = _order_or_404(conn, order_id)

            existing = conn.execute(
                "SELECT * FROM trades WHERE order_id = ? AND trade_no = ?",
                (order_id, rep.trade_no),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["day"] == rep.day
                    and existing["qty"] == rep.qty
                    and existing["price"] == rep.price
                )
                if not same:
                    raise _Reject(
                        ConflictError(
                            f"成交号 {rep.trade_no} 已存在但 day/qty/price 与本次不一致，"
                            "退回且账面不变"
                        ),
                        f"成交号 {rep.trade_no} 已存在且内容不同，拒绝改写",
                    )
                # 同号同内容：幂等，只入账一次
                _audit_insert(conn, order_id, rep, "DUPLICATE", "同号同内容重复回报，忽略")
                return TradeAck(
                    status="DUPLICATE",
                    reason="同号同内容只入账一次",
                    trade_no=rep.trade_no,
                    day=rep.day,
                    qty=rep.qty,
                    price=rep.price,
                )

            if rep.day == 0:
                # 旧日成交：不能超过原单股数（切换前后都允许补报）
                old_filled = _filled_sum(conn, order_id, 0)
                if old_filled + rep.qty > order["original_qty"]:
                    raise _Reject(
                        RuleError(
                            f"旧日成交超额：{old_filled}+{rep.qty} 超过原单股数 "
                            f"{order['original_qty']}，退回且两日账面不变"
                        ),
                        f"旧日超额：累计 {old_filled}+{rep.qty} > 原单 {order['original_qty']}",
                    )
                # 切换后补报旧日成交：重算的次日额度必须仍能覆盖次日已成交量
                if order["switched"] == 1:
                    new_filled = _filled_sum(conn, order_id, 1)
                    recomputed_quota = next_day_quota(order, old_filled + rep.qty)
                    if recomputed_quota < new_filled:
                        raise _Reject(
                            RuleError(
                                f"补报旧日成交后重算次日额度为 {recomputed_quota}，"
                                f"无法覆盖次日已成交 {new_filled}，退回且两日账面不变"
                            ),
                            f"补报后重算额度 {recomputed_quota} < 次日已成交 {new_filled}",
                        )
            else:
                if order["switched"] != 1:
                    raise _Reject(
                        RuleError("委托尚未做拆并股切换，不能录入次日(day=1)成交"),
                        "尚未切换，不能报次日成交",
                    )
                new_price, _ = adjusted_price(order)
                if new_price < order["next_tick"]:
                    raise _Reject(
                        RuleError(
                            "换算后新限价不足一个报价档，该委托次日不可续挂，成交退回"
                        ),
                        "新价不足一档，不可续挂",
                    )
                new_filled = _filled_sum(conn, order_id, 1)
                old_filled = _filled_sum(conn, order_id, 0)
                quota = next_day_quota(order, old_filled)
                if new_filled + rep.qty > quota:
                    raise _Reject(
                        RuleError(
                            f"次日成交超额：{new_filled}+{rep.qty} 超过次日额度 {quota}"
                            "（已按最新旧日成交重算），退回且两日账面不变"
                        ),
                        f"次日超额：累计 {new_filled}+{rep.qty} > 额度 {quota}",
                    )

            conn.execute(
                "INSERT INTO trades(order_id, trade_no, day, qty, price)"
                " VALUES (?, ?, ?, ?, ?)",
                (order_id, rep.trade_no, rep.day, rep.qty, rep.price),
            )
            _audit_insert(conn, order_id, rep, "ACCEPTED", None)
            return TradeAck(
                status="ACCEPTED",
                reason=None,
                trade_no=rep.trade_no,
                day=rep.day,
                qty=rep.qty,
                price=rep.price,
            )
    except _Reject as rej:
        # with 已回滚业务事务；补记审计后再抛出 HTTP 层认识的异常
        _audit_persist(order_id, rep, "REJECTED", rej.reason)
        raise rej.http_exc


def list_trades(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    _order_or_404(conn, order_id)
    return list(
        conn.execute(
            "SELECT id, order_id, trade_no, day, qty, price, created_at"
            " FROM trades WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
    )


def list_audit(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    _order_or_404(conn, order_id)
    return list(
        conn.execute(
            "SELECT id, order_id, trade_no, day, qty, price, status, reason, created_at"
            " FROM report_audit WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
    )


def delete_order(conn: sqlite3.Connection, order_id: int) -> None:
    """演练复位：删除委托及其成交与审计。"""
    with db.transaction(conn):
        _order_or_404(conn, order_id)
        conn.execute("DELETE FROM trades WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM report_audit WHERE order_id = ?", (order_id,))
        conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
