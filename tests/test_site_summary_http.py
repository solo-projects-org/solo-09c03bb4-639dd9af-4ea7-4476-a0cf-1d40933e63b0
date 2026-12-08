"""按场汇总 HTTP 端到端回归：真实 FastAPI 路由 + TestClient。"""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path

from app import config, service
from app.db import connect, init_db
from app.main import API_PREFIX

DAY1 = "2026-11-18"
DAY2 = "2026-11-19"
BASE_DAYS = ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"]
SHARED_HOUR = 11
SHARED_BASELINE_HOUR = f"2026-11-17T{SHARED_HOUR:02d}:00:00Z"


def _fresh_db() -> str:
    tmp = tempfile.mkdtemp(prefix="gsb-summary-http-")
    db_path = str(Path(tmp) / "http.db")
    # config.DB_PATH 在导入时从环境变量固化，main.get_db() 读取的是它，
    # 因此切换测试库时必须同步更新两者，请求连接与并发连接才会打到同一文件。
    os.environ["DB_PATH"] = db_path
    config.DB_PATH = db_path
    init_db(connect(db_path))
    return db_path


def _seed(client) -> tuple[str, list[str]]:
    db_path = _fresh_db()
    site_id = f"H-{uuid.uuid4().hex[:10]}"
    r = client.post("/api/v1/sites", json={"site_id": site_id, "name": "HTTP汇总场地"})
    assert r.status_code == 201, r.text
    aids = []
    for day in (DAY1, DAY2):  # 跨日同时段，窗口小时集合一致、共用基准
        r = client.post(
            "/api/v1/activities",
            json={"site_id": site_id, "activity_date": day,
                  "start_hour": 10, "end_hour": 11},
        )
        assert r.status_code == 201, r.text
        aids.append(r.json()["activity_id"])
    payload = {"readings": []}
    for day in BASE_DAYS:
        for h in range(10, 13):
            payload["readings"].append(
                {"site_id": site_id, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 100.0}
            )
    for day in (DAY1, DAY2):
        for h in range(10, 13):
            payload["readings"].append(
                {"site_id": site_id, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 80.0}
            )
    r = client.post("/api/v1/readings/bulk", json=payload)
    assert r.status_code == 201, r.text
    return db_path, site_id, aids


def _shared_baseline_value(detail: dict) -> float:
    return detail["baseline"]["series"][str(SHARED_HOUR)][
        "values_by_day"
    ]["2026-11-17"]


def test_site_summary_http_consistent_revision_and_shape(client):
    _, site, aids = _seed(client)
    r = client.get(f"{API_PREFIX}/sites/{site}/accounting")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["site_id"] == site
    assert body["activity_count"] == 2
    assert [item["activity_id"] for item in body["accounting"]] == aids
    revisions = {d["data_revision"] for d in body["details"]}
    assert len(revisions) == 1  # 同一份已提交数据 -> 修订号一致
    assert all(d["status"] == "computed" for d in body["details"])
    # 汇总只读：不产生 run
    runs = client.get(f"{API_PREFIX}/accounting/runs", params={"site_id": site}).json()
    assert runs["runs"] == []


def test_site_summary_http_concurrent_delete_during_query(client, monkeypatch):
    db_path, site, aids = _seed(client)
    # 在服务层第一场快照读取后，用独立连接删除清单中的第二场活动
    original = service._load_accounting_snapshot
    state = {"done": False}

    def wrapped(conn_, site_id, activity_id):
        snapshot = original(conn_, site_id, activity_id)
        if not state["done"]:
            state["done"] = True
            other = connect(db_path)
            try:
                service.delete_activity(other, aids[1])
            finally:
                other.close()
        return snapshot

    monkeypatch.setattr(service, "_load_accounting_snapshot", wrapped)

    r = client.get(f"{API_PREFIX}/sites/{site}/accounting")
    assert r.status_code == 200, r.text  # 旧实现这里是 404
    body = r.json()
    assert body["activity_count"] == 2
    assert [d["activity"]["activity_id"] for d in body["details"]] == aids

    # 下一次查询反映删除
    r2 = client.get(f"{API_PREFIX}/sites/{site}/accounting")
    ids = [d["activity"]["activity_id"] for d in r2.json()["details"]]
    assert aids[1] not in ids and aids[0] in ids


def test_site_summary_http_sees_committed_writes_on_next_query(client):
    _, site, _ = _seed(client)
    before = client.get(f"{API_PREFIX}/sites/{site}/accounting").json()
    rev_before = next(iter({d["data_revision"] for d in before["details"]}))

    # 写入提交后，下一次无并发查询必须用新数据
    r = client.post(
        f"{API_PREFIX}/corrections",
        json={"site_id": site, "hour": SHARED_BASELINE_HOUR, "kwh": 60.0},
    )
    assert r.status_code == 201, r.text
    after = client.get(f"{API_PREFIX}/sites/{site}/accounting").json()
    assert {d["data_revision"] for d in after["details"]} == {rev_before + 1}
    assert all(_shared_baseline_value(d) == 60.0 for d in after["details"])


def test_site_summary_http_unknown_site_404(client):
    _fresh_db()
    r = client.get(f"{API_PREFIX}/sites/NO-SUCH-SITE/accounting")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_single_activity_entrypoints_unchanged_over_http(client):
    _, site, aids = _seed(client)
    url = f"{API_PREFIX}/sites/{site}/activities/{aids[0]}/accounting"
    r1 = client.get(url)
    assert r1.status_code == 200
    run_1 = r1.json()["accounting_run_id"]
    assert isinstance(run_1, int)

    # 查询参数形式的等价入口同样落库
    r2 = client.get(
        f"{API_PREFIX}/accounting",
        params={"site_id": site, "activity_id": aids[0]},
    )
    assert r2.status_code == 200
    run_2 = r2.json()["accounting_run_id"]
    assert run_2 > run_1

    # 新旧 run 均可回放
    for run_id in (run_1, run_2):
        replay = client.get(f"{API_PREFIX}/accounting/runs/{run_id}")
        assert replay.status_code == 200
        assert replay.json()["run"]["run_id"] == run_id
