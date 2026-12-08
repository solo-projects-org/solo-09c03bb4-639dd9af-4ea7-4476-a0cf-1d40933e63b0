"""时间解析与恢复期窗口的纯函数测试。"""

from __future__ import annotations

from datetime import date

import pytest

from app.service import build_recovery
from app.timeutil import TimeParseError, parse_hour


def test_parse_hour_accepts_utc_forms_and_normalizes():
    assert parse_hour("2026-11-18T10:00:00Z") == "2026-11-18T10:00:00Z"
    assert parse_hour("2026-11-18T10:00:00+00:00") == "2026-11-18T10:00:00Z"
    assert parse_hour("2026-11-18 10:00:00") == "2026-11-18T10:00:00Z"


def test_parse_hour_rejects_non_integer_hour():
    with pytest.raises(TimeParseError):
        parse_hour("2026-11-18T10:30:00Z")
    with pytest.raises(TimeParseError):
        parse_hour("not-a-time")


def _act(start: int, end: int, day: str = "2026-11-18") -> dict:
    from app.timeutil import hour_datetime, format_dt, iter_hour_keys

    d = date.fromisoformat(day)
    return {
        "activity_id": "A",
        "activity_date": day,
        "start_hour": start,
        "end_hour": end,
        "start_at": format_dt(hour_datetime(d, start)),
        "end_at": format_dt(hour_datetime(d, end)),
        "hours": iter_hour_keys(hour_datetime(d, start), hour_datetime(d, end)),
        "duration_hours": end - start,
        "note": "",
    }


def _next(start: int, day: str = "2026-11-18", aid: str = "NEXT") -> dict:
    return _act(start, start + 1, day) | {"activity_id": aid}


def test_recovery_full_two_hours_when_unbounded():
    rec = build_recovery(_act(10, 12), None)
    assert rec["hours"] == ["2026-11-18T12:00:00Z", "2026-11-18T13:00:00Z"]
    assert rec["duration_hours"] == 2
    assert rec["boundary_limit"] == "max_duration"
    assert rec["truncated_by"] is None


def test_recovery_truncated_by_next_activity():
    # 活动 09-11，下一场 12 点开始：恢复只有 11 点这一个小时。
    rec = build_recovery(_act(9, 11), _next(12, aid="ACT-NEXT"))
    assert rec["hours"] == ["2026-11-18T11:00:00Z"]
    assert rec["duration_hours"] == 1
    assert rec["boundary_limit"] == "next_activity"
    assert rec["truncated_by"] == {
        "type": "next_activity",
        "activity_id": "ACT-NEXT",
        "start_at": "2026-11-18T12:00:00Z",
        "note": "",
    }


def test_recovery_zero_hours_when_next_is_adjacent():
    # 活动 10-11，下一场 11 点整开始：恢复期长度为 0。
    rec = build_recovery(_act(10, 11), _next(11))
    assert rec["hours"] == []
    assert rec["duration_hours"] == 0
    assert rec["truncated_by"]["type"] == "next_activity"


def test_recovery_truncated_by_day_end_for_night_activity():
    rec = build_recovery(_act(22, 23), None)
    assert rec["hours"] == ["2026-11-18T23:00:00Z"]
    assert rec["duration_hours"] == 1
    assert rec["boundary_limit"] == "day_end"
    assert rec["truncated_by"] == {"type": "day_end", "at": "2026-11-19T00:00:00Z"}


def test_recovery_empty_when_activity_ends_at_midnight():
    rec = build_recovery(_act(23, 24), None)
    assert rec["hours"] == []
    assert rec["duration_hours"] == 0
    assert rec["boundary_limit"] == "day_end"


def test_recovery_crossing_midnight_blocked_by_day_end_before_cap():
    # 21-23 的活动结束于 23，2 小时上限会跨日到 01，但当日结束先截断到 24。
    rec = build_recovery(_act(21, 23), None)
    assert rec["hours"] == ["2026-11-18T23:00:00Z"]
    assert rec["end_at"] == "2026-11-19T00:00:00Z"
