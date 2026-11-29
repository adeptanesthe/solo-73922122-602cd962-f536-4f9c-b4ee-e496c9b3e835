"""FastAPI 入口：单股离线拆并股隔夜限价单演练。

启动时自动建库建表（默认 /data/drill.db，可用 DRILL_DB 覆盖）。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, status
from fastapi.responses import JSONResponse

from . import db, service
from .schemas import (
    OrderCreate,
    OrderView,
    SwitchAck,
    TradeAck,
    TradeReport,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="拆并股隔夜限价单演练",
    version="1.0.0",
    description=(
        "单股离线演练：录入原单与拆并股比例、次日报价单位（整数分），"
        "合成委托与成交回报落 SQLite；切换后整批改挂新价新量。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.NotFoundError)
async def not_found_handler(_request, exc: service.NotFoundError):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(service.RuleError)
async def rule_error_handler(_request, exc: service.RuleError):
    # 422：超额/状态非法等规则退回，两日账面保持不变
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(service.ConflictError)
async def conflict_handler(_request, exc: service.ConflictError):
    # 409：同成交号内容被改写
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/orders", response_model=OrderView, status_code=201)
def create_order(payload: OrderCreate):
    conn = db.connect()
    try:
        order_id = service.create_order(conn, payload)
        conn.commit()
        return service.get_order_view(conn, order_id)
    finally:
        conn.close()


@app.get("/orders", response_model=list[OrderView])
def list_orders():
    conn = db.connect()
    try:
        return service.list_orders(conn)
    finally:
        conn.close()


@app.get("/orders/{order_id}", response_model=OrderView)
def get_order(order_id: int):
    conn = db.connect()
    try:
        return service.get_order_view(conn, order_id)
    finally:
        conn.close()


@app.post("/orders/{order_id}/switch", response_model=SwitchAck)
def switch_order(order_id: int):
    """整批同时切到新价和新量；切换前入账的旧日成交全部计入。"""
    conn = db.connect()
    try:
        return service.switch(conn, order_id)
    finally:
        conn.close()


@app.post("/orders/{order_id}/trades", response_model=TradeAck)
def report_trade(order_id: int, rep: TradeReport):
    """成交回报：旧日 day=0 / 次日 day=1。超额或同号改内容一律退回。"""
    conn = db.connect()
    try:
        return service.report_trade(conn, order_id, rep)
    finally:
        conn.close()


@app.get("/orders/{order_id}/trades")
def list_trades(order_id: int):
    conn = db.connect()
    try:
        rows = service.list_trades(conn, order_id)
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/orders/{order_id}/audit")
def list_audit(order_id: int):
    conn = db.connect()
    try:
        rows = service.list_audit(conn, order_id)
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.delete("/orders/{order_id}", status_code=204)
def delete_order(order_id: int):
    conn = db.connect()
    try:
        service.delete_order(conn, order_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    finally:
        conn.close()
