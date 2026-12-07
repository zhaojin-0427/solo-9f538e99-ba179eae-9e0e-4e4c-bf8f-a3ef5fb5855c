# 暗房剪片放行接口

把一卷底片剪成每段 **3–6 格**，登记必须保持相连的画格扫描范围，扫完销单。
FastAPI + SQLite，拒绝时返回原因并保留原记录，重启后继续办理。

## 启动

```bash
docker compose up --build
```

- 交互文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>
- 数据持久化在命名卷 `cutroll-data`（`/data/cutroll.db`），重启容器不丢单。

本地不装 Docker 时：

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --reload
```

跑测试：

```bash
python3 -m pytest -q
python3 scripts/demo.py http://127.0.0.1:8000   # 对运行中的服务做端到端演示
```

## 术语

- 画格 `1..frame_count`，最多 36 格。
- **格缝** `g` 位于第 `g` 格与第 `g+1` 格之间，合法取值 `1..frame_count-1`。
  登记剪单时给出**允许下剪的格缝清单**，之后所有剪口只能取自该清单。
- **片段** 相邻两个剪口之间（或剪口与卷首/卷尾之间）的画格；最终每段必须 3–6 格。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/rolls` | 登记底片卷：`id`、`frame_count`、`allowed_gaps` |
| GET | `/rolls/{id}` | 查看卷与各格缝状态（`cut` / `pending_report`） |
| POST | `/rolls/{id}/cut-orders` | 领剪，成组发单，一次可提交多张剪单 |
| GET | `/cut-orders/{id}` | 查看剪单 |
| POST | `/cut-orders/{id}/report` | 凭单回报：`cut` 已剪 / `untouched` 未动 |
| POST | `/rolls/{id}/scans` | 扫描登记：相连画格范围 `[start_frame, end_frame]` |
| GET | `/scans/{id}` | 查看扫描申请 |
| POST | `/scans/{id}/complete` | 扫完销单 |
| GET | `/rolls/{id}/pieces` | 当前可扫片段 + 未来合规剪法 |
| GET | `/audit/attempts?ref=...` | 被拒申请及原因 |

### `/docs` 演示路径

1. `POST /rolls` — `{"id":"R1","frame_count":12,"allowed_gaps":[3,6,9]}`
2. `POST /rolls/R1/cut-orders` — `{"orders":[{"id":"C1","gaps":[3,9]},{"id":"C2","gaps":[6]}]}`
   成组发单：两张剪单在同一事务里发放，**本次要发的剪口与已有的待回报剪口**
   一起按已剪计算，必须仍存在合规剪法，否则整批退回。
3. `POST /cut-orders/C1/report` — `{"roll_id":"R1","outcome":"cut"}`
4. `POST /cut-orders/C2/report` — `{"roll_id":"R1","outcome":"untouched"}`（剪口 6 回到可领状态）
5. `POST /rolls/R1/scans` — `{"id":"S1","roll_id":"R1","start_frame":4,"end_frame":9}`
6. `POST /scans/S1/complete` — 扫完销单
7. 再 `POST /rolls/R1/scans` 一个跨越剪口 3 的范围（如 `1..6`）→ `409 scan_crosses_cut_gap`

## 规则与状态机

格缝状态：

- 不存在：从未领剪；
- `pending_report`：已被某张剪单领走，尚未回报；
- `cut`：已剪（首次有效回报为 `cut`）。

约束：

- **扫描范围不得跨过**已剪或待回报的剪口；跨过即 `409`，退回且不改动任何状态。
- 扫描登记必须是一个**连续区间**；扫完调用 `complete` 销单，之后该区间不再阻止剪片。
- 剪单**不能切开尚未销单的扫描片段**：`start_frame <= gap < end_frame` 即退回
  （`409 cut_splits_pending_scan`）。
- 发单时把**本次要发的剪口 + 所有待回报的剪口**都当已剪，检查是否仍存在合规剪法
  （只用格缝清单内的格缝）；不存在则整批退回（`409 future_cut_plan_infeasible`）。
- 已剪格缝不能再领（`409 gap_already_cut`）；同一格缝同时只允许一张待回报剪单
  （`409 gap_pending_report`）。
- 凭单回报以**首次有效回报**为准：`cut` 定格为已剪；`untouched` 释放格缝、可再领。
  相同结论重试幂等返回；相反结论拒绝（`409 cut_order_already_reported`）。
- 并发：所有写操作走 SQLite `BEGIN IMMEDIATE` 单事务，扫描与剪单、剪单与剪单
  互相串行化，不会出现两个请求都通过后违反不变量的情况。
- 拒绝时把请求体、编号、原因写入 `attempts` 审计表；主事务已回滚，原记录不变。

## 目录

```
app/
  main.py        FastAPI 路由与异常映射
  domain.py      纯规则：格缝校验、3–6 格剪法可行性（带记忆化搜索）、跨缝判断
  services.py    状态机、事务、审计
  db.py          SQLite 连接与 schema（WAL + BEGIN IMMEDIATE）
  schemas.py     Pydantic 请求模型
tests/test_domain.py   规则与 API 测试（含并发、重启持久化）
scripts/demo.py        对运行中服务的演示脚本
Dockerfile / docker-compose.yml
```

## 已知未做

- 无鉴权与多用户隔离；编号由客户端提供，仅做唯一性校验。
- 扫描申请目前不校验片段是否恰好 3–6 格（只校验连续且未被剪口切断），
  以便先扫后剪的流程；`/rolls/{id}/pieces` 会标出 `compliant`。
- 未做分页/历史列表接口（卷、剪单、扫描均按单号查询）。
- Docker 环境未能实际运行验证（本机无 Docker），Compose 与 Dockerfile 仅静态检查。
