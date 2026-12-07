# 暗房剪片放行接口

把一卷底片剪成每段 **3–6 格**，登记必须保持相连的画格扫描范围，扫完销单。
剪下的整条片条**装套入槽**、凭条换槽；片条重剪后凭**旧凭条**仍能查到各子条现址。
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
| POST | `/rolls/{id}/sleeve-loads` | 装套：3–6 格整条入槽，发新凭条 |
| POST | `/sleeve-vouchers/{id}/moves` | 换槽：凭当前凭条换槽，发新凭条 |
| GET | `/sleeve-vouchers/{id}` | 查看凭条 |
| GET | `/sleeve-vouchers/{id}/strips` | 凭（旧）凭条查原格号范围内各片条现址与待归位状态 |
| GET | `/sleeve-slots` | 槽位总览：在架片条与待核标记 |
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

### `/docs` 演示路径：装套与重剪后找片

1. `POST /rolls` — `{"id":"R2","frame_count":12,"allowed_gaps":[3,6,9]}`
2. `POST /rolls/R2/cut-orders` — `{"orders":[{"id":"K1","gaps":[6]}]}`，
   再 `POST /cut-orders/K1/report` — `{"roll_id":"R2","outcome":"cut"}`（片条 1–6 成形）
3. `POST /rolls/R2/sleeve-loads` — `{"id":"W1","roll_id":"R2","start_frame":1,"end_frame":6,"slot":"B-01"}`
   装套成功，发凭条 `W1`
4. `POST /rolls/R2/cut-orders` — `{"orders":[{"id":"K2","gaps":[3]}]}`（剪口切入在架片条）
   - `GET /sleeve-vouchers/W1/strips` — 片条标 `pending_check`（待核），原槽 B-01 继续占用
   - `POST /sleeve-vouchers/W1/moves` — `{"id":"W2","slot":"B-02"}` → `409 strip_pending_check`（暂缓换槽）
5. `POST /cut-orders/K2/report` — `{"roll_id":"R2","outcome":"cut"}` 报已剪：
   响应里 `freed_slots` 列出腾出的 B-01，凭条 `W1` 作废（`void`）
   （若报 `untouched` 则片条恢复可取、可换槽）
6. `GET /sleeve-vouchers/W1/strips` — 原范围 1–6 现分为两条子条，均 `awaiting_return`（待归位）
7. 两个子条分开归位：
   - `POST /rolls/R2/sleeve-loads` — `{"id":"W3","roll_id":"R2","start_frame":1,"end_frame":3,"slot":"C-01"}`
   - `POST /rolls/R2/sleeve-loads` — `{"id":"W4","roll_id":"R2","start_frame":4,"end_frame":6,"slot":"C-02"}`
8. `GET /sleeve-vouchers/W1/strips` — 凭**旧凭条**查到 1–3 在 C-01、4–6 在 C-02
9. `POST /sleeve-vouchers/W1/moves` — `{"id":"W5","slot":"C-03"}` → `409 voucher_voided`
   （旧凭条换槽被退回；换过槽的旧凭条则是 `409 voucher_expired`）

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

### 装套（片条 / 槽位 / 凭条）

- **片条**是相邻实剪边界（已剪剪口或卷端）之间的 3–6 格整条；**槽**是架位编号，
  全馆统一。一条最多占一槽，一槽同时只放一条（数据库部分唯一索引兜底）。
- **装套** `POST /rolls/{id}/sleeve-loads`：只收按实剪边界划出的 3–6 格整条。
  范围跨过实剪剪口（`409 strip_crosses_cut_gap`）、起止不在实剪边界上
  （`409 strip_not_on_cut_boundary`）、不是 3–6 格（`409 strip_length_not_compliant`）、
  片条已在架（`409 strip_already_stored`）、槽已占（`409 slot_occupied`）均退回。
- **凭条**：装套和换槽都发新凭条。凭条状态 `current`（可凭以换槽）→
  `superseded`（换槽后旧条过期）或 `void`（片条重剪后作废）；旧凭条永久留档供查片。
- **换槽** `POST /sleeve-vouchers/{id}/moves`：须凭**当前凭条**；凭条过期
  （`409 voucher_expired`）、片条已重剪（`409 voucher_voided`）、目标槽已占
  （`409 slot_occupied`）时退回，原址照旧。
- **待回报的剪口切入在架片条**时：暂缓装套和换槽（`409 strip_pending_check`），
  查询标 `pending_check`（待核），原槽继续占用。报 `untouched` 恢复可取；
  报 `cut` 腾出原槽（回报响应的 `freed_slots` 列出），凭条作废。
- **凭（旧）凭条查片** `GET /sleeve-vouchers/{id}/strips`：按当前实剪剪口把原格号
  范围重新分条，逐条给出现址（槽号、当前凭条）与状态（`stored` 在架 /
  `pending_check` 待核 / `awaiting_return` 待归位）。全部数据取自**同一条读事务**
  里的同一份已入账快照；旧槽另装别条、服务重启都不影响查询。

## 目录

```
app/
  main.py        FastAPI 路由与异常映射
  domain.py      纯规则：格缝校验、3–6 格剪法可行性（带记忆化搜索）、跨缝判断
  services.py    状态机、事务、审计（剪片/扫描/装套）
  db.py          SQLite 连接与 schema（WAL + BEGIN IMMEDIATE + 读事务快照）
  schemas.py     Pydantic 请求模型
tests/test_domain.py    规则与 API 测试（含并发、重启持久化）
tests/test_sleeves.py   装套/换槽/重剪找片测试
scripts/demo.py         对运行中服务的演示脚本（含重剪后找片）
Dockerfile / docker-compose.yml
```

## 实测结果（2026-12-07）

- `python3 -m pytest -q`：35 项全部通过（含两个子条分开归位、旧凭条换槽被退回、
  待核暂缓与恢复、重启后凭条照查、并发串行化）。
- 本地 `uvicorn` 起服务跑 `python3 scripts/demo.py`：装套→换槽→旧凭条被拒→
  重剪腾槽→子条分开归位→旧凭条查到新现址，全部符合预期；服务重启后凭旧凭条
  查询结果不变；`/docs` 可交互演示。

## 已知未做 / 待补

- 无鉴权与多用户隔离；编号由客户端提供，仅做唯一性校验。
- 扫描申请目前不校验片段是否恰好 3–6 格（只校验连续且未被剪口切断），
  以便先扫后剪的流程；`/rolls/{id}/pieces` 会标出 `compliant`。
- 未做分页/历史列表接口（卷、剪单、扫描、凭条均按单号查询；槽位仅看在架）。
- 凭条链只留 `supersedes` 单链，未提供整条换槽历史的时间线接口。
- 槽号是全馆统一的字符串，未建模"片套—槽"层级；如需按套管理可再加 sleeve 实体。
- 本机无 Docker，Compose/Dockerfile 未实际构建运行；已按既有配置静态核对，
  服务本身经本地 uvicorn 实测（见上）。
