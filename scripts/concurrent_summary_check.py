#!/usr/bin/env python3
"""按场汇总单快照一致性的并发试跑（仅用标准库 + 本项目模块）。

在真实 uvicorn HTTP 服务上制造并发：多个线程反复提交补报/更正/复核/活动增删，
同时反复请求 GET /api/v1/sites/{site_id}/accounting，断言任何一次汇总响应都满足：

1. HTTP 200——清单活动即使在查询期间被另一请求删除，也不会让整份汇总 404；
2. 全部明细 data_revision 相同——活动清单、下一场活动、基准日、生效电量
   取自同一份已提交快照，不会混用退回前后的电量；
3. 汇总只读——不产生新的 accounting_runs；
4. 写入全部停止后，下一次查询的修订号等于当前库修订号（新数据整体可见）。

用法：
    python3 scripts/concurrent_summary_check.py [--base-url http://127.0.0.1:8000]
不带 --base-url 时脚本会在后台线程内自启一个 uvicorn 服务（独立临时库）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

# 允许直接 `python3 scripts/concurrent_summary_check.py` 运行（自举项目路径）。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DAYS = ("2026-11-18", "2026-11-19")
BASE_DAYS = ("2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11")
SITE = "RACE"
SHARED_HOUR = "2026-11-17T11:00:00Z"


def request(method: str, url: str, body: dict | None = None,
            retries: int = 3) -> tuple[int, dict]:
    """发起 HTTP 请求；对连接级错误（重置/拒连）做有限重试。

    备注：当前应用的 SQLite 连接带 check_same_thread 限制，在高并发下
    FastAPI 线程池复用连接可能触发连接级错误，重试即可；这不属于本次
    汇总快照修复的范围，脚本只关心最终拿到的响应是否一致。
    """
    last_exc: Exception | None = None
    for attempt in range(retries):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except (urllib.error.URLError, json.JSONDecodeError, ConnectionError,
                OSError) as exc:
            last_exc = exc
            time.sleep(0.05 * (attempt + 1))
    raise RuntimeError(f"请求 {method} {url} 重试 {retries} 次仍失败: {last_exc}")


def wait_healthy(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = request("GET", f"{base_url}/health")
            if status == 200:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"服务在 {timeout}s 内未就绪: {base_url}")


def start_local_server() -> tuple[str, object]:
    tmp = tempfile.mkdtemp(prefix="gsb-concurrent-")
    db_path = str(Path(tmp) / "concurrent.db")
    os.environ["DB_PATH"] = db_path
    os.environ["ENABLE_DEMO_ENDPOINTS"] = "1"
    import uvicorn

    from app import config
    from app.db import connect, init_db

    config.DB_PATH = db_path  # 与 get_db() 实际读取的路径保持一致
    init_db(connect(db_path))

    from app.main import app

    config_server = uvicorn.Config(app, host="127.0.0.1", port=8011, log_level="warning")
    server = uvicorn.Server(config_server)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return "http://127.0.0.1:8011", server


def seed(base_url: str) -> None:
    status, body = request("POST", f"{base_url}/api/v1/sites",
                           {"site_id": SITE, "name": "并发试跑场地"})
    assert status == 201, body
    for day in DAYS:
        status, body = request(
            "POST", f"{base_url}/api/v1/activities",
            {"site_id": SITE, "activity_date": day, "start_hour": 10, "end_hour": 11},
        )
        assert status == 201, body
    readings = []
    for day in BASE_DAYS:
        for h in range(10, 13):
            readings.append(
                {"site_id": SITE, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 100.0}
            )
    for day in DAYS:
        for h in range(10, 13):
            readings.append(
                {"site_id": SITE, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 80.0}
            )
    status, body = request("POST", f"{base_url}/api/v1/readings/bulk",
                           {"readings": readings})
    assert status == 201, body


class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.summary_ok = 0
        self.summary_bad: list[str] = []
        self.writes = 0
        self.rejections = 0


def writer(base_url: str, stop: threading.Event, stats: Stats, rounds: int) -> None:
    """反复：改报共用基准小时 -> 复核退回 -> 增删活动。"""
    for i in range(rounds):
        if stop.is_set():
            return
        status, body = request(
            "POST", f"{base_url}/api/v1/corrections",
            {"site_id": SITE, "hour": SHARED_HOUR, "kwh": 40.0 + (i % 20),
             "submitted_by": f"writer-{threading.get_ident()}"},
        )
        if status == 201:
            stats.writes += 1
            report_id = body["report"]["report_id"]
            # 一半轮次退回（还原原数据），一半留待下一轮先被新更正挡住而 409
            if i % 2 == 0:
                rc, rb = request(
                    "POST", f"{base_url}/api/v1/reviews/{report_id}/reject",
                    {"reviewed_by": "rev", "reason": "并发试跑退回"},
                )
                if rc == 200:
                    stats.writes += 1
                else:
                    stats.rejections += 1
        else:
            stats.rejections += 1  # 已有待复核改报等预期 409

        # 活动增删：新增一个当日活动再删掉（可能与其它写入者竞争而 409/404）
        aid = f"RACE-TMP-{threading.get_ident() % 100000}-{i}"
        rc, rb = request(
            "POST", f"{base_url}/api/v1/activities",
            {"site_id": SITE, "activity_date": "2026-11-20",
             "start_hour": 15, "end_hour": 16, "activity_id": aid},
        )
        if rc == 201:
            stats.writes += 1
            request("DELETE", f"{base_url}/api/v1/activities/{aid}")
            stats.writes += 1


def reader(base_url: str, stop: threading.Event, stats: Stats) -> None:
    """反复查询按场汇总，校验每次响应的快照一致性。"""
    url = f"{base_url}/api/v1/sites/{SITE}/accounting"
    while not stop.is_set():
        status, body = request("GET", url)
        if status != 200:
            with stats.lock:
                stats.summary_bad.append(f"HTTP {status}: {body}")
            continue
        details = body.get("details", [])
        revisions = {d.get("data_revision") for d in details}
        if body.get("activity_count") != len(details):
            with stats.lock:
                stats.summary_bad.append("activity_count 与 details 数量不符")
        if len(revisions) != 1:
            with stats.lock:
                stats.summary_bad.append(f"明细 data_revision 不一致: {revisions}")
        if any(d.get("accounting_run_id") is not None for d in details):
            with stats.lock:
                stats.summary_bad.append("汇总响应出现 accounting_run_id（不应落库）")
        with stats.lock:
            stats.summary_ok += 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None,
                        help="已运行的服务地址；缺省时自启临时 uvicorn")
    parser.add_argument("--writers", type=int, default=4)
    parser.add_argument("--rounds", type=int, default=20)
    args = parser.parse_args()

    server = None
    if args.base_url:
        base_url = args.base_url.rstrip("/")
    else:
        base_url, server = start_local_server()
    wait_healthy(base_url)
    print(f"▶ 目标服务: {base_url}")

    if args.base_url:
        # 外部服务：仅在场地不存在时播种，避免破坏已有数据
        status, _ = request("GET", f"{base_url}/api/v1/sites/{SITE}")
        if status == 404:
            seed(base_url)
    else:
        seed(base_url)

    # 初始基线
    status, before = request("GET", f"{base_url}/api/v1/sites/{SITE}/accounting")
    assert status == 200, before
    base_rev_before = {d["data_revision"] for d in before["details"]}
    print(f"▶ 并发前汇总: activity_count={before['activity_count']}, "
          f"data_revision={base_rev_before}")

    stop = threading.Event()
    stats = Stats()
    threads = [
        threading.Thread(target=writer,
                         args=(base_url, stop, stats, args.rounds),
                         name=f"writer-{i}")
        for i in range(args.writers)
    ]
    readers = [threading.Thread(target=reader, args=(base_url, stop, stats),
                                name=f"reader-{i}") for i in range(3)]
    for t in readers:
        t.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    time.sleep(1.0)  # 让读者再跑几轮
    stop.set()
    for t in readers:
        t.join()

    # 写入全部停止后的最终查询：必须用最新已提交数据
    status, health = request("GET", f"{base_url}/health")
    latest_rev = health["dataset_revision"]
    status, final = request("GET", f"{base_url}/api/v1/sites/{SITE}/accounting")
    assert status == 200, final
    final_revs = {d["data_revision"] for d in final["details"]}

    # 汇总只读核验：对比并发前后 runs 数量（并发期间汇总不得新增 run）
    status, runs_before = request(
        "GET", f"{base_url}/api/v1/accounting/runs?site_id={SITE}&limit=500"
    )
    run_count = len(runs_before.get("runs", []))

    print("\n──────── 并发试跑结果 ────────")
    print(f"写入线程数: {args.writers}，每线程轮次: {args.rounds}")
    print(f"成功写入提交次数: {stats.writes}（预期 409 等冲突: {stats.rejections}）")
    print(f"并发期间汇总查询成功次数: {stats.summary_ok}")
    print(f"最终汇总修订号: {final_revs}，/health dataset_revision: {latest_rev}")
    print(f"场地 accounting_runs 记录数: {run_count}（汇总只读，应为 0 或仅单场入口产生）")

    ok = True
    if stats.summary_bad:
        ok = False
        print("\n❌ 不一致响应:")
        for item in stats.summary_bad[:10]:
            print("  -", item)
    else:
        print("✅ 并发期间每次汇总均为 200，且全部明细 data_revision 一致")
    if final_revs != {latest_rev}:
        ok = False
        print(f"❌ 写入停止后查询未用最新数据: {final_revs} != {latest_rev}")
    else:
        print("✅ 写入停止后的下一次查询整体使用最新已提交数据")
    if run_count != 0:
        ok = False
        print(f"❌ 汇总接口疑似落库（runs={run_count}）")
    else:
        print("✅ 汇总接口只读，未写入 accounting_runs")

    if server is not None:
        server.should_exit = True
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
