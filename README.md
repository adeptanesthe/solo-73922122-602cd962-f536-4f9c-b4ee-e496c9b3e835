# 拆并股隔夜限价单演练（单股离线）

量化研究员复盘拆并股（split / reverse split）后隔夜限价单还能挂多少的离线演练服务。
FastAPI + SQLite：合成委托与成交回报全部落库，价格与报价单位一律用**整数分**，
全程整数整除，不引入浮点误差。

## 1. 业务规则

设拆并股比例 `ratio = new_shares / old_shares`（`old_shares` 旧股数、`new_shares` 新股数）：

| 项目 | 规则 |
| --- | --- |
| 次日额度 | `floor((原股数 − 旧日累计成交) × new_shares / old_shares)`，向下取整 |
| 新限价原值 | `floor(原限价 × new_shares / old_shares)` |
| 买单取档 | 向下取到报价档：`floor(原值 / tick) × tick` |
| 卖单取档 | 向上取到报价档：`ceil(原值 / tick) × tick`（整数实现 `(原值+tick-1)//tick*tick`） |
| 可续挂 | 取档后新限价 **≥ 一个报价档**（至少一档），否则次日不可续挂 |
| 续挂量 | `次日额度 − 次日累计成交`（不可续挂时为 null） |
| 切换时点 | 调 `/switch` 整批同时切到新价、新量；切换前入账的旧日成交全部计入 |
| 旧日补报 | 切换后仍可补报旧日（day=0）成交，但重算的次日额度必须仍 **覆盖次日已成交量**，否则整笔退回 |
| 超额退回 | 任一日成交累计超过对应额度即 422 退回，**两日账面保持不变** |
| 同号幂等 | 同委托同成交号、同内容只入账一次（返回 `DUPLICATE`）；同号改内容 409 退回 |

成交日字段：`day=0` 旧日（拆并股前），`day=1` 次日（拆并股后）。
成交价仅留痕，不参与额度/取档校验。

## 2. 目录结构

```
app/
  config.py    # DRILL_DB 路径配置
  db.py        # SQLite 连接、建表、写事务（BEGIN IMMEDIATE）
  schemas.py   # Pydantic 请求/响应模型（正数校验）
  service.py   # 全部业务规则（纯整数运算 + 事务）
  main.py      # FastAPI 路由与异常映射
tests/
  test_e2e.py  # 36 项端到端断言（TestClient，含新旧回报交错）
Dockerfile
docker-compose.yml
requirements.txt
```

三张表：`orders`（委托）、`trades`（入账成交，`(order_id, trade_no)` 唯一）、
`report_audit`（每次回报的审计痕迹，**被退回的回报在业务回滚后单独补记，仍可追溯**）。

## 3. Docker Compose 启动

```bash
docker compose up -d --build
docker compose logs -f drill
# 服务监听 http://localhost:8000 ，数据落在命名卷 drill-data -> /data/drill.db
```

健康检查与交互式文档：

```bash
curl http://localhost:8000/health
open http://localhost:8000/docs      # Swagger UI
```

停止与清库：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 连演练数据一起删除
```

## 4. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/orders` | 录入原单（方向/股数/限价/拆并股比例/次日 tick） |
| GET | `/orders`、`/orders/{id}` | 查委托与挂单测算（额度、新价、续挂量实时重算） |
| POST | `/orders/{id}/switch` | 整批切换到新价新量（只能切一次） |
| POST | `/orders/{id}/trades` | 成交回报入账（day=0 旧日 / day=1 次日） |
| GET | `/orders/{id}/trades` | 已入账成交列表 |
| GET | `/orders/{id}/audit` | 回报审计（含 ACCEPTED / DUPLICATE / REJECTED 及原因） |
| DELETE | `/orders/{id}` | 演练复位，删除该委托全部数据 |

## 5. 完整演练示例（curl）

```bash
B=http://localhost:8000

# 1) 建单：买入 1000 股、限价 105 分；1 拆 2；次日报价单位 10 分
curl -X POST $B/orders -H 'Content-Type: application/json' -d '{
  "side": "BUY", "original_qty": 1000, "original_limit": 105,
  "old_shares": 1, "new_shares": 2, "next_tick": 10
}'
# -> id=1

# 2) 旧日先成交 300 股 @100 分
curl -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "T1", "day": 0, "qty": 300, "price": 100
}'

# 3) 切换：剩余 700 旧股 -> 额度 floor(700*2)=1400；
#    新价原值 floor(105*2)=210，买单向下取 10 分档 -> 210 分
curl -X POST $B/orders/1/switch
# {"adjusted_limit":210,"next_day_quota":1400,"rounding":"floor","listable":true}

# 4) 次日成交 500 股
curl -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "N1", "day": 1, "qty": 500, "price": 205
}'

# 5) 查挂单：续挂量 = 1400 - 500 = 900
curl $B/orders/1
```

## 6. 次日补报旧日成交的 API 示例（重点）

切换之后才收到旧日成交回报，允许补报；系统按补报后的旧日累计成交**重算次日额度**，
并校验它仍能覆盖次日已经成交的数量。

```bash
B=http://localhost:8000

# 补报旧日成交 200 股：旧日累计变 500，
# 重算额度 = floor((1000-500)*2) = 1000，仍 >= 次日已成交 500 -> 入账
curl -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "T2", "day": 0, "qty": 200, "price": 99
}'
# {"status":"ACCEPTED", ...}

curl $B/orders/1
# old_filled=500, new_filled=500, next_day_quota=1000, listed_qty=500

# 再补 300 股：旧日累计 800 -> 重算额度 floor(200*2)=400 < 次日已成交 500
# -> 422 退回，两日账面不变（额度仍是 1000、续挂量仍是 500）
curl -i -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "T3", "day": 0, "qty": 300, "price": 99
}'
# HTTP/1.1 422
# {"detail":"补报旧日成交后重算次日额度为 400，无法覆盖次日已成交 500，退回且两日账面不变"}

# 审计表里退回也留痕
curl $B/orders/1/audit
```

幂等与改写退回：

```bash
# 同号同内容再来一次 -> 200 DUPLICATE，不重复入账
curl -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "T1", "day": 0, "qty": 300, "price": 100
}'

# 同号把价格改成 99 -> 409，拒绝改写，账面不变
curl -i -X POST $B/orders/1/trades -H 'Content-Type: application/json' -d '{
  "trade_no": "T1", "day": 0, "qty": 300, "price": 99
}'
```

## 7. 本地无 Docker 时的运行/测试方式

```bash
pip install -r requirements.txt
DRILL_DB=/tmp/drill.db uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 tests/test_e2e.py
```

## 8. 余项与口径说明

- 成交价不做价格档位校验，仅留存审计；如需校验成交价相对新限价的偏离，可再加规则。
- 服务定位是单股离线演练，未做鉴权与多用户隔离；`DELETE /orders/{id}` 供演练复位。
- SQLite 写事务使用 `BEGIN IMMEDIATE` 串行化，单实例足够；多副本部署需换 Postgres 等。
- 取档后新价为 0（不足一档）的买单标记 `listable=false`，拒绝次日成交；
  卖单因向上取档且原限价为正，不会出现 0 价。
