# 交付说明（DELIVERY）

本次任务：修复按场汇总接口 `GET /api/v1/sites/{site_id}/accounting` 的两个
并发一致性缺陷——(1) 有人退回两场活动共用基准小时的改报时，汇总可能混用
退回前后电量；(2) 清单中的活动在查询过程中被删除时，整份汇总返回 404。
本文记录修复内容、交付前核对与关键操作试跑的**实测结果**、以及未完成/受限项。
原始功能与口径见 [`README.md`](README.md)。

## 1. 缺陷根因

旧实现（`app/main.py::accounting_for_site`）先读一次活动清单，再对每场活动
分别调用 `service.compute_accounting(..., persist=False)`；而每次
`compute_accounting` 各自开启/提交一个**独立的读事务**。SQLite 读事务只在
该事务内提供一致快照，于是：

- 汇总进行中若另一请求提交了补报/更正/复核退回/活动增删，后几场活动会在
  **新的数据库状态**上核算，与前几场分属不同 `data_revision`，造成退回前后
  电量混用（同一份汇总里各明细 `data_revision` 不一致）；
- 若清单里的某场活动在其轮到核算前被另一请求删除，`compute_accounting`
  找不到活动即抛 `NotFoundError`，整份汇总返回 404。

## 2. 修复内容（改动文件）

| 文件 | 改动 |
| --- | --- |
| `app/service.py` | 把原 `compute_accounting` 拆为三段：`_load_accounting_snapshot`（在调用方事务内只读加载单场全部数据）、`_assemble_accounting_result`（纯计算组装，不碰库）、`compute_accounting`（单场入口：独立读事务 + 可选落库，行为不变）。**新增 `compute_site_accounting`**：整场全部活动的清单读取与逐场快照加载放在**同一个延迟读事务**内，提交后再统一做纯计算。 |
| `app/main.py` | 按场汇总路由改为直接调用 `service.compute_site_accounting`，删除原来的「清单 + 循环独立核算」。响应字段与形状完全不变。 |
| `app/db.py` | 连接增加 `check_same_thread=False`。这是修复并发试跑时发现的**既有**隐患：FastAPI 线程池可能在不同工作线程关闭同一请求连接，触发 `SQLite objects created in a thread can only be used in that same thread`。连接为 autocommit + 服务层显式 `BEGIN/COMMIT`、每请求独立，关闭该检查不改变事务语义。 |
| `tests/test_site_summary.py`、`tests/test_site_summary_http.py` | 新增 10 个回归用例（服务层 5 + HTTP 层 5）。 |
| `scripts/concurrent_summary_check.py` | 新增并发一致性试跑脚本（标准库，可自启内嵌 uvicorn 或打外部服务）。 |
| `Makefile` / `README.md` | 增加 `concurrent-check` 目标与并发一致性说明、更新测试数。 |

### 2.1 一致性保证如何落实

- **同一份已提交数据**：`compute_site_accounting` 用一个 `BEGIN` 读事务包裹
  「场地校验 → 活动清单 → 每场 `_load_accounting_snapshot`（含下一场活动、
  基准日筛选、生效电量）」。SQLite 事务内首次读即固定快照，事务期间其它连接
  提交的写入对本事务整体不可见。
- **明细 `data_revision` 一致**：修订号在同一事务内读取，恒定不变；函数末尾
  另有断言兜底（理论上不可达的不一致会直接报错而非返回脏数据）。
- **删除不 404**：活动 ID 清单在快照内固定，即使活动随后被另一请求删除，
  快照内仍能读到该行，本次汇总正常返回；删除在事务提交后的下一次查询生效。
- **写入仍可在汇总返回前提交**：读事务只取读快照、不持写锁；`BEGIN IMMEDIATE`
  写事务照常提交（WAL 下读写不互斥），试跑中写入与汇总查询全程并发成功。
- **查询只读**：汇总不写 `accounting_runs` 或任何业务表；纯计算移到事务外。
- **下一次查询用新数据**：读事务提交后连接回到 autocommit，后续请求读到最新
  已提交状态（实测修订号随每次写入正确推进）。
- **单场入口不变**：两个单场入口（路径形式与 `/api/v1/accounting` 查询参数
  形式）仍各自落一条 run，新旧 run 均可按 `run_id` 回放，回放保留当时的
  `data_revision` 与 `snapshot_hash`。

## 3. 交付前核对与试跑（本会话真实执行）

| 核对/试跑项 | 命令 | 实测结果 |
| --- | --- | --- |
| 依赖准备 | 系统无 pip/uv，用 `get-pip.py` 在 `.venv` 引导后按 `requirements.txt` 安装 pinned 版本 | fastapi 0.115.6 / pydantic 2.10.4 / pytest 8.3.4 / httpx 0.28.1 |
| 全量测试 | `.venv/bin/python -m pytest tests/ -q` | **29 passed**（原 19 + 新增 10），1 个第三方 DeprecationWarning |
| 语法编译 | `python -m compileall app scripts tests` | 通过，无错误 |
| 既有走查无回归 | 对真实 uvicorn 运行 `BASE_URL=... bash scripts/reproduce.sh` | 退出码 0，**38 项断言全过**；补报 43、更正 53、退回 43、通过 38，PARK-02/03 场景不变 |
| 并发一致性（内嵌服务） | `python scripts/concurrent_summary_check.py --writers 6 --rounds 30` | 187 次写入提交、350 次汇总查询，**0 次 404、0 次修订号混用、0 次落库**；停止后查询修订号与 `/health` 一致 |
| 并发一致性（外部服务） | `... --base-url http://127.0.0.1:8012 --writers 4 --rounds 25` | 101 次写入、379 次汇总，全部 200 且明细修订号一致；服务端日志 Traceback/5xx 计数 **0** |
| 退回共用基准改报竞态 | 30 个并发汇总 + 对共用基准小时 `/reviews/{id}/reject` | 30 份汇总**无一份混用**：每份内部两场值与修订号一致，整体只出现退回前(77.7)/退回后(100.0)两种干净快照 |
| 活动删除竞态 | 30 个并发汇总 + `DELETE /activities/{id}` + 新增活动 | 30 份汇总 **404 份数 0、修订号不一致 0**；下一次查询反映删除与新增 |
| 响应格式不变 | 对比汇总顶层与 summary 条目键 | 顶层仍为 `site_id/activity_count/accounting/details`；条目六字段不变，`accounting_run_id` 恒为 `null` |
| 单场入口留档回放 | 两个单场入口各查一次，再 `GET /accounting/runs/{id}` | 各落一条 run（id 递增），两条均能回放且保留各自修订号/快照哈希 |
| Compose 配置 | YAML 解析 + 既有 `docker compose config` 产物 | YAML 合法；本环境无 docker 守护进程，未实际构建镜像（见第 5 节） |

## 4. 关键 API 请求（可直接试跑）

```bash
# 0) 启动（二选一）
docker compose up -d --build                       # 容器方式
DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000   # 本地方式

# 1) 自动化并发试跑（自启临时服务，含退回改报 + 活动增删竞态）
make concurrent-check
#   或对已运行服务：
python scripts/concurrent_summary_check.py --base-url http://127.0.0.1:8000

# 2) 手工：退回两场共用基准小时改报的竞态
curl -X POST "$B/api/v1/corrections" -H 'Content-Type: application/json' \
  -d '{"site_id":"RACE","hour":"2026-11-17T11:00:00Z","kwh":77.7}'
for i in $(seq 1 30); do curl -sS "$B/api/v1/sites/RACE/accounting" -o /tmp/s_$i.json & done
curl -X POST "$B/api/v1/reviews/$RID/reject" -H 'Content-Type: application/json' \
  -d '{"reviewed_by":"rev","reason":"退回还原"}'; wait

# 3) 手工：汇总进行中删除活动（旧实现会 404，现返回 200 快照）
for i in $(seq 1 30); do curl -sS "$B/api/v1/sites/RACE/accounting" -o /tmp/d_$i.json & done
curl -X DELETE "$B/api/v1/activities/$ACTIVITY_ID"; wait

# 4) 既有端到端走查（补报/更正/退回/截断/基准不足，38 项断言）
bash scripts/reproduce.sh
```

## 5. 未完成项 / 限制

1. **本机仍无 Docker 守护进程**（无 dockerd/podman），未实际执行
   `docker compose build/up`。已做的替代验证：`docker-compose.yml` YAML
   解析合法、与仓库既有 `docker compose config` 校验产物一致；应用在与
   Dockerfile 同版本的 Python 3.11 + pinned 依赖 venv 中，以 uvicorn 真实
   进程跑通全部测试与并发试跑。在有 Docker 的环境执行
   `docker compose up -d --build` 后，`make concurrent-check` 与
   `bash scripts/reproduce.sh` 可直接复验。
2. 并发试跑脚本通过在服务层快照读取点注入「独立连接写入」来确定性地复现
   竞态（单测），并在真实 HTTP 服务上用多线程制造随机并发（脚本/手工 curl）；
   未引入专门的故障注入框架或负载压测工具。
3. `check_same_thread=False` 是为保证「汇总返回前写入仍可提交」所做的最小
   加固；连接依旧每请求独立、事务边界由服务层显式控制，未引入连接池或跨请求
   共享连接。若未来引入真正的连接池，需要重新评估线程归属。
4. 既有的时区（UTC 日界）、反弹带符号求和、更正「提交即临时生效」等口径本次
   未改动，仍以 README/DELIVERY 旧版说明为准。
5. 未执行 `git commit`（按约定仅在用户明确要求时提交）。
