"""FastAPI 端到端测试：演示数据 -> 补报前后 -> 更正/退回 -> 截断/基准不足 -> 留痕。"""

from __future__ import annotations

MAIN = "ACT-20261118-PARK01-MAIN"
P2_MORNING = "ACT-20261119-PARK02-MORNING"
P2_NOON = "ACT-20261119-PARK02-NOON"
P2_NIGHT = "ACT-20261119-PARK02-NIGHT"
P3_MAIN = "ACT-20261118-PARK03-MAIN"


def test_health_and_root(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["demo_endpoints_enabled"] is True
    assert client.get("/").json()["api_prefix"] == "/api/v1"


def test_demo_supplement_before_after_and_reject_flow(client):
    r = client.post("/api/v1/admin/load-demo", json={})
    assert r.status_code == 200, r.text
    assert r.json()["loaded"] == "demo-scenario-v1"

    # 补报前：11 点实测缺报 -> 待核，不出数
    r = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting")
    assert r.status_code == 200
    before = r.json()
    assert before["status"] == "pending_verification"
    assert before["metrics"] is None
    assert before["missing_actual_hours"] == ["2026-11-18T11:00:00Z"]
    assert {x["code"] for x in before["pending_reasons"]} == {"missing_actuals"}
    run_id_before = before["accounting_run_id"]

    # 补报 11 点 = 85
    r = client.post(
        "/api/v1/readings",
        json={
            "site_id": "PARK-01",
            "hour": "2026-11-18T11:00:00Z",
            "kwh": 85,
            "report_type": "supplement",
            "submitted_by": "pytest",
            "note": "补报缺失小时",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["report"]["report_kind"] == "supplement"

    # 补报后：削峰 65 / 反弹 22 / 净 43，基准日为指定的五个工作日
    r = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting")
    assert r.status_code == 200
    after = r.json()
    assert after["status"] == "computed"
    assert after["baseline"]["used_days"] == [
        "2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11",
    ]
    m = after["metrics"]
    assert (m["peak_shaving_kwh"], m["rebound_kwh"], m["net_reduction_kwh"]) == (65.0, 22.0, 43.0)
    assert after["snapshot_hash"].startswith("sha256:")
    assert after["accounting_run_id"] > run_id_before

    # 对已存在小时再走普通上报 -> 409，提示用更正
    r = client.post(
        "/api/v1/readings",
        json={"site_id": "PARK-01", "hour": "2026-11-18T10:00:00Z", "kwh": 99},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "conflict"

    # 更正 10 点 70 -> 60：提交即进入已提交数据，净削减变为 53
    r = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": "2026-11-18T10:00:00Z", "kwh": 60,
              "submitted_by": "op", "note": "表计异常待核"},
    )
    assert r.status_code == 201, r.text
    rid = r.json()["report"]["report_id"]
    assert r.json()["report"]["review_state"] == "pending"

    during = client.get("/api/v1/accounting", params={"site_id": "PARK-01", "activity_id": MAIN}).json()
    assert during["metrics"]["net_reduction_kwh"] == 53.0

    # 复核退回：仍按原数据（10 点 = 70）出数 -> 净 43
    r = client.post(f"/api/v1/reviews/{rid}/reject",
                    json={"reviewed_by": "reviewer", "reason": "退回：维持原值"})
    assert r.status_code == 200, r.text
    assert r.json()["report"]["review_state"] == "rejected"
    assert r.json()["reading"]["kwh"] == 70.0

    rejected_view = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting").json()
    assert rejected_view["metrics"]["net_reduction_kwh"] == 43.0
    h10 = [d for d in rejected_view["hourly_detail"] if d["hour"] == "2026-11-18T10:00:00Z"][0]
    assert h10["actual_kwh"] == 70.0

    # 再次更正 12 点 100 -> 105 并复核通过 -> 反弹 27、净 38
    r = client.post(
        "/api/v1/corrections",
        json={"site_id": "PARK-01", "hour": "2026-11-18T12:00:00Z", "kwh": 105},
    )
    rid2 = r.json()["report"]["report_id"]
    r = client.post(f"/api/v1/reviews/{rid2}/approve", json={"reviewed_by": "reviewer"})
    assert r.status_code == 200
    final = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting").json()
    assert final["metrics"]["rebound_kwh"] == 27.0
    assert final["metrics"]["net_reduction_kwh"] == 38.0

    # 复核留痕可查
    reviews = client.get("/api/v1/reviews", params={"state": "rejected", "site_id": "PARK-01"}).json()
    assert any(x["report_id"] == rid for x in reviews["reviews"])
    reports = client.get("/api/v1/reports", params={"site_id": "PARK-01", "hour": "2026-11-18T12:00:00Z"}).json()
    states = {x["report_kind"]: x["review_state"] for x in reports["reports"]}
    assert states["correction"] == "approved"


def test_recovery_truncation_and_baseline_shortage_scenarios(client):
    client.post("/api/v1/admin/load-demo", json={})

    morning = client.get(f"/api/v1/sites/PARK-02/activities/{P2_MORNING}/accounting").json()
    rec = morning["windows"]["recovery"]
    assert rec["hours"] == ["2026-11-19T11:00:00Z"]
    assert rec["truncated_by"]["type"] == "next_activity"
    assert rec["truncated_by"]["activity_id"] == P2_NOON
    assert morning["metrics"] == {
        "peak_shaving_kwh": 45.0,
        "rebound_kwh": 5.0,
        "net_reduction_kwh": 40.0,
        "rebound_gross_excess_kwh": 5.0,
        "convention": morning["metrics"]["convention"],
    }

    noon = client.get(f"/api/v1/sites/PARK-02/activities/{P2_NOON}/accounting").json()
    assert noon["windows"]["recovery"]["hours"] == [
        "2026-11-19T13:00:00Z", "2026-11-19T14:00:00Z",
    ]
    assert noon["windows"]["recovery"]["truncated_by"] is None
    assert noon["metrics"]["net_reduction_kwh"] == 1.0

    night = client.get(f"/api/v1/sites/PARK-02/activities/{P2_NIGHT}/accounting").json()
    assert night["windows"]["recovery"]["hours"] == ["2026-11-19T23:00:00Z"]
    assert night["windows"]["recovery"]["truncated_by"] == {
        "type": "day_end", "at": "2026-11-20T00:00:00Z"
    }
    assert night["metrics"]["net_reduction_kwh"] == 10.0

    short = client.get(f"/api/v1/sites/PARK-03/activities/{P3_MAIN}/accounting").json()
    assert short["status"] == "pending_verification"
    assert short["metrics"] is None
    codes = {x["code"] for x in short["pending_reasons"]}
    assert codes == {"insufficient_baseline_days"}
    assert short["baseline"]["used_days"] == ["2026-11-17", "2026-11-16", "2026-11-13"]
    assert short["baseline_shortfall"]["found_days"] == 3


def test_site_overview_and_runs_are_persisted(client):
    client.post("/api/v1/admin/load-demo", json={})
    r = client.get("/api/v1/sites/PARK-01/accounting")
    assert r.status_code == 200
    body = r.json()
    assert body["activity_count"] == 1
    assert body["accounting"][0]["status"] == "pending_verification"

    # 显式核算接口会落库一条 accounting_runs
    main = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting")
    assert main.status_code == 200
    assert main.json()["accounting_run_id"] is not None

    runs = client.get("/api/v1/accounting/runs", params={"site_id": "PARK-01"}).json()
    assert len(runs["runs"]) >= 1
    run_id = runs["runs"][0]["run_id"]
    one = client.get(f"/api/v1/accounting/runs/{run_id}").json()
    assert one["run"]["run_id"] == run_id
    assert one["status"] == "pending_verification"
    # 不存在的 run -> 404 信封
    missing = client.get("/api/v1/accounting/runs/999999")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"


def test_activity_validation_and_overlap_http(client):
    r = client.post("/api/v1/sites", json={"site_id": "T1", "name": "接口测试场"})
    assert r.status_code == 201

    ok = client.post(
        "/api/v1/activities",
        json={"site_id": "T1", "activity_date": "2026-11-18", "start_hour": 10, "end_hour": 12},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["hours"] == ["2026-11-18T10:00:00Z", "2026-11-18T11:00:00Z"]

    overlap = client.post(
        "/api/v1/activities",
        json={"site_id": "T1", "activity_date": "2026-11-18", "start_hour": 11, "end_hour": 12},
    )
    assert overlap.status_code == 409

    bad_hours = client.post(
        "/api/v1/activities",
        json={"site_id": "T1", "activity_date": "2026-11-18", "start_hour": 12, "end_hour": 10},
    )
    assert bad_hours.status_code in (400, 422)

    bad_date = client.post(
        "/api/v1/activities",
        json={"site_id": "T1", "activity_date": "2026-13-99", "start_hour": 10, "end_hour": 12},
    )
    assert bad_date.status_code == 422

    unknown_site = client.post(
        "/api/v1/activities",
        json={"site_id": "NOPE", "activity_date": "2026-11-18", "start_hour": 10, "end_hour": 12},
    )
    assert unknown_site.status_code == 404


def test_bulk_readings_atomic_and_list_filter(client):
    client.post("/api/v1/sites", json={"site_id": "BULK"})
    payload = {
        "readings": [
            {"site_id": "BULK", "hour": "2026-11-18T10:00:00Z", "kwh": 100.0, "report_type": "initial"},
            {"site_id": "BULK", "hour": "2026-11-18T11:00:00Z", "kwh": 110.0, "report_type": "supplement"},
        ]
    }
    r = client.post("/api/v1/readings/bulk", json=payload)
    assert r.status_code == 201, r.text
    assert r.json()["inserted"] == 2

    # 重复小时使整批失败（第二条冲突），第一条也不应留下（单事务）
    bad = client.post(
        "/api/v1/readings/bulk",
        json={"readings": [
            {"site_id": "BULK", "hour": "2026-11-19T10:00:00Z", "kwh": 1.0},
            {"site_id": "BULK", "hour": "2026-11-18T10:00:00Z", "kwh": 2.0},
        ]},
    )
    assert bad.status_code == 409
    readings = client.get("/api/v1/readings", params={"site_id": "BULK"}).json()["readings"]
    assert all(x["hour"] != "2026-11-19T10:00:00Z" for x in readings)

    filtered = client.get(
        "/api/v1/readings",
        params={"site_id": "BULK", "start": "2026-11-18T11:00:00Z", "end": "2026-11-18T11:00:00Z"},
    ).json()["readings"]
    assert [x["hour"] for x in filtered] == ["2026-11-18T11:00:00Z"]


def test_interleaved_supplement_and_review_across_hours(client):
    """补报与复核交错：不同小时的操作互不影响，每次查询都是一致快照。"""
    client.post("/api/v1/admin/load-demo", json={})
    # 补报 PARK-01 缺失的 11 点
    sup = client.post("/api/v1/readings", json={
        "site_id": "PARK-01", "hour": "2026-11-18T11:00:00Z", "kwh": 85,
        "report_type": "supplement",
    }).json()
    # 同时对 PARK-02 上午场的 9 点提更正（不同场地/小时，可交错）
    cor = client.post("/api/v1/corrections", json={
        "site_id": "PARK-02", "hour": "2026-11-19T09:00:00Z", "kwh": 75,
    }).json()
    # 复核 PARK-02 更正通过
    rev = client.post(f"/api/v1/reviews/{cor['report']['report_id']}/approve",
                      json={"reviewed_by": "zhou"})
    assert rev.status_code == 200
    # PARK-01 主线结果不受 PARK-02 操作影响
    p1 = client.get(f"/api/v1/sites/PARK-01/activities/{MAIN}/accounting").json()
    assert p1["metrics"]["net_reduction_kwh"] == 43.0
    # PARK-02 上午场：h9 基准100 实测75 -> 削峰项 25（原20），峰值 50；反弹仍 5；净 45
    p2 = client.get(f"/api/v1/sites/PARK-02/activities/{P2_MORNING}/accounting").json()
    assert p2["metrics"]["peak_shaving_kwh"] == 50.0
    assert p2["metrics"]["net_reduction_kwh"] == 45.0
    assert sup["report"]["report_id"]
