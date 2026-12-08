"""可重现的示范数据集（单一事实来源）。

场景全部使用固定 UTC 日期与确定性电量，便于脚本、测试与人工核对：

- PARK-01 主线：2026-11-18（周三）10:00-12:00 响应，恢复 12:00-14:00（满 2 小时）。
  最近五个合格工作日为 11-17/11-16/11-13/11-12/11-11；活动日 11 点小时故意缺报，
  用于“补报前待核 → 补报后出数”的可重现流程。
- PARK-02 截断示范：同场当日另有 12:00 活动截断上午场恢复；22:00 夜场恢复被
  UTC 当日结束截断；中午场恢复满 2 小时。
- PARK-03 基准不足示范：只有 3 个合格基准日（11-12 有响应被排除，更早日期无齐报）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import bump_revision, transaction

DEMO_SITE_IDS = ["PARK-01", "PARK-02", "PARK-03"]

SITES: list[tuple[str, str]] = [
    ("PARK-01", "示范园区A-补报主线"),
    ("PARK-02", "示范园区B-恢复期截断"),
    ("PARK-03", "示范园区C-基准日不足"),
]

# ---- PARK-01 ---------------------------------------------------------------
P1_DAY = "2026-11-18"
P1_BASE_DAYS = ["2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12", "2026-11-11"]
# 每个小时的 5 个基准日电量（顺序与 P1_BASE_DAYS 对应），均值恰为整数。
P1_BASE_PROFILE: dict[int, list[float]] = {
    10: [96, 98, 100, 102, 104],    # mean 100
    11: [110, 115, 120, 125, 130],  # mean 120
    12: [84, 87, 90, 93, 96],       # mean 90
    13: [72, 76, 80, 84, 88],       # mean 80
}
P1_ACTIVITY = ("ACT-20261118-PARK01-MAIN", 10, 12, "示范主线：10:00-12:00 整点削峰")
# 活动日实测；刻意缺少 11:00 小时，由重现脚本补报 85 kWh。
P1_ACTUALS: dict[int, float] = {10: 70.0, 12: 100.0, 13: 92.0}
P1_SUPPLEMENT_HOUR = 11
P1_SUPPLEMENT_KWH = 85.0

# ---- PARK-02 ---------------------------------------------------------------
P2_DAY = "2026-11-19"
P2_BASE_DAYS = ["2026-11-18", "2026-11-17", "2026-11-16", "2026-11-13", "2026-11-12"]
P2_BASE_PROFILE: dict[int, list[float]] = {
    9: [98, 99, 100, 101, 102],     # mean 100
    10: [105, 108, 110, 112, 115],  # mean 110
    11: [90, 92, 95, 98, 100],      # mean 95
    12: [84, 86, 88, 90, 92],       # mean 88
    13: [78, 80, 82, 84, 86],       # mean 82
    14: [72, 74, 76, 78, 80],       # mean 76
    22: [56, 58, 60, 62, 64],       # mean 60
    23: [51, 53, 55, 57, 59],       # mean 55
}
P2_ACTIVITIES: list[tuple[str, int, int, str]] = [
    ("ACT-20261119-PARK02-MORNING", 9, 11, "09:00-11:00；恢复被12:00下一场截断"),
    ("ACT-20261119-PARK02-NOON", 12, 13, "12:00-13:00；恢复13:00-15:00满两小时"),
    ("ACT-20261119-PARK02-NIGHT", 22, 23, "22:00-23:00；恢复遇UTC当日结束截断"),
]
P2_ACTUALS: dict[int, float] = {
    9: 80.0, 10: 85.0, 11: 100.0,
    12: 70.0, 13: 90.0, 14: 85.0,
    22: 45.0, 23: 60.0,
}
P2_NEXT_FOR_MORNING = "ACT-20261119-PARK02-NOON"

# ---- PARK-03 ---------------------------------------------------------------
P3_DAY = "2026-11-18"
P3_BASE_DAYS = ["2026-11-17", "2026-11-16", "2026-11-13"]
P3_BASE_PROFILE: dict[int, list[float]] = {
    10: [98, 100, 102],    # mean 100
    11: [115, 120, 125],   # mean 120
    12: [87, 90, 93],      # mean 90
    13: [76, 80, 84],      # mean 80
}
P3_ACTIVITY = ("ACT-20261118-PARK03-MAIN", 10, 12, "基准日不足示范（仅3个合格日）")
P3_OLD_ACTIVITY = ("ACT-20261112-PARK03-OLD", 10, 11, "该工作日有响应，排除出基准日")
P3_ACTUALS: dict[int, float] = {10: 70.0, 11: 85.0, 12: 100.0, 13: 92.0}


def _hour_key(day: str, hour: int) -> str:
    return f"{day}T{hour:02d}:00:00Z"


def _seed_reading(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    day: str,
    hour: int,
    kwh: float,
    kind: str,
    report_id: str,
    submitted_by: str = "demo-seed",
) -> None:
    key = _hour_key(day, hour)
    conn.execute(
        """
        INSERT INTO reading_reports
            (report_id, site_id, hour, kwh, report_kind, review_state,
             prev_report_id, submitted_by, note)
        VALUES (?, ?, ?, ?, ?, 'none', NULL, ?, '演示数据集初始化')
        """,
        (report_id, site_id, key, kwh, kind, submitted_by),
    )
    conn.execute(
        """
        INSERT INTO hourly_readings(site_id, hour, kwh, effective_report_id, version)
        VALUES (?, ?, ?, ?, 1)
        """,
        (site_id, key, kwh, report_id),
    )


def load_demo(conn: sqlite3.Connection) -> dict[str, Any]:
    """幂等（针对三个演示场地）重置并载入示范数据。"""
    with transaction(conn, immediate=True):
        # 按外键依赖顺序清理演示场地的旧数据（accounting_runs 无外键，单独清）。
        ids = tuple(DEMO_SITE_IDS)
        placeholders = ",".join("?" for _ in ids)
        conn.execute(
            f"DELETE FROM accounting_runs WHERE site_id IN ({placeholders})", ids
        )
        conn.execute(
            "DELETE FROM hourly_readings WHERE site_id IN (%s)" % placeholders, ids
        )
        conn.execute(
            "DELETE FROM reading_reports WHERE site_id IN (%s)" % placeholders, ids
        )
        conn.execute(
            "DELETE FROM response_activities WHERE site_id IN (%s)" % placeholders, ids
        )
        conn.execute("DELETE FROM sites WHERE site_id IN (%s)" % placeholders, ids)

        for site_id, name in SITES:
            conn.execute("INSERT INTO sites(site_id, name) VALUES (?, ?)", (site_id, name))

        # PARK-01
        for day, values_by_hour in ((d, P1_BASE_PROFILE) for d in P1_BASE_DAYS):
            for hour, values in values_by_hour.items():
                idx = P1_BASE_DAYS.index(day)
                _seed_reading(
                    conn,
                    site_id="PARK-01",
                    day=day,
                    hour=hour,
                    kwh=float(values[idx]),
                    kind="initial",
                    report_id=f"RPT-DEMO-P1-BASE-{day.replace('-', '')}-H{hour:02d}",
                )
        aid, sh, eh, note = P1_ACTIVITY
        conn.execute(
            "INSERT INTO response_activities(activity_id, site_id, activity_date, start_hour, end_hour, note) "
            "VALUES (?, 'PARK-01', ?, ?, ?, ?)",
            (aid, P1_DAY, sh, eh, note),
        )
        for hour, kwh in P1_ACTUALS.items():
            _seed_reading(
                conn,
                site_id="PARK-01",
                day=P1_DAY,
                hour=hour,
                kwh=kwh,
                kind="initial",
                report_id=f"RPT-DEMO-P1-ACT-{P1_DAY.replace('-', '')}-H{hour:02d}",
            )

        # PARK-02
        for idx_day, day in enumerate(P2_BASE_DAYS):
            for hour, values in P2_BASE_PROFILE.items():
                _seed_reading(
                    conn,
                    site_id="PARK-02",
                    day=day,
                    hour=hour,
                    kwh=float(values[idx_day]),
                    kind="initial",
                    report_id=f"RPT-DEMO-P2-BASE-{day.replace('-', '')}-H{hour:02d}",
                )
        for aid2, sh, eh, note in P2_ACTIVITIES:
            conn.execute(
                "INSERT INTO response_activities(activity_id, site_id, activity_date, start_hour, end_hour, note) "
                "VALUES (?, 'PARK-02', ?, ?, ?, ?)",
                (aid2, P2_DAY, sh, eh, note),
            )
        for hour, kwh in P2_ACTUALS.items():
            _seed_reading(
                conn,
                site_id="PARK-02",
                day=P2_DAY,
                hour=hour,
                kwh=kwh,
                kind="initial",
                report_id=f"RPT-DEMO-P2-ACT-{P2_DAY.replace('-', '')}-H{hour:02d}",
            )

        # PARK-03
        for idx_day, day in enumerate(P3_BASE_DAYS):
            for hour, values in P3_BASE_PROFILE.items():
                _seed_reading(
                    conn,
                    site_id="PARK-03",
                    day=day,
                    hour=hour,
                    kwh=float(values[idx_day]),
                    kind="initial",
                    report_id=f"RPT-DEMO-P3-BASE-{day.replace('-', '')}-H{hour:02d}",
                )
        aid3, sh3, eh3, note3 = P3_ACTIVITY
        conn.execute(
            "INSERT INTO response_activities(activity_id, site_id, activity_date, start_hour, end_hour, note) "
            "VALUES (?, 'PARK-03', ?, ?, ?, ?)",
            (aid3, P3_DAY, sh3, eh3, note3),
        )
        old_aid, osh, oeh, onote = P3_OLD_ACTIVITY
        conn.execute(
            "INSERT INTO response_activities(activity_id, site_id, activity_date, start_hour, end_hour, note) "
            "VALUES (?, 'PARK-03', ?, ?, ?, ?)",
            (old_aid, "2026-11-12", osh, oeh, onote),
        )
        for hour, kwh in P3_ACTUALS.items():
            _seed_reading(
                conn,
                site_id="PARK-03",
                day=P3_DAY,
                hour=hour,
                kwh=kwh,
                kind="initial",
                report_id=f"RPT-DEMO-P3-ACT-{P3_DAY.replace('-', '')}-H{hour:02d}",
            )

        revision = bump_revision(conn)

    return {
        "ok": True,
        "loaded": "demo-scenario-v1",
        "data_revision": revision,
        "sites": SITES,
        "main_activity_id": P1_ACTIVITY[0],
        "supplement": {
            "site_id": "PARK-01",
            "hour": _hour_key(P1_DAY, P1_SUPPLEMENT_HOUR),
            "kwh": P1_SUPPLEMENT_KWH,
        },
    }
