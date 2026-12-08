"""按场汇总（GET /sites/{site_id}/accounting）单快照一致性的回归测试。

背景缺陷：旧实现把活动清单读取与逐场核算拆成多个独立事务，汇总进行中若有
补报/更正/复核/活动增删提交，会出现各明细 data_revision 不一致（退回前后
电量混用），清单里的活动被并发删除时整份汇总还会 404。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from app import service
from app.db import connect, init_db
from app.errors import NotFoundError

DAY1 = "2026-11-18"
DAY2 = "2026-11-19"
BASE_DAYS = ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"]
# 两场活动分处两个 UTC 日、时段相同（10-11，恢复 11-13），互不截断恢复期，
# 窗口小时集合一致（10/11/12），共用同一批基准日电量；对共用基准小时的
# 改报会同时影响两场核算。
SHARED_HOUR = 11
SHARED_BASELINE_HOUR = f"2026-11-17T{SHARED_HOUR:02d}:00:00Z"


@pytest.fixture()
def harness():
    """每个用例独立临时库 + 两个连接（查询连接 / 并发写入连接）。"""
    tmp = tempfile.mkdtemp(prefix="gsb-summary-test-")
    db_path = str(Path(tmp) / "summary.db")
    os.environ["DB_PATH"] = db_path
    conn = connect(db_path)
    init_db(conn)
    site_id = f"S-{Path(tmp).name[-6:]}"
    service.create_site(conn, site_id, "汇总一致性场地")
    aids = [
        service.create_activity(
            conn, site_id=site_id, activity_date=DAY1, start_hour=10, end_hour=11
        )["activity_id"],
        service.create_activity(
            conn, site_id=site_id, activity_date=DAY2, start_hour=10, end_hour=11
        )["activity_id"],
    ]
    payload = []
    for day in BASE_DAYS:
        for h in range(10, 13):
            payload.append(
                {"site_id": site_id, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 100.0}
            )
    for day in (DAY1, DAY2):
        for h in range(10, 13):
            payload.append(
                {"site_id": site_id, "hour": f"{day}T{h:02d}:00:00Z", "kwh": 80.0}
            )
    service.submit_readings_bulk(conn, payload)
    yield {"conn": conn, "site": site_id, "aids": aids, "db_path": db_path}
    conn.close()


def _patch_first_load(monkeypatch, db_path, side_effect):
    """在汇总读取第一场活动的快照后、第二场之前，用独立连接执行一次写入。"""
    original = service._load_accounting_snapshot
    state = {"done": False}

    def wrapped(conn_, site_id, activity_id):
        snapshot = original(conn_, site_id, activity_id)
        if not state["done"]:
            state["done"] = True
            other = connect(db_path)
            try:
                side_effect(other)
            finally:
                other.close()
        return snapshot

    monkeypatch.setattr(service, "_load_accounting_snapshot", wrapped)


def _shared_baseline_value(detail: dict) -> float:
    return detail["baseline"]["series"][str(SHARED_HOUR)][
        "values_by_day"
    ]["2026-11-17"]


def test_site_summary_uses_one_snapshot_when_correction_submitted_midway(
    harness, monkeypatch
):
    conn, site = harness["conn"], harness["site"]
    rev_before = service.get_revision(conn)

    def submit_correction(other):
        service.submit_correction(
            other, site_id=site, hour=SHARED_BASELINE_HOUR, kwh=50.0,
            submitted_by="concurrent",
        )

    _patch_first_load(monkeypatch, harness["db_path"], submit_correction)

    summary = service.compute_site_accounting(conn, site)
    assert summary["activity_count"] == 2
    assert {d["data_revision"] for d in summary["details"]} == {rev_before}
    # 改报值 50 不得漏进任何一份明细的共用基准小时
    assert all(_shared_baseline_value(d) == 100.0 for d in summary["details"])

    # 事务结束后的下一次查询（无并发写入）整体看到新数据
    next_summary = service.compute_site_accounting(conn, site)
    assert {d["data_revision"] for d in next_summary["details"]} == {
        rev_before + 1
    }
    assert all(_shared_baseline_value(d) == 50.0 for d in next_summary["details"])


def test_site_summary_reject_during_query_keeps_single_revision(
    harness, monkeypatch
):
    conn, site = harness["conn"], harness["site"]
    # 先提交一笔共用基准小时的改报（临时生效，修订号 +1）
    correction = service.submit_correction(
        conn, site_id=site, hour=SHARED_BASELINE_HOUR, kwh=40.0,
        submitted_by="op",
    )
    report_id = correction["report"]["report_id"]
    rev_pending = service.get_revision(conn)

    def reject_correction(other):
        service.review_report(
            other, report_id, approve=False, reviewed_by="rev", note="退回"
        )

    _patch_first_load(monkeypatch, harness["db_path"], reject_correction)

    summary = service.compute_site_accounting(conn, site)
    # 整份汇总只能看到退回前的已提交数据：同一修订号、且为改报临时值 40
    assert {d["data_revision"] for d in summary["details"]} == {rev_pending}
    assert all(_shared_baseline_value(d) == 40.0 for d in summary["details"])

    # 下一次查询：退回已整体生效，还原为原上报值 100，修订号再 +1
    next_summary = service.compute_site_accounting(conn, site)
    assert {d["data_revision"] for d in next_summary["details"]} == {
        rev_pending + 1
    }
    assert all(_shared_baseline_value(d) == 100.0 for d in next_summary["details"])


def test_site_summary_survives_concurrent_activity_delete_and_insert(
    harness, monkeypatch
):
    conn, site, aids = harness["conn"], harness["site"], harness["aids"]
    rev_before = service.get_revision(conn)

    def mutate_activities(other):
        service.delete_activity(other, aids[1])
        service.create_activity(
            other, site_id=site, activity_date=DAY2, start_hour=14, end_hour=15
        )

    _patch_first_load(monkeypatch, harness["db_path"], mutate_activities)

    # 旧实现会在此抛 NotFoundError(404)；新实现固定快照、正常返回两场
    summary = service.compute_site_accounting(conn, site)
    assert summary["activity_count"] == 2
    assert [d["activity"]["activity_id"] for d in summary["details"]] == aids
    assert {d["data_revision"] for d in summary["details"]} == {rev_before}

    next_summary = service.compute_site_accounting(conn, site)
    next_ids = [d["activity"]["activity_id"] for d in next_summary["details"]]
    assert aids[1] not in next_ids  # 删除生效
    assert len(next_ids) == 2 and any(aid not in aids for aid in next_ids)  # 新增生效
    assert {d["data_revision"] for d in next_summary["details"]} == {
        rev_before + 2
    }


def test_site_summary_is_read_only_and_unknown_site_404(harness):
    conn, site = harness["conn"], harness["site"]
    assert service.list_accounting_runs(conn, site) == []
    summary = service.compute_site_accounting(conn, site)
    assert service.list_accounting_runs(conn, site) == []  # 汇总不落库
    # 响应格式与旧端点保持一致
    assert set(summary.keys()) == {
        "site_id", "activity_count", "accounting", "details",
    }
    assert all(
        set(item.keys())
        == {
            "activity_id", "activity_date", "status", "metrics",
            "pending_reasons", "accounting_run_id",
        }
        for item in summary["accounting"]
    )
    assert all(item["accounting_run_id"] is None for item in summary["accounting"])

    with pytest.raises(NotFoundError) as exc:
        service.compute_site_accounting(conn, "MISSING-SITE")
    assert exc.value.status_code == 404


def test_single_activity_endpoints_still_persist_and_replay(harness):
    """两个单场入口行为不变：落库 run，且新旧记录都能回放。"""
    conn, site, aids = harness["conn"], harness["site"], harness["aids"]
    aid = aids[0]
    first = service.compute_accounting(conn, site, aid, persist=True)
    run_id_1 = first["accounting_run_id"]
    assert isinstance(run_id_1, int)

    # 改报后再次核算，产生第二条 run（新记录）
    service.submit_correction(
        conn, site_id=site, hour=SHARED_BASELINE_HOUR, kwh=55.0,
        submitted_by="op",
    )
    second = service.compute_accounting(conn, site, aid, persist=True)
    run_id_2 = second["accounting_run_id"]
    assert run_id_2 > run_id_1
    assert second["data_revision"] > first["data_revision"]

    # 两条历史记录都可回放，且各自保留当时的修订号与结果
    replay_old = service.get_accounting_run(conn, run_id_1)
    replay_new = service.get_accounting_run(conn, run_id_2)
    assert replay_old["data_revision"] == first["data_revision"]
    assert replay_new["data_revision"] == second["data_revision"]
    assert replay_old["snapshot_hash"] != replay_new["snapshot_hash"]
    assert replay_old["run"]["run_id"] == run_id_1
    assert replay_new["run"]["run_id"] == run_id_2
