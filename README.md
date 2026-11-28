# 河段防汛日报 API（FastAPI + SQLite）

防汛日报里，**巡查队没交单的小时绝不能记成零险情**。本服务按「河段 + UTC 日」管理：

- **应报表**：整日一份、递增版号；为每个小时（0–23 UTC）指定至少一支负责队伍，可整日更正。
- **各队报单**：每队每日整份报送、递增版号；逐小时给险情号与等级。
  - 小时键存在且为 `[]` → **零报**（该队确认无险情）；
  - 小时键缺失（漏填）或该队无任何报单 → **缺报**。
- **逐小时采信规则**：只取该小时每支负责队伍的**最新版**报单；
  - 同号同级跨队重复 → 只算一次；
  - 同号等级不一致 → 列为冲突号；
  - 有缺报或冲突的小时：`danger_count = null`，只给 `missing_teams` 与 `conflict_numbers`，**不沿用任何旧险情数**。
- **接续核查**：交班时两班报了同一险情号，核实中间是否曾中断（见第 5 节）。

应报表/报单写入后，在**同一个 SQLite 事务**内增量重算受影响小时并更新物化结果表与
**接续证据表**；**查日报/核查只读物化表，不重扫报单**（有 SQL 追踪测试佐证）。

---

## 1. Docker Compose 启动（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互文档 http://localhost:8000/docs
```

SQLite 文件位于容器卷 `flood-data` 的 `/data/flood.db`（可用环境变量
`FLOOD_DB_PATH` 覆盖），重启不丢数据。

健康检查：

```bash
curl http://localhost:8000/healthz      # {"status":"ok"}
```

## 2. 不用 Docker 的本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FLOOD_DB_PATH=data/flood.db uvicorn app.main:app --reload --port 8000
# 或：python main.py ；或：uvicorn main:app
```

跑自动化自测（79 个用例，覆盖全部业务规则与接续核查）：

```bash
pip install -r requirements-dev.txt
pytest
```

## 3. 直接试跑的 API 请求

三种方式，均为开箱即用：

1. **`requests.http`**（仓库根目录）：VS Code REST Client / JetBrains HTTP Client
   可逐条 “Send Request”，含完整场景、中文示例与跨日接续核查/更正示例。
2. **curl 演示脚本**：
   ```bash
   bash scripts/demo.sh                 # 默认 http://127.0.0.1:8000
   ```
3. **零依赖端到端断言脚本**（仅用 Python 标准库，可反复运行，河段号带时间戳）：
   ```bash
   python3 scripts/smoke_test.py --base-url http://127.0.0.1:8000
   ```

最短 curl 流程：

```bash
B=http://localhost:8000/api/sections/demo/days/2026-07-15

# 应报表：兜底一队；8 时一队+二队
curl -X PUT $B/obligation -H 'Content-Type: application/json' -d '{
  "version": 1, "default_teams": ["team-1"],
  "hours": {"8": ["team-1", "team-2"]}
}'

# team-1：全天显式零报，8 时报 X-8/2
curl -X PUT $B/reports/team-1 -H 'Content-Type: application/json' -d '{
  "version": 1, "empty_hours": "all",
  "hours": {"8": [{"number": "X-8", "level": 2}]}
}'

# 日报：此时 8 时二队未交单 -> status=missing, danger_count=null（不是 0）
curl $B/daily-report | python3 -m json.tool
```

---

## 4. API 一览

主路径（REST 嵌套风格）：

| 方法 | 路径 | 说明 |
|---|---|---|
| `PUT/POST` | `/api/sections/{section}/days/{day}/obligation` | 提交应报表新版（整日） |
| `GET` | `/api/sections/{section}/days/{day}/obligation` | 取最新应报表 |
| `PUT/POST` | `/api/sections/{section}/days/{day}/reports/{team}` | 提交某队整日新版报单 |
| `GET` | `/api/sections/{section}/days/{day}/reports/{team}?all=true` | 取最新报单 / 全部版本 |
| `GET` | `/api/sections/{section}/days/{day}/daily-report[?hour=H]` | **查日报（不重扫报单）** |
| `GET` | `/api/sections/{section}/days/{day}/hours/{hour}` | 查单个小时结果 |
| `GET/POST` | `/api/sections/{section}/continuity` | **接续核查（河段 + 险情号 + 两个 UTC 整点）** |
| `GET` | `/api/continuity/check?section=...&number=...&start=...&end=...` | 接续核查扁平入口 |
| `GET` | `/healthz` `/docs` | 健康检查 / Swagger |

等价的扁平/别名风格（query 或 body 给 `section`、`day`/`date`、`team`）：

```text
PUT/POST /api/obligations | /api/obligation
PUT/POST /api/reports     | /api/report
GET      /api/daily-report?section=...&day=...
GET      /api/hour?section=...&day=...&hour=8
GET      /api/reports?section=...&day=...&team=...
GET      /api/continuity/check?section=...&number=...&start=...&end=...
```

`day` 为 UTC 日 `YYYY-MM-DD`（也容忍 `2026-7-1`、ISO 时间串、`today`）；
`hour` 为 UTC 0–23，也接受 `"8时"`、`"08:00"`。中文河段/队伍/字段名同样可用。

### 请求体要点

应报表（`default_teams` 可作为未单列小时的兜底；不用兜底则 24 小时都要列，每小时 ≥1 队）：

```json
{
  "version": 1,
  "default_teams": ["team-1"],
  "hours": { "8": ["team-1", "team-2"], "9": ["team-2"] }
}
```

报单（`empty_hours: "all"` 是「其余小时全部显式为 `[]`」的简写，不是缺填）：

```json
{
  "version": 1,
  "empty_hours": "all",
  "hours": {
    "8": [{"number": "X-8", "level": 2}],
    "9": []
  }
}
```

- `version` 必须比该聚合（应报表按 河段+日；报单按 河段+日+队）当前最新版**严格递增**，
  否则 `409 version_conflict`；不传则服务端自增。
- 字段名兼容常见别名：险情号支持 `number/danger_number/id/danger_id/code/险情号/编号`，
  等级支持 `level/grade/severity/等级/级别`，标识支持 `day/date` 等；
  也接受 `[{"hour": 8, "dangers": [...]}]` 列表式、`{"8": {"X1": 2}}` 号级映射等写法。

### 小时结果结构

```json
{
  "hour": 10,
  "status": "conflict",          // ok | missing | conflict | missing_and_conflict
  "ok": false,
  "has_missing": false,
  "has_conflict": true,
  "danger_count": null,          // 异常小时恒为 null；正常小时为去重后的险情数
  "count": null,
  "dangers": [],                 // 仅 ok 小时给出
  "missing_teams": [],
  "conflict_numbers": ["X-10"],
  "conflicts": ["X-10"],
  "conflict_details": [{"number": "X-10", "levels": ["2", "3"]}]
}
```

日报顶层另含 `summary`（ok/零报/缺报/冲突小时数、险情总数）与
`hours`（24 项有序数组）、`hours_by_hour`（按小时键的对象）。

---

## 5. 接续核查（交班核实同一险情号）

交班时两班报了同一个险情号，值班员要核实中间是否曾中断。核查只读**预先整理的
接续证据**（`continuity_evidence` 表，与小时结果在同一写事务内维护），不重扫报单；
**已有日报也能查**（应用启动时会把缺证据的已有日报自动补齐，见 `evidence.backfill`）。

### 输入

河段、险情号、两个 **UTC 整点**：

```bash
# GET：/api/sections/{section}/continuity?danger_number=...&start=...&end=...
curl 'http://localhost:8000/api/sections/demo-reach/continuity?danger_number=X-C&start=2026-07-15T22:00Z&end=2026-07-16T01:00Z'

# POST 请求体风格（跨日长参数放 body；中文别名亦可）
curl -X POST http://localhost:8000/api/continuity -H 'Content-Type: application/json' -d '{
  "section": "demo-reach", "险情号": "X-C",
  "start": "2026-07-15T22:00Z", "end": "2026-07-16T01:00Z"
}'
```

起止时间接受 `2026-07-15T22`、`2026-07-15 22:00`、`2026-07-15T22时`、
`2026-7-15T8:00+08:00` 等写法；带偏移量会先换算成 UTC，分/秒非 0 返回 422。
`end < start`、区间超过 31 天、缺参都返回 422。

### 判定顺序（一次核查固定按此优先级）

| 顺序 | 条件 | `verdict` | 关键字段 |
|---|---|---|---|
| 1 | **任一端点**不是正常（`ok`）小时，或该正常小时未列此号 | `endpoints_unconfirmed` | `unconfirmed_endpoints[]`：`endpoint(start/end/endpoints)` + `reason`（`missing` 缺报 / `conflict` 冲突 / `not_listed` / `no_daily_report` 无日报 / `no_evidence`）+ 中文 `reason_text` |
| 2 | 两端都确认，但**区间内有正常小时未列该号** | `interrupted`（曾中断） | `interruption` = **最早的证据小时**；即便它前面还有待补证的小时也照样判中断，并把那些小时列在 `pending_hours` |
| 3 | 两端确认、无“正常却未列”，但区间内有缺报/冲突/无日报 | `pending`（待补证） | `first_pending` = 最早待补证小时及 `reason` / `reason_text` |
| 4 | 每个小时都是正常结果且都列出该号 | `continuous`（连续） | `start_confirmed` / `end_confirmed` 均 true |

`hours[]` 逐时给出 `at`（UTC 整点）、`status`、`listed`、`has_daily_report`、
`danger_numbers`、`missing_teams`、`conflict_numbers`、`reason`；
`evidence.digest` 为本次核查所用快照的摘要，`evidence.days[]` 给出每日应报表版号。

### 更正怎么反映

- 改报单 / 应报表时**只更新证据有变的小时**（其余证据行的 `updated_at` 不变，有权重测试）；
- 险情数相同、但换了号（如 1 个 `X-C` 改成 1 个 `X-D`）：两个号的核查都会反映这次更正——
  查 `X-C` 会因该正常小时未列它而判 `interrupted`，查 `X-D` 因端点未列它而判 `endpoints_unconfirmed`；
- **一次核查取同一已提交状态的证据**：所有读取在同一个只读事务（`BEGIN`…`COMMIT`）里完成，
  核查过程中提交的更正不会混进本次结果（有并发写入测试佐证）；
- **证据与日报一同生效**：写新版、重算小时结果、更新证据、构造响应在同一 `BEGIN IMMEDIATE`
  事务内，任一步失败整体 `ROLLBACK`，核查继续按旧证据判定。

### 示例响应（节选）

```json
{
  "section": "demo-reach", "danger_number": "X-C",
  "start": "2026-07-15T22:00Z", "end": "2026-07-16T01:00Z",
  "verdict": "interrupted", "verdict_text": "曾中断",
  "continuous": false, "interrupted": true,
  "start_confirmed": true, "end_confirmed": true,
  "interruption": {
    "at": "2026-07-16T00:00Z", "day": "2026-07-16", "hour": 0,
    "reason": "not_listed", "reason_text": "正常结果未列该号",
    "status": "ok", "danger_numbers": ["X-D"]
  },
  "unconfirmed_endpoints": [],
  "first_pending": null,
  "pending_hours": [],
  "hours": [{ "at": "2026-07-15T22:00Z", "status": "ok", "listed": true, "...": "..." }],
  "evidence": { "source": "continuity_evidence", "isolation": "single_read_transaction", "digest": "sha256:…" }
}
```

---

## 6. 设计与需求对照

| 需求 | 实现 |
|---|---|
| 没交单 ≠ 零险情 | 无最新报单 / 缺小时键 ⇒ `status=missing`、`danger_count=null`、列 `missing_teams`；只有显式 `[]` 才得 0 |
| 只采负责队最新报单 | `report_versions` 按 `(section,day,team,version)` 存全版本，计算只取 `MAX(version)`；应报表决定负责队 |
| 同号同级一次 / 等级冲突列号 | `app/core.py` 按号归组等级集合：单一等级（含跨队 `2`/`"2"` 归一）计一次；>1 等级进 `conflict_numbers` |
| 缺报/冲突不沿用旧数 | 重算用 `INSERT ... ON CONFLICT DO UPDATE` **整体覆盖** `result_json/count/status`，异常小时 count 写 NULL |
| 递增版号受理 | 事务内读最新版号 → 校验 `provided > latest`，冲突返回 409；主键兜底并发 |
| 只重算有变小时 | 应报表比对各小时负责队集合；报单比对该队每小时内容指纹（顺序无关，且区分「漏填哨兵」与 `[]`）；响应回显 `recomputed_hours` |
| 更正与日报同时生效、失败保留原状 | 写新版 + 重算 + 读新日报在 `BEGIN IMMEDIATE` 同一事务，异常 `ROLLBACK`（有 monkeypatch 故障注入测试） |
| 查日报不重扫报单 | 读路径仅 `SELECT hourly_result / obligation_versions`；测试用 SQLite trace 断言 SQL 不出现 `report_versions` |
| 查日报快 | 每 河段+日 固定 24 行物化结果，与报单版本数量无关 |
| 接续核查只读预先整理的证据 | 核查只 SELECT `continuity_evidence`；测试断言 SQL 不出现 `report_versions` 与 `hourly_result` |
| 端点须正常结果列出该号 | 起点/终点分别判 `status=ok 且 listed`，否则 `endpoints_unconfirmed` 并给出端点与原因 |
| 正常小时未列即曾中断，优先于待补证 | 先判端点，再找最早 `ok && !listed` 的小时；`pending_hours` 只作审计 |
| 逐时正常才连续 | 全部 `ok && listed` 才 `continuous`；否则 `pending` 给出最早待补证小时及原因 |
| 核查只取同一已提交状态 | 全部 SELECT 在同一个只读事务内（`db.read_transaction`），并发提交的更正不进入本次结果 |
| 更正只更新有变小时 | `evidence.sync_row` 比对内容，相同则跳过；测试比对各小时 `updated_at` |
| 换号两次核查都反映 | 证据按小时存“所列险情号集合”，两个号分别核查自然得到不同判定 |
| 证据与日报同事务、失败按旧证据 | 证据写入在 `recompute_hours` 内、`BEGIN IMMEDIATE` 事务中；故障注入测试验证回滚后仍按旧证据 |

### 目录

```text
app/
  main.py           # FastAPI 工厂、CORS、/ 与 /healthz、启动补齐接续证据
  api.py            # 路由 + 多种路径别名
  normalization.py  # 宽容输入解析/校验 -> 规范结构
  core.py           # 纯领域逻辑：指纹、增量差异、去重/冲突/缺报判定
  service.py        # 用例 + SQLite 事务 + 物化读写
  continuity.py     # 接续核查纯领域逻辑：端点/中断/待补证/连续判定
  evidence.py       # 接续证据构造、内容比较、落库与旧库补齐
  db.py             # 连接、schema、事务
  errors.py         # 404/409/422 统一错误体
scripts/smoke_test.py, scripts/demo.sh
requests.http
tests/              # 79 个 pytest 用例
Dockerfile, docker-compose.yml, requirements*.txt
```

---

## 7. 实测结果

在本仓库开发环境（Python 3.11，独立 venv 安装 `requirements-dev.txt`）实测：

- `pytest`：**79 passed**（原 56 项 + 接续核查 23 项），覆盖缺报≠零、零报/漏填、
  只采最新、跨队去重、等级冲突、缺报+冲突并存、版号 409、增量重算集合、
  更正不沿用旧数、故障注入回滚、查日报 SQL 不碰报单表、UTC 日/河段隔离、
  中文与别名路径；以及接续核查的端点未确认、正常小时未列=中断优先于待补证、
  最早证据小时、缺报/冲突/无日报三种待补证原因、跨日连续、换号更正两个号都反映、
  证据只重写有变小时、核查 SQL 只读证据表、读事务快照隔离、启动补齐旧库。
- 真实 `uvicorn` 进程 + 文件 SQLite：`scripts/smoke_test.py`
  **25 项端到端断言全部通过**（含跨日 continuous、终点无日报 => 端点未确认、
  换号更正后 interrupted）；`scripts/demo.sh` 输出的 3/8/9/10/11 时结果、
  `recomputed=[5]`、409 均符合预期。
- 真实进程手工跑通“跨日核查 + 换号更正”示例，实测返回：
  连续 => `continuous`（4 小时，两端确认）；终点所在日无日报 =>
  `endpoints_unconfirmed`，`end=[2026-07-17T02:00Z], reason=no_daily_report`；
  把 0 时的 `X-C` 换成 `X-D`（险情数不变）后，查 `X-C` => `interrupted`，
  `interruption.at=2026-07-16T00:00Z`、该小时 `danger_numbers=["X-D"]`；
  同一区间查 `X-D` => 两端都未列它 => `endpoints_unconfirmed`。
- 杀掉进程用同一 SQLite 文件重启后，日报与接续证据仍在（持久化验证通过）；
  根级 `main:app` 入口与 `app.main:app` 均可用。
- `docker-compose.yml` YAML 解析通过，healthcheck 命令在等价环境退出码 0。

## 8. 未完成项 / 限制（如实说明）

- 当前沙箱内**没有 docker / compose / podman 守护进程**，因此
  `docker compose up --build` 未能在本机真实构建运行；已用同版本
  Python 3.11 + 锁定依赖 + 真实 uvicorn/SQLite 完成等价运行验证，
  Compose 文件仅通过 YAML 与命令检查。首次在有 Docker 的机器上构建时，
  需联网拉取 `python:3.11-slim` 与 pip 包。
- 未做鉴权/多租户/限流；按题设是内部日报 API。SQLite 写事务已串行化，
  Compose 默认单 uvicorn 进程；若要多 worker/多实例，建议换 Postgres。
- 未保留日报的历史快照版本（只保留应报表与报单的全版本，以及当前物化结果）；
  题目未要求日报本身的历史版本查询。接续核查反映的是**当前生效**的更正，
  不支持“按某个历史时点复核当时判定”。
