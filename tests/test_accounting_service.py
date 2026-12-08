"""基准日选择规则与核算数学的服务层测试。"""

from __future__ import annotations

from datetime import date

import pytest

from app import service
from app.errors import ConflictError


def _report(conn, site, day: str, hour: int, kwh: float, kind: str = "initial") -> None:
    service.submit_reading(
        conn,
        site_id=site,
        hour=f"{day}T{hour:02d}:00:00Z",
        kwh=kwh,
        report_type="supplement" if kind == "supplement" else "initial",
    )


def test_baseline_picks_five_most_recent_qualifying_workdays(conn):
    service.create_site(conn, "B", "基准规则场地")
    service.create_activity(
        conn, site_id="B", activity_date="2026-11-18", start_hour=10, end_hour=12
    )
    hours = [10, 11, 12, 13]

    # 2026-11-17 周二：齐报但当天有响应 -> 整day排除
    service.create_activity(
        conn, site_id="B", activity_date="2026-11-17", start_hour=9, end_hour=10
    )
    for h in hours:
        _report(conn, "B", "2026-11-17", h, 100.0)

    # 11-16 周一：齐报 -> 入选（最近）
    for h in hours:
        _report(conn, "B", "2026-11-16", h, 100.0)

    # 11-15/14 周末，自然跳过

    # 11-13 周五：齐报 -> 入选
    for h in hours:
        _report(conn, "B", "2026-11-13", h, 100.0)

    # 11-12 周四：缺 13 点 -> 不齐报，跳过
    for h in [10, 11, 12]:
        _report(conn, "B", "2026-11-12", h, 100.0)

    # 11-11 周三、11-10 周二、11-09 周一：齐报 -> 入选凑满 5 个
    for day in ["2026-11-11", "2026-11-10", "2026-11-09"]:
        for h in hours:
            _report(conn, "B", day, h, 100.0)

    days, scanned = service.select_baseline_days(
        conn, "B", date(2026, 11, 18), hours
    )
    assert [d.isoformat() for d in days] == [
        "2026-11-16",
        "2026-11-13",
        "2026-11-11",
        "2026-11-10",
        "2026-11-09",
    ]
    # 从 11-17 向前扫描到 11-09，恰好在第 9 个日历日凑满 5 个。
    assert scanned == 9


def test_accounting_math_signed_rebound_and_snapshot(conn):
    service.create_site(conn, "M", "数学场地")
    service.create_activity(
        conn, site_id="M", activity_date="2026-11-18", start_hour=10, end_hour=11
    )
    # 基准日：五个工作日，对应小时 10/11/12 均值取整
    profiles = {
        "2026-11-17": {10: 100.0, 11: 50.0, 12: 40.0},
        "2026-11-16": {10: 100.0, 11: 50.0, 12: 40.0},
        "2026-11-13": {10: 100.0, 11: 50.0, 12: 40.0},
        "2026-11-12": {10: 100.0, 11: 50.0, 12: 40.0},
        "2026-11-11": {10: 100.0, 11: 50.0, 12: 40.0},
    }
    for day, hs in profiles.items():
        for h, v in hs.items():
            _report(conn, "M", day, h, v)
    # 活动日：h10=80（削峰 20）；恢复 h11=60（反弹 +10），h12=30（低于基准 -10）
    _report(conn, "M", "2026-11-18", 10, 80.0)
    _report(conn, "M", "2026-11-18", 11, 60.0)
    _report(conn, "M", "2026-11-18", 12, 30.0)

    aid = _activity_id(conn, "M")
    r1 = service.compute_accounting(conn, "M", aid, persist=False)
    assert r1["status"] == "computed"
    m = r1["metrics"]
    assert m["peak_shaving_kwh"] == pytest.approx(20.0)
    # 反弹按逐小时差额累计：+10 + (-10) = 0（约定见 README）
    assert m["rebound_kwh"] == pytest.approx(0.0)
    assert m["net_reduction_kwh"] == pytest.approx(20.0)
    # 毛正超出只统计 h11 的 10
    assert m["rebound_gross_excess_kwh"] == pytest.approx(10.0)

    # 同一数据重复查询：快照哈希与修订号一致
    r2 = service.compute_accounting(conn, "M", aid, persist=False)
    assert r2["snapshot_hash"] == r1["snapshot_hash"]
    assert r2["data_revision"] == r1["data_revision"]


def _activity_id(conn, site_id: str) -> str:
    return service.list_activities(conn, site_id=site_id)[0]["activity_id"]


def test_overlap_activity_rejected(conn):
    service.create_site(conn, "O", "重叠场地")
    service.create_activity(
        conn, site_id="O", activity_date="2026-11-18", start_hour=10, end_hour=12
    )
    # 与 10-12 重叠
    with pytest.raises(ConflictError) as exc:
        service.create_activity(
            conn, site_id="O", activity_date="2026-11-18", start_hour=11, end_hour=13
        )
    assert exc.value.status_code == 409
    # 首尾相接允许
    ok = service.create_activity(
        conn, site_id="O", activity_date="2026-11-18", start_hour=12, end_hour=13
    )
    assert ok["hours"] == ["2026-11-18T12:00:00Z"]


def test_correction_workflow_reject_restores_original(conn):
    service.create_site(conn, "W", "复核场地")
    # 活动 10-11 -> 活动小时 {10}，恢复 {11,12}，对应小时 {10,11,12} 都要齐报。
    service.create_activity(
        conn, site_id="W", activity_date="2026-11-18", start_hour=10, end_hour=11
    )
    for day in ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"]:
        _report(conn, "W", day, 10, 100.0)
        _report(conn, "W", day, 11, 50.0)
        _report(conn, "W", day, 12, 40.0)
    # 活动日恢复时段与基准持平（反弹 0），聚焦 10 点更正对削峰的影响。
    _report(conn, "W", "2026-11-18", 10, 70.0)
    _report(conn, "W", "2026-11-18", 11, 50.0)
    _report(conn, "W", "2026-11-18", 12, 40.0)
    aid = _activity_id(conn, "W")

    before = service.compute_accounting(conn, "W", aid, persist=False)
    assert before["status"] == "computed"
    assert before["metrics"]["peak_shaving_kwh"] == pytest.approx(30.0)
    assert before["metrics"]["rebound_kwh"] == pytest.approx(0.0)

    c = service.submit_correction(
        conn, site_id="W", hour="2026-11-18T10:00:00Z", kwh=50.0, submitted_by="op"
    )
    rid = c["report"]["report_id"]
    assert c["report"]["review_state"] == "pending"
    during = service.compute_accounting(conn, "W", aid, persist=False)
    assert during["metrics"]["peak_shaving_kwh"] == pytest.approx(50.0)

    # 待复核期间再提一笔 -> 409
    with pytest.raises(ConflictError):
        service.submit_correction(
            conn, site_id="W", hour="2026-11-18T10:00:00Z", kwh=40.0
        )

    rejected = service.review_report(conn, rid, approve=False, reviewed_by="rev", note="退回")
    assert rejected["report"]["review_state"] == "rejected"
    assert rejected["reading"]["kwh"] == 70.0
    after = service.compute_accounting(conn, "W", aid, persist=False)
    assert after["metrics"]["peak_shaving_kwh"] == pytest.approx(30.0)

    # 已复核的报告不能重复复核
    with pytest.raises(ConflictError):
        service.review_report(conn, rid, approve=True)

    # 退回后可以再次更正并通过
    c2 = service.submit_correction(
        conn, site_id="W", hour="2026-11-18T10:00:00Z", kwh=60.0
    )
    approved = service.review_report(
        conn, c2["report"]["report_id"], approve=True, reviewed_by="rev"
    )
    assert approved["report"]["review_state"] == "approved"
    assert approved["reading"]["kwh"] == 60.0
    final = service.compute_accounting(conn, "W", aid, persist=False)
    assert final["metrics"]["peak_shaving_kwh"] == pytest.approx(40.0)
