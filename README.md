# 园区削峰响应净削减核算（FastAPI + SQLite + Docker Compose）

园区完成整点削峰响应后，核算**扣除用电反弹后的净削减电量**。服务保存可
补报 / 更正（带复核状态机）的 UTC 小时电量，以及同场地不跨日、互不重叠的
整点响应活动；按场输出削峰量、反弹量、净削减量，并附所用基准日。实测缺报
或基准日凑不齐时返回 `pending_verification`（待核），**暂不出数**。

- 技术栈：FastAPI 0.115 + Pydantic v2 + SQLite（标准库 `sqlite3`，WAL）+ Uvicorn
- 启动方式：`docker compose up -d --build`（或本地 venv + uvicorn）
- 可重现走查：`bash scripts/reproduce.sh`（38 项关键断言全部通过，证据在 `docs/reproduce-output/`）
- 并发一致性试跑：`make concurrent-check`（汇总查询进行中并发退回改报、增删活动）
- 自动化测试：`29 passed`（`tests/`，覆盖窗口截断、基准选择、数学口径、复核退回、HTTP 全链路、按场汇总单快照并发一致性）

---

## 1. 任务口径 → 实现对照

| 任务要求 | 实现位置 / 行为 |
| --- | --- |
| FastAPI 核算接口 | `app/main.py`，19 个路由，Swagger `/docs` |
| SQLite 保存可补报、更正的 UTC 小时电量 | `reading_reports`（不可变报数流水）+ `hourly_readings`（每小时当前生效值），`app/db.py` |
| 不跨日、互不重叠的整点响应活动 | `response_activities`；请求校验整点/`0<start<end≤24`/同一 UTC 日；服务层半开区间重叠判定（首尾相接允许），重叠返回 409 |
| 按场查削峰、反弹、净削减 | `GET /api/v1/sites/{site_id}/activities/{activity_id}/accounting` 与 `GET /api/v1/sites/{site_id}/accounting`（该场全部活动汇总） |
| 恢复期从活动结束算起、最多两小时 | `app/service.py::build_recovery`，常量 `RECOVERY_MAX_HOURS=2` |
| 遇下一场响应或当日结束截断 | 取 `[满2小时, UTC当日24:00, 同场当日下一场开始]` 的最早边界；响应中标注 `truncated_by` |
| 共用活动日前最近五个无响应且对应小时齐报的工作日（周一至周五），逐小时均值 | `select_baseline_days`：自活动日前一天倒序扫描，跳过周末、跳过该场当日有任何活动的日期、要求活动∪恢复所需小时全部有生效读数，取满 5 个 |
| 削峰 = 累计活动期（基准−实测） | `metrics.peak_shaving_kwh` |
| 反弹 = 累计恢复期逐小时超出基准的差额 | `metrics.rebound_kwh`（逐小时 `实测−基准` 求和，保留负项；另给 `rebound_gross_excess_kwh` 正超出毛额对照） |
| 净削减 = 两者之差 | `metrics.net_reduction_kwh = peak − rebound` |
| 附上所用基准日 | `baseline.used_days`（最近在前）+ `baseline.hourly_mean_kwh` + `baseline.series`（每个基准日的逐小时值） |
| 缺报或凑不齐基准日 → 待核、暂不出数 | `status="pending_verification"`，`metrics=null`，`pending_reasons` 给出 `missing_actuals` / `insufficient_baseline_days` 及缺失小时/已找到天数 |
| 补报与复核可交错 | 报数与复核是独立提交的事务；不同场地/小时互不阻塞；同一小时同时只允许一笔待复核改报 |
| 一次查询只按同一份已提交数据核算 | 每次核算在单个 SQLite 读事务快照内完成；响应回传 `data_revision` 与输入 `snapshot_hash`；单场入口每次查询落库 `accounting_runs`，可按 `run_id` 回放 |
| 按场汇总内各明细取自同一份已提交数据、`data_revision` 一致 | `compute_site_accounting`：整场全部活动的清单、下一场活动、基准日、生效电量在**同一个读事务快照**内读取；查询期间其它请求的补报/更正/复核/活动增删对本次汇总整体不可见，故不会混用退回前后电量，清单活动被并发删除也不会 404；汇总只读不落库，写入提交后的下一次查询即用新数据 |
| 改报被退回后仍按原数据出数 | 更正提交后作为当前提交数据临时生效；`/reviews/{id}/reject` 把该小时生效值还原为 `prev_report_id` 原报告；退回后查询即恢复原数（走查中 53 → 43） |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（卷持久化 `/data`，健康检查） |
| 可重现补报前后结果的 API 请求 | `scripts/reproduce.sh`（curl 序列）+ `scripts/verify_reproduce.py` 断言 + `docs/reproduce-output/*.json` 真实响应 |

---

## 2. 核算口径（精确约定）

### 2.1 时间基

所有时间一律为 **UTC**：小时键规范化为 `YYYY-MM-DDTHH:00:00Z`；“日”按 UTC 日历日
（`activity_date=YYYY-MM-DD`）；“工作日（周一至周五）”按 UTC 日期的 `weekday()<5` 判定。
活动是整点区间，覆盖半开区间 `[start_at, end_at)` 内的整点桶。例如
`start_hour=10, end_hour=12` 覆盖 `10:00–11:00`、`11:00–12:00` 两个小时。

> 说明：任务明确要求保存 UTC 小时电量，因此本服务以 UTC 作为日界与工作日依据，
> 不做园区本地时区（如 Asia/Shanghai）换算。若后续需要本地日界，可在 `timeutil`
> 增加站点级时区，核算逻辑无需改动。

### 2.2 活动窗口（削峰期）

`A = [D + start_hour:00, D + end_hour:00)`，小时集合 `A_hours`。

### 2.3 恢复窗口（反弹期）

起点 `R0 = A.end_at`（= `D + end_hour`），候选终点取三者最早：

1. 满 2 小时：`R0 + 2h`；
2. UTC 当日结束：`D+1 00:00`；
3. 同一场地、同一活动日、`start_hour >= 本活动 end_hour` 的最早一场活动的开始时刻
   （首尾相接的下一场也会把恢复期截为 0 小时）。

实际恢复小时 = 半开区间 `[R0, R_end)` 内的整点桶。响应中：

- `windows.recovery.hours`：实际计入反弹的小时键；
- `windows.recovery.duration_hours`：小时数（0–2）；
- `windows.recovery.boundary_limit`：`max_duration | day_end | next_activity`；
- `windows.recovery.truncated_by`：不足 2 小时时的截断原因（含下一场活动 ID/开始时间）。

### 2.4 基准日与逐小时基准

设活动∪恢复涉及的“小时-of-day”集合为 `H`（演示主线为 `{10,11,12,13}`）。
从 `D-1` 起逐日倒序，一个日期 `B` 入选当且仅当：

1. `B` 是周一至周五；
2. 该场地在 `B` 没有任何响应活动（整天排除，即使活动小时与 `H` 不重叠）；
3. 对每个 `h ∈ H`，`(B, h)` 都存在**当前生效**的实测电量（齐报）。

取最近的 5 个为基准日 `B1…B5`（响应中按最近在前排列）。每个小时的基准：

```
baseline[h] = mean(kwh(Bi, h), i=1..5)      # 算术均值
```

若扫描 `BASELINE_LOOKBACK_DAYS`（默认 400 个日历日）仍不足 5 个 →
`insufficient_baseline_days` 待核。

### 2.5 电量公式

对活动期每个小时 `h`：`peak_term(h) = baseline[h] − actual[h]`

```
peak_shaving_kwh  = Σ_{h ∈ A_hours} (baseline[h] − actual[h])
rebound_kwh       = Σ_{h ∈ R_hours} (actual[h] − baseline[h])
net_reduction_kwh = peak_shaving_kwh − rebound_kwh
```

- 求和保留逐小时正负项（某小时实测高于基准会使削峰项为负、恢复期低于基准会抵减反弹）。
- `rebound_gross_excess_kwh = Σ_{h ∈ R_hours} max(0, actual[h] − baseline[h])`
  是“只计正超出”的对照口径，**不参与**净削减计算。若评审要求反弹按逐小时钳零口径，
  只需把 `metrics.rebound_kwh` 的求和改为 `gross_excess`（代码集中在
  `app/service.py` 的 `compute_accounting`）。
- 所有输出四舍五入到 6 位小数；演示数据均为整数，结果无浮点歧义。

### 2.6 待核（不出数）

满足任一条件即 `status="pending_verification"` 且 `metrics=null`：

- 活动日的活动/恢复窗口内任一 UTC 小时没有生效实测（`missing_actuals`）；
- 合格基准日少于 5 个（`insufficient_baseline_days`）。

待核查询同样会持久化一条 `accounting_runs` 记录，便于追溯。

### 2.7 报数、复核与一致性状态机

```
POST /readings (initial|supplement)          缺小时 -> 直接生效（version=1）
POST /corrections                             已有小时 -> 生成 correction(pending)
                                                并立即把 hourly_readings 指向新值
                                                （进入“当前已提交数据”，临时参与核算）
POST /reviews/{id}/approve                    -> approved，新值保持生效
POST /reviews/{id}/reject                    -> rejected，生效值还原为 prev_report 原报告
```

- 报数流水 `reading_reports` 只追加、不修改历史值；退回的更正与原数据都保留可查
  （`GET /api/v1/reports`）。
- 同一 `(site_id, hour)` 同时只允许一笔 `pending` 更正（否则 409），保证退回时
  还原目标唯一；不同小时/场地的补报与复核可任意交错。
- 每次核算在一个 SQLite `BEGIN` 读事务内完成全部读取，SQLite 快照隔离保证
  “同一次查询只按同一份已提交数据核算”；响应含 `data_revision`（全局数据版本，
  每次写入 +1）与 `snapshot_hash`（所用生效行+窗口+基准日的 sha256）。
- 每次核算写入 `accounting_runs`（状态、哈希、版本、完整结果 JSON），
  `GET /api/v1/accounting/runs/{run_id}` 可回放当次结果。

> 语义取舍：更正提交后即作为当前提交数据参与核算、复核退回再还原原数——这是对
> “改报被退回后仍按原数据出数”最直接的可观测实现（走查中可看到 53 → 43 的回转）。
> 如果业务规定“复核通过前更正一律不生效”，把 `submit_correction` 中
> `hourly_readings` 的更新移到 `approve` 分支即可，其余流程不变。

---

## 3. 目录结构

```
/workspace
├── app/
│   ├── main.py          # FastAPI 路由、异常信封、生命周期建表
│   ├── config.py        # 环境变量与口径常量
│   ├── db.py            # SQLite 连接、schema、事务、revision
│   ├── timeutil.py      # UTC 整点解析/枚举、工作日
│   ├── schemas.py       # Pydantic 请求模型与校验
│   ├── errors.py        # ApiError -> 400/404/409
│   ├── service.py       # 窗口截断、基准选择、核算公式、报数/复核状态机
│   └── demo.py          # 固定示范场景（PARK-01/02/03，单一事实来源）
├── scripts/
│   ├── reproduce.sh         # 补报前后 + 复核交错的 curl 走查（18 个请求）
│   ├── verify_reproduce.py  # 对响应证据做 38 项断言
│   ├── jget.py              # shell 用 JSON 点路径取值
│   └── seed_demo.py         # 不走 HTTP 直接载入示范数据
├── tests/               # 19 个 pytest（窗口/基准/数学/API 全链路）
├── docs/reproduce-output/  # 真实运行保存的响应 JSON、完整日志、pytest/compose 证据
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── pyproject.toml
└── Makefile
```

---

## 4. 启动

### 4.1 Docker Compose（交付方式）

```bash
# 在 /workspace 下
docker compose up -d --build
docker compose ps                 # 健康检查通过后
curl -s http://localhost:8000/health
# 打开交互式文档： http://localhost:8000/docs

# 可重现补报前后结果（在宿主机执行，需要 curl 与 python3）
bash scripts/reproduce.sh

docker compose logs -f api
docker compose down               # 停止并移除容器；数据卷 park_peak_accounting_data 保留
docker compose down -v            # 连 SQLite 数据卷一起删除（下次为空库）
```

容器内：

- 镜像 `python:3.11-slim` + 固定依赖（`requirements.txt` 全部 pinned）；
- 数据库路径 `DB_PATH=/data/accounting.db`，由命名卷 `park_peak_accounting_data` 持久化；
- `ENABLE_DEMO_ENDPOINTS=1` 开放 `POST /api/v1/admin/load-demo`（仅重置三个
  示范场地，幂等）；生产可设为 `0`，改用 `python scripts/seed_demo.py` 初始化；
- 自带 `HEALTHCHECK`（标准库 urllib，不依赖 curl）。

> 本构建环境没有 Docker 守护进程，因此镜像未在本机实际构建；已用官方
> Docker CLI v27.5.1 + Compose v2.32.4 执行 `docker compose config` 校验通过
> （证据 `docs/reproduce-output/docker-compose-config.yml`），并用同一 Python 3.11
> 与同一组 pinned 依赖在 venv 中真实启动 uvicorn 完成全部试跑。

### 4.2 本地虚拟环境

```bash
uv venv .venv --python /usr/bin/python3.11
uv pip install --python .venv/bin/python -r requirements.txt

# 启动（二选一）
make run
# 或
DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000

# 测试
.venv/bin/python -m pytest tests/ -q
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DB_PATH` | `./data/accounting.db` | SQLite 文件路径（容器内 `/data/accounting.db`） |
| `ENABLE_DEMO_ENDPOINTS` | `0` | 是否开放 `/api/v1/admin/load-demo` |
| `BASELINE_LOOKBACK_DAYS` | `400` | 基准日倒序扫描上限 |

---

## 5. 可重现：补报前后的 API 请求与结果

一键脚本：`bash scripts/reproduce.sh`（默认 `BASE_URL=http://127.0.0.1:8000`）。
脚本先 `POST /api/v1/admin/load-demo` 把数据重置为固定场景，因此**任意重复运行
结果一致**；每个响应原样写入 `docs/reproduce-output/`，末尾自动执行
`scripts/verify_reproduce.py`（本次实测 **38 项断言全部 PASS**）。

### 5.1 示范场景（固定数据）

- 场地 `PARK-01`，活动 `ACT-20261118-PARK01-MAIN`：UTC `2026-11-18（周三）10:00–12:00`，
  恢复 `12:00–14:00`（满 2 小时，无后续活动/日界截断），对应小时 `{10,11,12,13}`。
- 五个基准日（最近在前）：`2026-11-17(周二)、11-16(周一)、11-13(周五)、11-12(周四)、11-11(周三)`，
  逐小时均值分别为 `100 / 120 / 90 / 80 kWh`（每个基准日的 5 个确定性取值见
  `app/demo.py`，均值均为整数）。
- 活动日实测初始只有 `10=70、12=100、13=92`，**故意缺 `11:00` 小时**。

### 5.2 补报前查询 → 待核，不出数

```bash
curl -s http://localhost:8000/api/v1/sites/PARK-01/activities/ACT-20261118-PARK01-MAIN/accounting \
  | python3 -m json.tool
```

关键响应（完整文件 `docs/reproduce-output/02-before-supplement.json`）：

```json
{
  "status": "pending_verification",
  "pending_reasons": [
    {"code": "missing_actuals",
     "message": "活动/恢复时段有 1 个 UTC 整点缺少已提交实测电量，需补报后核算"}
  ],
  "missing_actual_hours": ["2026-11-18T11:00:00Z"],
  "baseline": {
    "used_days": ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"],
    "hourly_mean_kwh": {"10": 100.0, "11": 120.0, "12": 90.0, "13": 80.0}
  },
  "metrics": null
}
```

### 5.3 补报缺失的 11:00 小时

```bash
curl -s -X POST http://localhost:8000/api/v1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "site_id": "PARK-01",
    "hour": "2026-11-18T11:00:00Z",
    "kwh": 85.0,
    "report_type": "supplement",
    "submitted_by": "reproduce-script",
    "note": "补报 2026-11-18 11:00 UTC 缺失小时电量"
  }'
```

### 5.4 补报后查询 → 削峰 65 / 反弹 22 / 净削减 43

```bash
curl -s http://localhost:8000/api/v1/sites/PARK-01/activities/ACT-20261118-PARK01-MAIN/accounting \
  | python3 -m json.tool
```

逐小时账（`docs/reproduce-output/04-after-supplement.json`）：

| UTC 小时 | 窗口 | 基准 | 实测（补报后） | 计入项 |
| --- | --- | ---: | ---: | ---: |
| 2026-11-18 10:00 | 活动 | 100 | 70 | 削峰项 +30（基准−实测） |
| 2026-11-18 11:00 | 活动 | 120 | **85（补报）** | 削峰项 +35 |
| 2026-11-18 12:00 | 恢复 | 90 | 100 | 反弹项 +10（实测−基准） |
| 2026-11-18 13:00 | 恢复 | 80 | 92 | 反弹项 +12 |

```json
{
  "status": "computed",
  "baseline": {"used_days": ["2026-11-17", "2026-11-16", "2026-11-13",
                             "2026-11-12", "2026-11-11"],
               "hourly_mean_kwh": {"10": 100.0, "11": 120.0, "12": 90.0, "13": 80.0}},
  "metrics": {
    "peak_shaving_kwh": 65.0,
    "rebound_kwh": 22.0,
    "net_reduction_kwh": 43.0,
    "rebound_gross_excess_kwh": 22.0
  }
}
```

核算：削峰 `(100−70)+(120−85)=65`；反弹 `(100−90)+(92−80)=22`；净削减 `65−22=43 kWh`。

### 5.5 补报与复核交错、改报退回还原（脚本继续执行的序列）

```bash
# 更正 10 点 70 -> 60（提交即进入当前数据）-> 净削减变为 53
curl -s -X POST http://localhost:8000/api/v1/corrections -H 'Content-Type: application/json' \
  -d '{"site_id":"PARK-01","hour":"2026-11-18T10:00:00Z","kwh":60.0,"submitted_by":"operator-li"}'
# 用上一步返回的 report_id 复核退回
curl -s -X POST http://localhost:8000/api/v1/reviews/<report_id>/reject \
  -H 'Content-Type: application/json' \
  -d '{"reviewed_by":"reviewer-zhou","reason":"复核退回：维持原值 70 kWh"}'
# 再查 -> 10 点恢复 70，净削减回到 43（08-after-reject.json）

# 更正恢复小时 12 点 100 -> 105 并复核通过 -> 反弹 27、净 38（11-after-approve.json）
```

实测数字链：补报前 `待核(null)` → 补报后 **43** → 更正待复核期间 **53**
→ 退回后 **43** → 第二笔更正通过后 **38**。

### 5.6 截断与基准不足场景（同一脚本自动查询）

| 活动 | 规则验证 | 恢复小时 | 削峰 | 反弹 | 净 |
| --- | --- | --- | ---: | ---: | ---: |
| PARK-02 `ACT-...-MORNING`（09–11，下一场 12 点） | 被下一场截断 | `11:00` 仅 1 小时 | 45 | 5 | **40** |
| PARK-02 `ACT-...-NOON`（12–13） | 满 2 小时 | `13:00,14:00` | 18 | 17 | **1** |
| PARK-02 `ACT-...-NIGHT`（22–23） | 被 UTC 当日结束截断 | `23:00` 仅 1 小时 | 15 | 5 | **10** |
| PARK-03 `ACT-20261118-PARK03-MAIN` | 仅 3 个合格基准日 | — | 不出数 | 不出数 | `pending_verification` |

证据文件：`docs/reproduce-output/12-park02-morning.json`、`13-...noon.json`、
`14-...night.json`、`15-park03-short-baseline.json`；完整请求/响应日志
`docs/reproduce-output/reproduce.run.log`（2203 行）。

---

## 6. API 参考（前缀 `/api/v1`，交互式文档 `/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查、当前 `dataset_revision`、演示接口开关 |
| GET | `/` | 服务信息与口径摘要 |
| POST | `/sites` | 创建场地 `{site_id, name?}`（201；重复 409） |
| GET | `/sites` | 场地列表（含活动数/读数小时数） |
| GET | `/sites/{site_id}` | 场地详情（不存在 404） |
| POST | `/activities` | 创建整点活动 `{site_id, activity_date, start_hour, end_hour, activity_id?, note?}` |
| GET | `/activities?site_id=&activity_date=` | 活动列表 |
| GET | `/activities/{activity_id}` | 活动详情（含派生 `hours`/`start_at`/`end_at`） |
| DELETE | `/activities/{activity_id}` | 删除活动 |
| POST | `/readings` | 首次上报/补报 `{site_id, hour(UTC整点), kwh≥0, report_type:"initial"\|"supplement", ...}`；小时已有值时 409 |
| POST | `/readings/bulk` | 批量上报（单事务原子，最多 2000 条） |
| GET | `/readings?site_id=&start=&end=` | 当前生效小时电量（含报告种类/复核状态） |
| POST | `/corrections` | 对已有小时提更正（生成 pending 改报并临时生效；缺小时 409；有待复核 409） |
| POST | `/reviews/{report_id}/approve` | 复核通过 |
| POST | `/reviews/{report_id}/reject` | 复核退回（还原原数据），body 可带 `reason` |
| GET | `/reports?site_id=&hour=&state=` | 报数流水（`state=none/pending/approved/rejected`） |
| GET | `/reviews?state=pending&site_id=` | 待复核改报列表 |
| GET | `/sites/{site_id}/activities/{activity_id}/accounting` | **主核算接口**（落库 run） |
| GET | `/accounting?site_id=&activity_id=` | 同上，查询参数形式 |
| GET | `/sites/{site_id}/accounting` | 按场汇总全部活动（单快照、不落库；明细 `data_revision` 一致，并发写入不致 404/混用） |
| GET | `/accounting/runs?site_id=&limit=` | 历史核算记录 |
| GET | `/accounting/runs/{run_id}` | 回放某次核算完整结果 |
| POST | `/admin/load-demo` | 重置并载入固定示范场景（需 `ENABLE_DEMO_ENDPOINTS=1`） |

错误响应统一信封：`{"error": {"code": "...", "message": "...", "details": {...}}}`，
状态码 `400`（领域参数非法）/`404`（不存在）/`409`（冲突：重叠、重复、已有待复核等）/
`422`（请求体校验失败）/`403`（演示接口未启用）。

核算响应关键字段：`status`、`pending_reasons`、`activity`、`windows.activity`、
`windows.recovery`（含 `truncated_by`）、`baseline.used_days` / `hourly_mean_kwh` /
`series`、`hourly_detail[]`（每小时基准/实测/窗口/计入项/来源报告）、`metrics`、
`missing_actual_hours`、`baseline_shortfall`、`data_revision`、`snapshot_hash`、
`accounting_run_id`、`computed_at`。

---

## 7. 数据模型（SQLite）

```
sites(site_id PK, name, created_at)
response_activities(activity_id PK, site_id FK→sites ON DELETE CASCADE,
                    activity_date, start_hour[0..23], end_hour[1..24],
                    CHECK(start_hour<end_hour), note, created_at)
reading_reports(report_id PK, site_id FK, hour(UTC键), kwh≥0,
                report_kind[initial|supplement|correction],
                review_state[none|pending|approved|rejected],
                prev_report_id FK→reading_reports,
                submitted_by, note, submitted_at,
                reviewed_by, reviewed_at, review_note)
hourly_readings((site_id,hour) PK, kwh,
                effective_report_id FK→reading_reports ON DELETE CASCADE,
                version, updated_at)        -- 每小时当前已提交生效值
accounting_runs(run_id PK AUTOINCREMENT, site_id, activity_id, status,
                snapshot_hash, data_revision, request_json, result_json, created_at)
meta(key PK, value)                        -- dataset_revision
```

并发：写入使用 `BEGIN IMMEDIATE` 串行化“校验+写入”；SQLite WAL + `busy_timeout=30s`；
外键开启。读核算（含按场汇总）在单个延迟读事务内完成，事务首次读建立快照，
保证一次查询内活动清单、下一场活动、基准日与生效电量同属一份已提交数据；
连接以 `check_same_thread=False` 创建，配合每请求独立连接与服务层显式事务，
允许 FastAPI 线程池在不同工作线程中使用/关闭连接。

---

## 8. 测试与实测结果

```bash
$ .venv/bin/python -m pytest tests/ -q
29 passed, 1 warning
```

覆盖：UTC 整点解析与非法输入；恢复期四种截断（满 2h / 下一场 / 相邻零时长 / 日界，
含跨午夜）；基准日五规则（周末、当日有活动、齐报、最近五个、扫描计数）；
带负项的反弹符号约定与快照哈希稳定性；活动重叠 409 与首尾相接放行；
补报前后 HTTP 全链路数字；更正 pending→退回还原→再更正通过；
PARK-02 三种截断与 PARK-03 基准不足；批量原子性；补报/复核跨场地交错；
核算 run 落库与回放；校验/404/409 信封；**按场汇总单快照并发一致性**
（查询中并发改报/退回/活动增删时，明细 `data_revision` 恒一致、不 404、
不落库，写入停止后下一次查询整体可见）与单场入口留档回放不变。

```bash
$ bash scripts/reproduce.sh
... 断言通过 38 项；失败 0 项。 ✅ 全部关键数字与状态符合预期。

$ make concurrent-check   # 真实 uvicorn 上多线程并发写入 + 汇总查询
... 并发期间每次汇总均为 200，且全部明细 data_revision 一致
    写入停止后的下一次查询整体使用最新已提交数据
    汇总接口只读，未写入 accounting_runs
```

另有 `docker compose config` 校验退出码 0（证据
`docs/reproduce-output/docker-compose-config.yml`），全部 Python 文件
`compileall` 通过，服务 `/docs` 与 `/openapi.json` 正常（19 路径）。

交付核对清单与环境限制见 **[`DELIVERY.md`](DELIVERY.md)**。

---

## 9. 已知边界 / 未完成项

1. **本环境无 Docker 守护进程**，未实际 `docker build`/`compose up` 镜像；
   已用 compose 配置校验 + 同版本依赖本地 uvicorn 全量试跑替代验证。在有 Docker
   的环境执行 `docker compose up -d --build` 即可（Dockerfile 仅用官方 slim 镜像
   与 pinned wheels，无系统依赖）。
2. 时间/工作日固定按 **UTC 日历**口径（任务明确数据为 UTC）；未实现站点级本地时区。
3. 未做认证/多租户/权限；接口面向内网核算工具与脚本。
4. 未提供前端页面（提供 Swagger UI 与 curl 脚本作为交互界面）。
5. 反弹口径采用逐小时 `实测−基准` 带符号累计；若业务要求逐小时 `max(0, …)` 钳零，
   调整 `service.py` 中 `rebound_kwh` 一行求和即可（已同时输出毛额字段便于切换）。
6. 更正采用“提交即临时生效、退回还原”的状态机；若要求“复核通过才生效”，
   调整 `submit_correction`/`review_report` 的指针更新时机（见 2.7）。
7. 基准日回溯上限 400 个日历日（可由 `BASELINE_LOOKBACK_DAYS` 调整）；极端缺数
   场景会扫描到上限并报基准不足，而非无限回溯。
