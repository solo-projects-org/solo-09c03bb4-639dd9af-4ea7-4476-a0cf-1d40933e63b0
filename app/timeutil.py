"""UTC 整点时间工具。

口径约定（与任务描述一致）：
- 所有小时电量、响应活动都以 UTC 表示，小时键为 ``YYYY-MM-DDTHH:00:00Z``；
- “不跨日”“当日结束”“工作日（周一至周五）”均按 UTC 日历日判定；
- 活动覆盖半开区间 [start_at, end_at) 内的整点小时桶，例如 10:00-12:00
  覆盖 ``10:00`` 与 ``11:00`` 两个小时。
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable

UTC_TZ = timezone.utc
HOUR_KEY_FMT = "%Y-%m-%dT%H:%M:%SZ"
DATE_FMT = "%Y-%m-%d"


class TimeParseError(ValueError):
    """时间字符串无法解析为 UTC 整点。"""


def utc_now() -> datetime:
    return datetime.now(tz=UTC_TZ)


def now_iso() -> str:
    return utc_now().strftime(HOUR_KEY_FMT)


def hour_key(dt: datetime) -> str:
    """把（带时区的） datetime 归一化为 UTC 整点小时键。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC_TZ)
    dt = dt.astimezone(UTC_TZ)
    if dt.minute != 0 or dt.second != 0 or dt.microsecond != 0:
        raise TimeParseError(f"不是整点小时: {dt.isoformat()}")
    return dt.strftime(HOUR_KEY_FMT)


def parse_hour(value: str) -> str:
    """解析小时输入并返回规范化的 UTC 整点键。

    接受 ``2026-11-18T10:00:00Z``、``2026-11-18T10:00+00:00``、
    ``2026-11-18 10:00:00``（裸时间按 UTC 处理）等形式；
    非整点或无法解析时抛出 :class:`TimeParseError`。
    """
    if not isinstance(value, str) or not value.strip():
        raise TimeParseError("小时不能为空")
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise TimeParseError(f"无法解析小时: {value!r}") from exc
    return hour_key(dt)


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise TimeParseError(f"日期必须是 YYYY-MM-DD: {value!r}") from exc


def hour_key_for(day: date, hour: int) -> str:
    return f"{day.isoformat()}T{hour:02d}:00:00Z"


def hour_datetime(day: date, hour: int) -> datetime:
    """day 日 hour 点（hour 可取 24，表示次日 00:00）的 UTC datetime。"""
    if hour == 24:
        return datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC_TZ)
    if not 0 <= hour <= 23:
        raise ValueError(f"小时越界: {hour}")
    return datetime.combine(day, time(hour=hour), tzinfo=UTC_TZ)


def format_dt(dt: datetime) -> str:
    return dt.astimezone(UTC_TZ).strftime(HOUR_KEY_FMT)


def iter_hour_keys(start: datetime, end: datetime) -> list[str]:
    """枚举半开区间 [start, end) 内的整点小时键。"""
    if end < start:
        raise ValueError("end 早于 start")
    keys: list[str] = []
    cur = start
    while cur < end:
        keys.append(hour_key(cur))
        cur += timedelta(hours=1)
    return keys


def is_workday(day: date) -> bool:
    """周一至周五。"""
    return day.weekday() < 5


def previous_workdays(day: date, count: int) -> list[date]:
    """返回 day 之前（不含 day）最近的 count 个工作日，按最近在前排序。"""
    result: list[date] = []
    cur = day - timedelta(days=1)
    while len(result) < count:
        if is_workday(cur):
            result.append(cur)
        cur -= timedelta(days=1)
    return result


def dedupe_keep_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out
