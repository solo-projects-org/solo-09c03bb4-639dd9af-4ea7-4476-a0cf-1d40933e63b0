# 交付说明（DELIVERY）

任务：园区削峰响应后，核算扣除用电反弹的**净削减电量**。本文记录交付内容、
交付前核对与关键操作试跑的**实测结果**、以及未完成/受限项。详细口径与 API
见 [`README.md`](README.md)，可重现证据见 [`docs/reproduce-output/`](docs/reproduce-output/)。

## 1. 已实现功能（对照需求逐条）

1. **FastAPI 核算服务**：`app/main.py`，19 个路由，统一错误信封
   （400/404/409/422/403），Swagger `/docs` 与 `/openapi.json` 实测 200。
2. **SQLite 持久化（可补报、更正的 UTC 小时电量）**：
   - `reading_reports`：报数事件流水（`initial/supplement/correction`，
     复核状态 `none/pending/approved/rejected`，`prev_report_id` 链）；
   - `hourly_readings`：每个 `(site_id, hour)` 的当前生效值与版本；
   - `accounting_runs`：每次核算的状态、快照哈希、数据版本与完整结果；
   - `meta.dataset_revision`：全局数据版本；WAL + 外键 + `BEGIN IMMEDIATE` 写事务。
3. **整点响应活动约束**：整点、同 UTC 日（`0≤start<end≤24`）、同场半开区间
   不重叠（首尾相接允许）；非法/重叠分别返回 400/409，并有测试。
4. **按场核算**：主接口按 `site+activity`；另有按场汇总接口返回该场全部活动。
5. **恢复期规则**：活动结束起最多 2 小时；被同场当日下一场活动截断（含相邻
   零小时情形）或被 UTC 当日结束截断；响应明确给出 `hours/duration/
   boundary_limit/truncated_by`。
6. **基准日规则**：活动∪恢复对应小时共用基准；自活动日前倒序取最近 5 个
   “工作日（周一至周五）+ 该场当日无响应 + 对应小时齐报”的日期；逐小时
   算术均值；响应附 `used_days`（基准日）、各日取值序列与均值。
7. **三项电量公式**：削峰 `Σ(基准−实测)`（活动期）、反弹 `Σ(实测−基准)`
   （恢复期，带符号累计，另附逐小时正超出毛额）、净削减 `削峰−反弹`。
8. **待核机制**：缺实测或基准日不足 5 个 → `pending_verification`、
   `metrics=null`、给出原因码与缺失明细；待核查询同样落库。
9. **补报/复核交错与一致性**：补报、更正、复核均为独立事务；同一小时同时
   仅一笔待复核改报；核算在单个 SQLite 读快照内完成，回传
   `data_revision`/`snapshot_hash` 并持久化 run，可按 run_id 回放；
   **更正被退回后生效值还原为原报告，按原数据出数**（实测 53→43 回转）。
10. **Docker Compose 启动**：`Dockerfile`（python:3.11-slim + pinned
    requirements + 健康检查）、`docker-compose.yml`（端口 8000、命名卷
    `/data`、健康检查、重启策略）、`.dockerignore`、`Makefile`。
11. **可重现补报前后 API 请求**：`scripts/reproduce.sh`（18 个 curl 请求，
    先重置固定场景）+ `scripts/verify_reproduce.py`（38 项断言）+
    `docs/reproduce-output/` 下 18 份真实响应 JSON、2203 行完整请求日志、
    pytest 日志与 compose 配置校验产物。
12. **自动化测试**：`tests/` 4 个文件 19 个用例，全部通过。

## 2. 交付前核对与试跑（均为本会话真实执行）

| 核对/试跑项 | 命令 | 实测结果 |
| --- | --- | --- |
| 依赖安装 | `uv venv .venv --python /usr/bin/python3.11 && uv pip install -r requirements.txt` | 成功；fastapi 0.115.6 / pydantic 2.10.4 / pytest 8.3.4 / sqlite 3.40.1 |
| 全量测试 | `.venv/bin/python -m pytest tests/ -q` | **19 passed**（日志 `docs/reproduce-output/pytest.log`） |
| 语法编译 | `python -m compileall app scripts tests` | `compileall OK` |
| 启动服务 | `DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000` | `Application startup complete`，`GET /health` 200 |
| 补报前后走查 | `bash scripts/reproduce.sh` | 退出码 0；**断言通过 38 项、失败 0**；证据落盘 |
| 关键数字复核 | 对 `02/04/08/11/12/13/14/15` JSON 用 jq 核对 | 补报前 `pending`；补报后 65/22/**43**；更正期 53；退回后 43；通过后 38；PARK-02 净 40/1/10；PARK-03 待核（3 基准日） |
| 错误路径探针 | curl 非法小时/倒序时段/缺参/未知资源/删除不存在 | 400 统一信封、422、404 信封；服务日志 `Traceback/5xx` 计数为 **0** |
| OpenAPI | `GET /openapi.json`、`/docs` | 19 个路径全部注册；`/docs` HTTP 200 |
| Compose 校验 | 官方 docker CLI 27.5.1 + compose v2.32.4 `docker compose config` | 退出码 **0**，渲染配置存 `docs/reproduce-output/docker-compose-config.yml` |
| 健康检查命令 | Dockerfile 中 urllib 一行命令对运行中服务执行 | 退出码 0 |
| 工作区核对 | `git status` / 文件清单 | 仅新增项目文件；`.venv/`、`data/`、`__pycache__/`、`.pytest_cache/` 均被 `.gitignore` 排除 |

### 2.1 补报前后结果（同一固定数据集，可任意重放）

```
补报前 GET .../ACT-20261118-PARK01-MAIN/accounting
  → status=pending_verification, missing=["2026-11-18T11:00:00Z"], metrics=null
POST /readings 补报 11:00 = 85 kWh (report_type=supplement)
补报后 GET ...
  → baseline_days=[2026-11-17, 11-16, 11-13, 11-12, 11-11]
  → peak_shaving=65.0  rebound=22.0  net_reduction=43.0 kWh
```

复核交错链：更正 10 点→60（待复核、临时生效）净 **53** →
`/reviews/{id}/reject` 退回、10 点还原 70 → 净 **43** →
更正 12 点→105 并 approve → 反弹 27、净 **38**。

截断场景：PARK-02 上午场恢复仅 `11:00`（被 12 点下一场截断，净 40）、
中午场恢复 `13:00/14:00` 满 2 小时（净 1）、夜场恢复仅 `23:00`（UTC 日界截断，净 10）；
PARK-03 仅 3 个合格基准日 → 待核不出数。

## 3. 改动清单（均在 `/workspace`，当前未提交 git）

- 新增：`app/`（8 个模块，约 1.6k 行含注释）、`tests/`（4 文件 19 用例）、
  `scripts/`（4 个脚本）、`docs/reproduce-output/`（22 份证据）、
  `README.md`、`DELIVERY.md`、`Dockerfile`、`docker-compose.yml`、
  `.dockerignore`、`.gitignore`、`requirements.txt`、`pyproject.toml`、`Makefile`。
- 初始提交 `add7bfa` 为空树归档，未修改任何既有文件；工作区原有内容为空。
- 未执行 `git commit`（按约定仅在用户明确要求时提交）；如需提交可告知，
  我会在 `main` 上按规范附加 Co-Authored-By 行。

## 4. 未完成项 / 限制 / 需业务确认的口径

1. **未在本机实际构建/运行 Docker 镜像**：该环境无 `docker` 守护进程
   （无 dockerd/podman/rootless 工具）。已完成的替代验证：`docker compose config`
    schema 校验通过；依赖按 `requirements.txt` 同一组 pinned 版本装在
   Python 3.11 venv 中并真实跑通 uvicorn、19 项测试与 18 请求走查。
   在具备 Docker 的环境执行 `docker compose up -d --build` 应可直接启动；
   若构建环境无法访问 PyPI，需改为内网镜像源（Dockerfile 中
   `pip install` 可加 `-i`）。
2. **时区口径**：按任务“UTC 小时电量”的明确表述，日界与工作日均按 UTC
   日历判定；未实现园区本地时区（Asia/Shanghai）日界。若业务要求本地日，
   需为场地增加时区并在 `timeutil`/窗口/基准扫描处换算。
3. **反弹求和口径**：主口径为逐小时 `(实测−基准)` 带符号累计（与
   “净=削峰−反弹”代数一致，演示数据恢复小时全部超出，两种口径结果相同）；
   同时输出 `rebound_gross_excess_kwh`（逐小时钳零毛额）。若验收口径要求
   钳零，改 `app/service.py` 中一行求和即可。
4. **更正生效时机**：实现为“更正提交即进入当前已提交数据（临时），复核
   退回则还原原数”，以直接落实“退回后仍按原数据出数”；若平台流程要求
   “复核通过后更正才生效”，需把生效指针更新从 `submit_correction` 移到
   `approve` 分支（README 2.7 已注明）。
5. 无认证/授权/多租户、无前端页面、无异步任务；接口面向内网核算与脚本，
   Swagger 与 curl 脚本即为交互入口。
6. 基准日回溯上限 400 个日历日（可环境变量调整）；更早的合格日不会被无限
   扫描。演示库 `./data/accounting.db` 为本地试跑产物（已 gitignore），
   Docker 使用独立命名卷，互不影响。

## 5. 一键复现（交付环境）

```bash
# 方式 A：Docker Compose
docker compose up -d --build
bash scripts/reproduce.sh          # 宿主机需 curl + python3；自动断言 38 项

# 方式 B：本地
make venv && make test && make run &
bash scripts/reproduce.sh
```

预期末尾输出：`断言通过 38 项；失败 0 项。 ✅ 全部关键数字与状态符合预期。`
