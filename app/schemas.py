"""Pydantic 请求/响应模型。价格一律整数分，股数一律整数。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Side = Literal["BUY", "SELL"]
Day = Literal[0, 1]  # 0=旧日（拆并股前），1=次日（拆并股后）


class OrderCreate(BaseModel):
    side: Side
    original_qty: int = Field(gt=0, description="原单股数")
    original_limit: int = Field(gt=0, description="原限价，整数分")
    old_shares: int = Field(gt=0, description="拆并股比例：旧股数")
    new_shares: int = Field(gt=0, description="拆并股比例：新股数")
    next_tick: int = Field(gt=0, description="次日报价单位（每档），整数分")


class OrderView(BaseModel):
    id: int
    side: Side
    original_qty: int
    original_limit: int
    old_shares: int
    new_shares: int
    next_tick: int
    switched: bool
    adjusted_limit: int | None
    old_filled: int = Field(description="旧日累计成交")
    new_filled: int = Field(description="次日累计成交")
    next_day_quota: int | None = Field(
        default=None, description="换算后次日额度（向下取整），未切换时为 None"
    )
    listable: bool | None = Field(
        default=None, description="切换后是否仍可续挂（新价至少一档）"
    )
    listed_qty: int | None = Field(
        default=None, description="续挂量=次日额度-次日已成交；不可续挂为 None"
    )


class TradeReport(BaseModel):
    trade_no: str = Field(min_length=1, description="成交号，同委托内唯一")
    day: Day
    qty: int = Field(gt=0)
    price: int = Field(gt=0, description="成交价，整数分（仅留痕，不参与额度校验）")


class TradeAck(BaseModel):
    status: Literal["ACCEPTED", "DUPLICATE", "REJECTED"]
    reason: str | None = None
    trade_no: str
    day: Day
    qty: int
    price: int


class SwitchAck(BaseModel):
    order_id: int
    switched: bool
    adjusted_limit: int
    listable: bool
    next_day_quota: int
    rounding: Literal["floor", "ceil"]
    note: str
