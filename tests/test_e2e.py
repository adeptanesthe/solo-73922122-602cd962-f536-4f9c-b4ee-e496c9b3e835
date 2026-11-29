"""端到端实测：通过 ASGI TestClient 打完整 HTTP 接口。

运行：
    PYTHONPATH=/home/node/pylibs:. python3 -I tests/test_e2e.py
（pylibs 为本机无 pip 时的自定义依赖目录；普通环境直接 python3 tests/test_e2e.py）
"""
from __future__ import annotations

import os
import sys
import tempfile
import pathlib

# 让脚本在任意工作目录都能导入 app
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmp = tempfile.mkdtemp(prefix="drill-test-")
os.environ["DRILL_DB"] = os.path.join(_tmp, "test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def j(resp) -> dict:
    try:
        return resp.json()
    except Exception:
        return {"_raw": resp.text}


with TestClient(app) as client:
    print("== 场景 1：拆股 1 拆 2，买单，切换前后新旧成交交错 + 补报 ==")
    r = client.post("/orders", json={
        "side": "BUY", "original_qty": 1000, "original_limit": 105,
        "old_shares": 1, "new_shares": 2, "next_tick": 10,
    })
    check("建单 201", r.status_code == 201, r.text)
    oid = j(r)["id"]

    # 旧日先成交 300
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T1", "day": 0, "qty": 300, "price": 100})
    check("旧日 T1 入账", r.status_code == 200 and j(r)["status"] == "ACCEPTED", r.text)

    # 同号同内容重复 -> 幂等
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T1", "day": 0, "qty": 300, "price": 100})
    check("同号同内容幂等 DUPLICATE", r.status_code == 200 and j(r)["status"] == "DUPLICATE", r.text)

    # 同号改内容 -> 409 退回
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T1", "day": 0, "qty": 350, "price": 100})
    check("同号改量 409 退回", r.status_code == 409, r.text)

    # 旧日超额 -> 422（300+800 > 1000）
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T2", "day": 0, "qty": 800, "price": 100})
    check("旧日超额 422 退回", r.status_code == 422, r.text)

    # 未切换先报次日 -> 422
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "N0", "day": 1, "qty": 10, "price": 200})
    check("未切换报次日 422", r.status_code == 422, r.text)

    # 切换：剩余 700 旧股 -> 额度 floor(700*2)=1400；新价 raw=210，买单向下取 10 档=210
    r = client.post(f"/orders/{oid}/switch")
    body = j(r)
    check("切换成功", r.status_code == 200 and body["switched"] is True, r.text)
    check("次日额度=1400", body["next_day_quota"] == 1400, str(body))
    check("买价向下取档=210", body["adjusted_limit"] == 210 and body["rounding"] == "floor", str(body))
    check("可续挂", body["listable"] is True, str(body))

    # 查挂单：续挂量 1400 - 0 = 1400
    r = client.get(f"/orders/{oid}")
    body = j(r)
    check("续挂量=1400", body["listed_qty"] == 1400 and body["old_filled"] == 300, str(body))

    # 次日成交两笔 500 + 400
    for no, q in (("N1", 500), ("N2", 400)):
        r = client.post(f"/orders/{oid}/trades", json={
            "trade_no": no, "day": 1, "qty": q, "price": 205})
        check(f"次日 {no} 入账", r.status_code == 200, r.text)

    r = client.get(f"/orders/{oid}")
    check("续挂量=500", j(r)["listed_qty"] == 500 and j(r)["new_filled"] == 900, r.text)

    # 次日超额 -> 422（900+600 > 1400）
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "N3", "day": 1, "qty": 600, "price": 205})
    check("次日超额 422 退回", r.status_code == 422, r.text)

    # 切换后补报旧日成交 T3=200：旧成交变 500，重算额度=floor(500*2)=1000，仍覆盖次日已成交 900
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T3", "day": 0, "qty": 200, "price": 99})
    check("切换后补报旧日成交 ACCEPTED", r.status_code == 200, r.text)

    r = client.get(f"/orders/{oid}")
    body = j(r)
    check("重算额度=1000 且覆盖次日 900",
          body["next_day_quota"] == 1000 and body["old_filled"] == 500, str(body))
    check("续挂量=100", body["listed_qty"] == 100, str(body))

    # 再补旧日 T4=100：旧成交 600 -> 额度 800 < 次日已成交 900，拒绝，账面不变
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "T4", "day": 0, "qty": 100, "price": 99})
    check("补报致额度无法覆盖次日 422", r.status_code == 422, r.text)

    r = client.get(f"/orders/{oid}")
    body = j(r)
    check("退回后账面不变(额度1000/续挂100/旧500/新900)",
          body["next_day_quota"] == 1000 and body["listed_qty"] == 100
          and body["old_filled"] == 500 and body["new_filled"] == 900, str(body))

    # 此时次日再报 101 也超额（额度只剩 100）
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "N4", "day": 1, "qty": 101, "price": 205})
    check("次日余量外 422", r.status_code == 422, r.text)
    # 报 100 正好用满
    r = client.post(f"/orders/{oid}/trades", json={
        "trade_no": "N4", "day": 1, "qty": 100, "price": 205})
    check("次日报满 100 ACCEPTED", r.status_code == 200, r.text)
    check("续挂量归零", j(client.get(f"/orders/{oid}"))["listed_qty"] == 0)

    r = client.get(f"/orders/{oid}/audit")
    audits = j(r)
    accepted = [a for a in audits if a["status"] == "ACCEPTED"]
    rejected = [a for a in audits if a["status"] == "REJECTED"]
    dup = [a for a in audits if a["status"] == "DUPLICATE"]
    check(f"审计痕迹齐全(A={len(accepted)} R={len(rejected)} D={len(dup)})",
          len(accepted) == 5 and len(rejected) == 6 and len(dup) == 1, str(audits))

    print()
    print("== 场景 2：并股 3 合 1，卖单，卖价向上取档 ==")
    r = client.post("/orders", json={
        "side": "SELL", "original_qty": 1000, "original_limit": 305,
        "old_shares": 3, "new_shares": 1, "next_tick": 20})
    oid2 = j(r)["id"]
    r = client.post(f"/orders/{oid2}/switch")
    body = j(r)
    # raw=floor(305/3)=101；卖单 ceil(101/20)*20 = 120；额度=floor(1000/3)=333
    check("卖价向上取档=120", body["adjusted_limit"] == 120 and body["rounding"] == "ceil", str(body))
    check("并股额度向下取整=333", body["next_day_quota"] == 333, str(body))

    print()
    print("== 场景 3：拆股后新价不足一档，买单不可续挂 ==")
    r = client.post("/orders", json={
        "side": "BUY", "original_qty": 100, "original_limit": 5,
        "old_shares": 10, "new_shares": 1, "next_tick": 10})
    oid3 = j(r)["id"]
    r = client.post(f"/orders/{oid3}/switch")
    body = j(r)
    # raw=floor(5/10)=0，floor 到 tick 档=0 < 10 -> 不可续挂
    check("新价 0 不足一档", body["adjusted_limit"] == 0 and body["listable"] is False, str(body))
    r = client.get(f"/orders/{oid3}")
    check("不可续挂时 listed_qty 为 null", j(r)["listed_qty"] is None and j(r)["listable"] is False, r.text)
    # 不可续挂也不允许次日成交（额度为 0，任何正数都超额）
    r = client.post(f"/orders/{oid3}/trades", json={
        "trade_no": "X1", "day": 1, "qty": 1, "price": 10})
    check("不可续挂单次日成交 422", r.status_code == 422, r.text)

    print()
    print("== 场景 4：参数与路由校验 ==")
    r = client.post("/orders", json={
        "side": "BUY", "original_qty": 0, "original_limit": 100,
        "old_shares": 1, "new_shares": 1, "next_tick": 1})
    check("股数 0 被 422 拦截", r.status_code == 422, r.text)
    r = client.post("/orders", json={
        "side": "FOO", "original_qty": 100, "original_limit": 100,
        "old_shares": 1, "new_shares": 1, "next_tick": 1})
    check("非法方向 422", r.status_code == 422, r.text)
    r = client.get("/orders/99999")
    check("不存在委托 404", r.status_code == 404, r.text)
    r = client.post("/orders/99999/trades", json={
        "trade_no": "Z", "day": 0, "qty": 1, "price": 1})
    check("不存在委托回报 404", r.status_code == 404, r.text)
    r = client.post(f"/orders/{oid2}/switch")
    check("重复切换 422", r.status_code == 422, r.text)

    print()
    print("== 场景 5：删除复位 ==")
    r = client.delete(f"/orders/{oid3}")
    check("删除 204", r.status_code == 204, r.text)
    check("删除后 404", client.get(f"/orders/{oid3}").status_code == 404)

print()
print(f"==== 结果：{PASS} 通过 / {FAIL} 失败 ====")
sys.exit(1 if FAIL else 0)
