"""核算与报数工作流的领域服务。

所有核算都在单个 SQLite 只读事务中完成：事务开始后的第一次读建立快照，
因此一次查询涉及的活动、生效电量、基准日选择始终来自同一份已提交数据。

按场汇总（``compute_site_accounting``）尤其如此：整场全部活动的清单读取、
逐场核算共用同一个读事务快照，保证汇总内每条明细的 ``data_revision`` 一致，
且汇总进行中其它请求提交的补报/更正/复核/活动增删要么整体可见（下一次查询）、
要么整体不可见（本次查询），不会出现退回前后电量混用或清单活动中途消失导致 404。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import date, timedelta
from typing import Any, Optional

from . import config
from .db import bump_revision, get_revision, transaction
from .errors import ConflictError, NotFoundError, ValidationError
from .timeutil import (
    format_dt,
    hour_datetime,
    hour_key_for,
    iter_hour_keys,
    now_iso,
    parse_date,
)


# --------------------------------------------------------------------------- #
# 通用序列化 / 标识
# --------------------------------------------------------------------------- #

def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


def site_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {"site_id": row["site_id"], "name": row["name"], "created_at": row["created_at"]}


def activity_dict(row: sqlite3.Row) -> dict[str, Any]:
    day = parse_date(row["activity_date"])
    start_dt = hour_datetime(day, row["start_hour"])
    end_dt = hour_datetime(day, row["end_hour"])
    return {
        "activity_id": row["activity_id"],
        "site_id": row["site_id"],
        "activity_date": row["activity_date"],
        "start_hour": row["start_hour"],
        "end_hour": row["end_hour"],
        "start_at": format_dt(start_dt),
        "end_at": format_dt(end_dt),
        "hours": iter_hour_keys(start_dt, end_dt),
        "duration_hours": row["end_hour"] - row["start_hour"],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def reading_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "site_id": row["site_id"],
        "hour": row["hour"],
        "kwh": row["kwh"],
        "effective_report_id": row["effective_report_id"],
        "version": row["version"],
        "updated_at": row["updated_at"],
    }


def report_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "report_id": row["report_id"],
        "site_id": row["site_id"],
        "hour": row["hour"],
        "kwh": row["kwh"],
        "report_kind": row["report_kind"],
        "review_state": row["review_state"],
        "prev_report_id": row["prev_report_id"],
        "submitted_by": row["submitted_by"],
        "note": row["note"],
        "submitted_at": row["submitted_at"],
        "reviewed_by": row["reviewed_by"],
        "reviewed_at": row["reviewed_at"],
        "review_note": row["review_note"],
    }


def ensure_site(conn: sqlite3.Connection, site_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sites WHERE site_id=?", (site_id,)).fetchone()
    if row is None:
        raise NotFoundError("site", site_id)
    return row


# --------------------------------------------------------------------------- #
# 场地
# --------------------------------------------------------------------------- #

def create_site(conn: sqlite3.Connection, site_id: str, name: Optional[str]) -> dict[str, Any]:
    with transaction(conn, immediate=True):
        exists = conn.execute("SELECT 1 FROM sites WHERE site_id=?", (site_id,)).fetchone()
        if exists:
            raise ConflictError(f"场地已存在: {site_id}", {"site_id": site_id})
        conn.execute(
            "INSERT INTO sites(site_id, name) VALUES (?, ?)",
            (site_id, name or site_id),
        )
        bump_revision(conn)
        row = conn.execute("SELECT * FROM sites WHERE site_id=?", (site_id,)).fetchone()
    return site_dict(row)


def list_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM response_activities a WHERE a.site_id=s.site_id) AS activity_count,
               (SELECT COUNT(*) FROM hourly_readings r WHERE r.site_id=s.site_id) AS reading_hour_count
        FROM sites s ORDER BY s.created_at, s.site_id
        """
    ).fetchall()
    result = []
    for r in rows:
        d = site_dict(r)
        d["activity_count"] = r["activity_count"]
        d["reading_hour_count"] = r["reading_hour_count"]
        result.append(d)
    return result


def get_site(conn: sqlite3.Connection, site_id: str) -> dict[str, Any]:
    return site_dict(ensure_site(conn, site_id))


# --------------------------------------------------------------------------- #
# 响应活动
# --------------------------------------------------------------------------- #

def create_activity(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    activity_date: str,
    start_hour: int,
    end_hour: int,
    activity_id: Optional[str] = None,
    note: str = "",
) -> dict[str, Any]:
    day = parse_date(activity_date)  # 校验日期
    if not (0 <= start_hour <= 23 and 1 <= end_hour <= 24 and start_hour < end_hour):
        raise ValidationError("活动整点区间非法：需 0<=start<end<=24")
    ensure_site(conn, site_id)

    aid = activity_id or f"ACT-{day.isoformat().replace('-', '')}-{site_id}-{start_hour:02d}{end_hour:02d}-{uuid.uuid4().hex[:8]}"
    with transaction(conn, immediate=True):
        if conn.execute("SELECT 1 FROM response_activities WHERE activity_id=?", (aid,)).fetchone():
            raise ConflictError(f"活动 ID 已存在: {aid}", {"activity_id": aid})
        # 同一场地、同一 UTC 日的半开区间重叠判定；首尾相接不算重叠。
        overlap = conn.execute(
            """
            SELECT activity_id, start_hour, end_hour FROM response_activities
            WHERE site_id=? AND activity_date=? AND start_hour < ? AND end_hour > ?
            """,
            (site_id, day.isoformat(), end_hour, start_hour),
        ).fetchall()
        if overlap:
            raise ConflictError(
                "同一场地当日活动时段不得重叠（首尾相接允许）",
                {
                    "overlapping_activities": [dict(r) for r in overlap],
                    "requested": {"start_hour": start_hour, "end_hour": end_hour},
                },
            )
        conn.execute(
            """
            INSERT INTO response_activities
                (activity_id, site_id, activity_date, start_hour, end_hour, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (aid, site_id, day.isoformat(), start_hour, end_hour, note),
        )
        bump_revision(conn)
        row = conn.execute("SELECT * FROM response_activities WHERE activity_id=?", (aid,)).fetchone()
    return activity_dict(row)


def list_activities(
    conn: sqlite3.Connection, site_id: Optional[str] = None, activity_date: Optional[str] = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM response_activities WHERE 1=1"
    params: list[Any] = []
    if site_id:
        sql += " AND site_id=?"
        params.append(site_id)
    if activity_date:
        parse_date(activity_date)
        sql += " AND activity_date=?"
        params.append(activity_date)
    sql += " ORDER BY activity_date, start_hour, activity_id"
    return [activity_dict(r) for r in conn.execute(sql, params).fetchall()]


def get_activity_row(conn: sqlite3.Connection, activity_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM response_activities WHERE activity_id=?", (activity_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("activity", activity_id)
    return row


def delete_activity(conn: sqlite3.Connection, activity_id: str) -> dict[str, Any]:
    get_activity_row(conn, activity_id)
    with transaction(conn, immediate=True):
        conn.execute("DELETE FROM response_activities WHERE activity_id=?", (activity_id,))
        bump_revision(conn)
    return {"deleted": True, "activity_id": activity_id}


# --------------------------------------------------------------------------- #
# 电量报数 / 补报 / 更正 / 复核
# --------------------------------------------------------------------------- #

def _insert_report(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    report_kind: str,
    review_state: str,
    prev_report_id: Optional[str],
    submitted_by: str,
    note: str,
) -> sqlite3.Row:
    report_id = new_id("RPT")
    return conn.execute(
        """
        INSERT INTO reading_reports
            (report_id, site_id, hour, kwh, report_kind, review_state,
             prev_report_id, submitted_by, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING *
        """,
        (report_id, site_id, hour, kwh, report_kind, review_state,
         prev_report_id, submitted_by, note),
    ).fetchone()


def submit_reading(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    report_type: str = "initial",
    submitted_by: str = "",
    note: str = "",
) -> dict[str, Any]:
    """首次上报或对缺报小时的补报：写入后立即成为该小时生效值。"""
    ensure_site(conn, site_id)
    if report_type not in ("initial", "supplement"):
        raise ValidationError("report_type 只能是 initial 或 supplement")
    with transaction(conn, immediate=True):
        current = conn.execute(
            "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
        ).fetchone()
        if current is not None:
            raise ConflictError(
                f"小时 {hour} 已有生效电量；修改请走更正接口 /api/v1/corrections",
                {"hour": hour, "current": reading_dict(current)},
            )
        report = _insert_report(
            conn,
            site_id=site_id,
            hour=hour,
            kwh=kwh,
            report_kind=report_type,
            review_state="none",
            prev_report_id=None,
            submitted_by=submitted_by,
            note=note,
        )
        reading = conn.execute(
            """
            INSERT INTO hourly_readings(site_id, hour, kwh, effective_report_id, version)
            VALUES (?, ?, ?, ?, 1)
            RETURNING *
            """,
            (site_id, hour, kwh, report["report_id"]),
        ).fetchone()
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(report),
            "reading": reading_dict(reading),
        }


def submit_readings_bulk(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> dict[str, Any]:
    """批量上报/补报，单事务原子提交；任一小时已存在则整批失败。"""
    if not items:
        raise ValidationError("批量电量不能为空")
    site_ids = {str(it["site_id"]) for it in items}
    with transaction(conn, immediate=True):
        for sid in site_ids:
            ensure_site(conn, sid)
        results: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            site_id = str(item["site_id"])
            hour = str(item["hour"])
            kwh = float(item["kwh"])
            report_type = str(item.get("report_type") or "initial")
            if report_type not in ("initial", "supplement"):
                raise ValidationError(f"第 {index} 条 report_type 非法: {report_type}")
            current = conn.execute(
                "SELECT 1 FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
            ).fetchone()
            if current is not None:
                raise ConflictError(
                    f"第 {index} 条小时 {hour} 已有生效电量；修改请走更正接口",
                    {"index": index, "hour": hour},
                )
            report = _insert_report(
                conn,
                site_id=site_id,
                hour=hour,
                kwh=kwh,
                report_kind=report_type,
                review_state="none",
                prev_report_id=None,
                submitted_by=str(item.get("submitted_by") or ""),
                note=str(item.get("note") or ""),
            )
            conn.execute(
                """
                INSERT INTO hourly_readings(site_id, hour, kwh, effective_report_id, version)
                VALUES (?, ?, ?, ?, 1)
                """,
                (site_id, hour, kwh, report["report_id"]),
            )
            results.append({"hour": hour, "report_id": report["report_id"], "kwh": kwh})
        revision = bump_revision(conn)
    return {"ok": True, "data_revision": revision, "inserted": len(results), "items": results}


def submit_correction(
    conn: sqlite3.Connection,
    *,
    site_id: str,
    hour: str,
    kwh: float,
    submitted_by: str = "",
    note: str = "",
) -> dict[str, Any]:
    """更正（改报）已有小时电量。

    提交后新值即进入“当前已提交数据”并参与核算（临时生效）；该改报处于
    pending，等待复核。同一 (site, hour) 同时只允许一笔待复核改报，
    保证退回时可以明确还原到唯一原数据。
    """
    ensure_site(conn, site_id)
    with transaction(conn, immediate=True):
        current = conn.execute(
            "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?", (site_id, hour)
        ).fetchone()
        if current is None:
            raise ConflictError(
                f"小时 {hour} 尚无实测电量，不能更正；缺报请先用 /api/v1/readings 补报",
                {"hour": hour},
            )
        pending = conn.execute(
            """
            SELECT report_id FROM reading_reports
            WHERE site_id=? AND hour=? AND review_state='pending'
            LIMIT 1
            """,
            (site_id, hour),
        ).fetchone()
        if pending is not None:
            raise ConflictError(
                "该小时已有待复核改报，请先复核（通过或退回）后再提交新的更正",
                {"pending_report_id": pending["report_id"]},
            )
        report = _insert_report(
            conn,
            site_id=site_id,
            hour=hour,
            kwh=kwh,
            report_kind="correction",
            review_state="pending",
            prev_report_id=current["effective_report_id"],
            submitted_by=submitted_by,
            note=note,
        )
        reading = conn.execute(
            """
            UPDATE hourly_readings
               SET kwh=?, effective_report_id=?, version=version+1,
                   updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
             WHERE site_id=? AND hour=?
            RETURNING *
            """,
            (kwh, report["report_id"], site_id, hour),
        ).fetchone()
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(report),
            "reading": reading_dict(reading),
        }


def review_report(
    conn: sqlite3.Connection,
    report_id: str,
    *,
    approve: bool,
    reviewed_by: str = "",
    note: Optional[str] = None,
) -> dict[str, Any]:
    """复核一笔改报。

    - 通过：改报保持为生效值（状态 approved）。
    - 退回：改报标记 rejected，并把该小时生效值还原为被替代的原报告，
      之后核算继续按原数据出数。
    """
    with transaction(conn, immediate=True):
        report = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if report is None:
            raise NotFoundError("report", report_id)
        if report["report_kind"] != "correction":
            raise ConflictError("只有更正（改报）报告需要复核", {"report_id": report_id})
        if report["review_state"] != "pending":
            raise ConflictError(
                f"该改报已复核，当前状态为 {report['review_state']}",
                {"report_id": report_id, "review_state": report["review_state"]},
            )

        review_note = note or ""
        if not approve and note is None:
            review_note = "复核退回"
        new_state = "approved" if approve else "rejected"
        conn.execute(
            """
            UPDATE reading_reports
               SET review_state=?, reviewed_by=?, reviewed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                   review_note=?
             WHERE report_id=?
            """,
            (new_state, reviewed_by, review_note, report_id),
        )

        if not approve:
            prev = conn.execute(
                "SELECT * FROM reading_reports WHERE report_id=?", (report["prev_report_id"],)
            ).fetchone()
            if prev is None:  # 理论上不会发生
                raise ConflictError("改报对应的原报告缺失，无法还原原数据")
            conn.execute(
                """
                UPDATE hourly_readings
                   SET kwh=?, effective_report_id=?, version=version+1,
                       updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                 WHERE site_id=? AND hour=?
                """,
                (prev["kwh"], prev["report_id"], report["site_id"], report["hour"]),
            )

        reading = conn.execute(
            "SELECT * FROM hourly_readings WHERE site_id=? AND hour=?",
            (report["site_id"], report["hour"]),
        ).fetchone()
        updated_report = conn.execute(
            "SELECT * FROM reading_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        revision = bump_revision(conn)
        return {
            "ok": True,
            "data_revision": revision,
            "report": report_dict(updated_report),
            "reading": reading_dict(reading),
        }


def list_readings(
    conn: sqlite3.Connection, site_id: str, start: Optional[str] = None, end: Optional[str] = None
) -> list[dict[str, Any]]:
    ensure_site(conn, site_id)
    sql = """
        SELECT h.site_id, h.hour, h.kwh, h.effective_report_id, h.version, h.updated_at,
               r.report_kind, r.review_state, r.submitted_by, r.submitted_at AS report_submitted_at
          FROM hourly_readings h
          JOIN reading_reports r ON r.report_id = h.effective_report_id
         WHERE h.site_id=?
    """
    params: list[Any] = [site_id]
    if start:
        sql += " AND h.hour >= ?"
        params.append(start)
    if end:
        sql += " AND h.hour <= ?"
        params.append(end)
    sql += " ORDER BY h.hour"
    rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        d = reading_dict(r)
        d["report_kind"] = r["report_kind"]
        d["review_state"] = r["review_state"]
        d["submitted_by"] = r["submitted_by"]
        d["report_submitted_at"] = r["report_submitted_at"]
        result.append(d)
    return result


def list_reports(
    conn: sqlite3.Connection,
    *,
    site_id: Optional[str] = None,
    hour: Optional[str] = None,
    state: Optional[str] = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM reading_reports WHERE 1=1"
    params: list[Any] = []
    if site_id:
        sql += " AND site_id=?"
        params.append(site_id)
    if hour:
        sql += " AND hour=?"
        params.append(hour)
    if state:
        sql += " AND review_state=?"
        params.append(state)
    sql += " ORDER BY submitted_at DESC, report_id DESC LIMIT ?"
    params.append(min(max(limit, 1), 2000))
    return [report_dict(r) for r in conn.execute(sql, params).fetchall()]


# --------------------------------------------------------------------------- #
# 时间窗口与基准日
# --------------------------------------------------------------------------- #

def find_next_activity(
    conn: sqlite3.Connection, site_id: str, act_row: sqlite3.Row
) -> Optional[sqlite3.Row]:
    """同一场地、同一活动日中，开始时刻不早于本活动结束时刻的最早一场。

    恢复期不会越过 UTC 当日结束，因此只需在当日活动中寻找截断者。
    """
    return conn.execute(
        """
        SELECT * FROM response_activities
         WHERE site_id=? AND activity_date=? AND start_hour >= ?
           AND activity_id <> ?
         ORDER BY start_hour ASC, activity_id ASC
         LIMIT 1
        """,
        (site_id, act_row["activity_date"], act_row["end_hour"], act_row["activity_id"]),
    ).fetchone()


def build_recovery(act: dict[str, Any], next_act: Optional[dict[str, Any]]) -> dict[str, Any]:
    """构建恢复期窗口：活动结束起最多 2 小时，被下一场活动或当日结束截断。"""
    day = parse_date(act["activity_date"])
    rec_start = hour_datetime(day, act["end_hour"])
    max_end = rec_start + timedelta(hours=config.RECOVERY_MAX_HOURS)
    day_end = hour_datetime(day, 24)

    bounds: list[tuple[str, Any]] = [("max_duration", max_end), ("day_end", day_end)]
    next_info = None
    if next_act is not None:
        nday = parse_date(next_act["activity_date"])
        next_start = hour_datetime(nday, next_act["start_hour"])
        bounds.append(("next_activity", next_start))
        next_info = {
            "activity_id": next_act["activity_id"],
            "start_at": next_act["start_at"],
            "note": next_act.get("note", ""),
        }

    # 最早到达的边界决定恢复期终点；同一时刻命中多个边界时，
    # 优先认定外部截断原因（下一场活动 > 当日结束 > 满 2 小时）。
    priority = {"next_activity": 0, "day_end": 1, "max_duration": 2}
    limit_reason, end_at = min(bounds, key=lambda b: (b[1], priority[b[0]]))

    hours = iter_hour_keys(rec_start, end_at)
    duration = len(hours)
    truncated_by = None
    if duration < config.RECOVERY_MAX_HOURS:
        if limit_reason == "next_activity" and next_info is not None:
            truncated_by = {"type": "next_activity", **next_info}
        elif limit_reason == "day_end":
            truncated_by = {"type": "day_end", "at": format_dt(day_end)}
        elif limit_reason == "next_activity":
            truncated_by = {"type": "next_activity", **(next_info or {})}

    return {
        "start_at": format_dt(rec_start),
        "end_at": format_dt(end_at),
        "hours": hours,
        "duration_hours": duration,
        "max_duration_hours": config.RECOVERY_MAX_HOURS,
        "boundary_limit": limit_reason,
        "truncated_by": truncated_by,
        "next_activity": next_info,
    }


def select_baseline_days(
    conn: sqlite3.Connection,
    site_id: str,
    activity_day: date,
    required_hours: list[int],
) -> tuple[list[date], int]:
    """从活动日前一天起向前找最近 5 个：工作日、该场地当日无响应活动、
    且活动+恢复对应小时的生效电量全部齐报的日期。

    返回（按最近在前排序的基准日列表, 扫描的日历天数）。
    """
    selected: list[date] = []
    cur = activity_day - timedelta(days=1)
    scanned = 0
    while len(selected) < config.BASELINE_DAYS_NEEDED and scanned < config.BASELINE_LOOKBACK_DAYS:
        scanned += 1
        if cur.weekday() < 5:  # 周一至周五
            day_activity = conn.execute(
                "SELECT 1 FROM response_activities WHERE site_id=? AND activity_date=? LIMIT 1",
                (site_id, cur.isoformat()),
            ).fetchone()
            if day_activity is None:
                keys = [hour_key_for(cur, h) for h in required_hours]
                placeholders = ",".join("?" for _ in keys)
                rows = conn.execute(
                    f"SELECT hour FROM hourly_readings WHERE site_id=? AND hour IN ({placeholders})",
                    [site_id, *keys],
                ).fetchall()
                found = {r["hour"] for r in rows}
                if len(found) == len(keys):
                    selected.append(cur)
        cur -= timedelta(days=1)
    return selected, scanned


# --------------------------------------------------------------------------- #
# 核算
# --------------------------------------------------------------------------- #

def _snapshot_hash(revision: int, payload: dict[str, Any]) -> str:
    body = {
        "data_revision": revision,
        "activity_id": payload["activity_id"],
        "window_hours": payload["window_hours"],
        "baseline_days": payload["baseline_days"],
        "readings": payload["readings"],
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_accounting_snapshot(
    conn: sqlite3.Connection, site_id: str, activity_id: str
) -> dict[str, Any]:
    """在调用方已开启的事务内，读取单场核算所需的全部数据。

    本函数不自行开关事务，因此既可用于单场核算的独立读事务，也可作为
    按场汇总大快照事务中的逐场读取——所有读取都落在同一份数据库快照上。
    """
    act_row = conn.execute(
        "SELECT * FROM response_activities WHERE activity_id=?", (activity_id,)
    ).fetchone()
    if act_row is None:
        raise NotFoundError("activity", activity_id)
    if act_row["site_id"] != site_id:
        raise NotFoundError("activity", f"{site_id}/{activity_id}")
    site_row = ensure_site(conn, site_id)
    revision = get_revision(conn)

    act = activity_dict(act_row)
    next_row = find_next_activity(conn, site_id, act_row)
    next_act = activity_dict(next_row) if next_row is not None else None
    recovery = build_recovery(act, next_act)

    activity_hours: list[str] = act["hours"]
    recovery_hours: list[str] = recovery["hours"]
    window_hours = activity_hours + recovery_hours
    required_hour_ints = sorted({int(k[11:13]) for k in window_hours})

    activity_day = parse_date(act["activity_date"])
    baseline_days, scanned_days = select_baseline_days(
        conn, site_id, activity_day, required_hour_ints
    )

    all_keys = list(window_hours)
    for d in baseline_days:
        all_keys.extend(hour_key_for(d, h) for h in required_hour_ints)
    readings_map: dict[str, sqlite3.Row] = {}
    if all_keys:
        placeholders = ",".join("?" for _ in all_keys)
        for r in conn.execute(
            f"SELECT * FROM hourly_readings WHERE site_id=? AND hour IN ({placeholders})",
            [site_id, *all_keys],
        ).fetchall():
            readings_map[r["hour"]] = r

    snapshot_hash = _snapshot_hash(
        revision,
        {
            "activity_id": activity_id,
            "window_hours": window_hours,
            "baseline_days": [d.isoformat() for d in baseline_days],
            "readings": [
                {
                    "hour": k,
                    "kwh": readings_map[k]["kwh"],
                    "report_id": readings_map[k]["effective_report_id"],
                    "version": readings_map[k]["version"],
                }
                for k in sorted(readings_map)
            ],
        },
    )
    return {
        "site_id": site_id,
        "site_row": site_row,
        "revision": revision,
        "act": act,
        "next_act": next_act,
        "recovery": recovery,
        "activity_hours": activity_hours,
        "recovery_hours": recovery_hours,
        "required_hour_ints": required_hour_ints,
        "baseline_days": baseline_days,
        "scanned_days": scanned_days,
        "readings_map": readings_map,
        "snapshot_hash": snapshot_hash,
    }


def _assemble_accounting_result(snapshot: dict[str, Any]) -> dict[str, Any]:
    """根据快照数据纯计算并组装核算响应（不读库、不写库）。"""
    site_id = snapshot["site_id"]
    site_row = snapshot["site_row"]
    revision = snapshot["revision"]
    act = snapshot["act"]
    recovery = snapshot["recovery"]
    activity_hours = snapshot["activity_hours"]
    recovery_hours = snapshot["recovery_hours"]
    required_hour_ints = snapshot["required_hour_ints"]
    baseline_days = snapshot["baseline_days"]
    scanned_days = snapshot["scanned_days"]
    readings_map = snapshot["readings_map"]
    snapshot_hash = snapshot["snapshot_hash"]

    # ---- 组装基准与逐小时明细（纯计算，不再读库） ----
    baseline_days_iso = [d.isoformat() for d in baseline_days]
    hourly_mean: dict[str, float] = {}
    baseline_series: dict[str, Any] = {}
    for h in required_hour_ints:
        per_day: dict[str, Optional[float]] = {}
        values: list[float] = []
        for d in baseline_days:
            key = hour_key_for(d, h)
            row = readings_map.get(key)
            value = float(row["kwh"]) if row is not None else None
            per_day[d.isoformat()] = value
            if value is not None:
                values.append(value)
        mean = round(sum(values) / len(values), 6) if values else None
        hourly_mean[str(h)] = mean if mean is not None else None
        baseline_series[str(h)] = {"mean_kwh": mean, "values_by_day": per_day}

    detail: list[dict[str, Any]] = []
    missing_actual: list[str] = []
    peak_terms: list[float] = []
    rebound_terms: list[float] = []
    gross_excess: list[float] = []

    def _add_hour(key: str, window: str) -> None:
        h = int(key[11:13])
        base = hourly_mean.get(str(h))
        row = readings_map.get(key)
        actual = float(row["kwh"]) if row is not None else None
        if actual is None:
            missing_actual.append(key)
        item: dict[str, Any] = {
            "hour": key,
            "hour_of_day": h,
            "window": window,
            "baseline_kwh": base,
            "actual_kwh": actual,
            "effective_report_id": row["effective_report_id"] if row is not None else None,
        }
        if base is not None and actual is not None:
            if window == "activity":
                term = round(base - actual, 6)
                item["peak_term_kwh"] = term
                peak_terms.append(term)
            else:
                term = round(actual - base, 6)
                item["rebound_term_kwh"] = term
                item["excess_over_baseline_kwh"] = round(max(0.0, actual - base), 6)
                rebound_terms.append(term)
                gross_excess.append(max(0.0, actual - base))
        detail.append(item)

    for key in activity_hours:
        _add_hour(key, "activity")
    for key in recovery_hours:
        _add_hour(key, "recovery")

    pending_reasons: list[dict[str, str]] = []
    if missing_actual:
        pending_reasons.append(
            {
                "code": "missing_actuals",
                "message": f"活动/恢复时段有 {len(missing_actual)} 个 UTC 整点缺少已提交实测电量，需补报后核算",
            }
        )
    baseline_shortfall = None
    if len(baseline_days) < config.BASELINE_DAYS_NEEDED:
        baseline_shortfall = {
            "needed_days": config.BASELINE_DAYS_NEEDED,
            "found_days": len(baseline_days),
            "selected_days": baseline_days_iso,
            "scanned_calendar_days": scanned_days,
        }
        pending_reasons.append(
            {
                "code": "insufficient_baseline_days",
                "message": (
                    f"活动日前仅找到 {len(baseline_days)} 个合格基准日"
                    f"（需要 {config.BASELINE_DAYS_NEEDED} 个最近的无响应且对应小时齐报工作日）"
                ),
            }
        )

    computed = not pending_reasons
    metrics = None
    if computed:
        peak = round(sum(peak_terms), 6)
        rebound = round(sum(rebound_terms), 6)
        metrics = {
            "peak_shaving_kwh": peak,
            "rebound_kwh": rebound,
            "net_reduction_kwh": round(peak - rebound, 6),
            "rebound_gross_excess_kwh": round(sum(gross_excess), 6),
            "convention": (
                "削峰=Σ活动期(基准-实测)；反弹=Σ恢复期(实测-基准)的逐小时差额（含低于基准的负项）；"
                "净削减=削峰-反弹。rebound_gross_excess_kwh 为逐小时正超出之和，仅供对照。"
            ),
        }

    return {
        "status": "computed" if computed else "pending_verification",
        "pending_reasons": pending_reasons,
        "site_id": site_id,
        "site_name": site_row["name"],
        "activity": act,
        "windows": {
            "activity": {
                "start_at": act["start_at"],
                "end_at": act["end_at"],
                "hours": activity_hours,
                "duration_hours": act["duration_hours"],
            },
            "recovery": recovery,
        },
        "baseline": {
            "rule": (
                "活动及恢复时段共用活动日前最近5个无响应且对应小时齐报的工作日"
                "（UTC 周一至周五），对应小时逐小时算术均值"
            ),
            "needed_days": config.BASELINE_DAYS_NEEDED,
            "used_days": baseline_days_iso,
            "days_most_recent_first": baseline_days_iso,
            "scanned_calendar_days": scanned_days,
            "hourly_mean_kwh": hourly_mean,
            "series": baseline_series,
        },
        "hourly_detail": detail,
        "missing_actual_hours": missing_actual,
        "baseline_shortfall": baseline_shortfall,
        "metrics": metrics,
        "data_revision": revision,
        "snapshot_hash": snapshot_hash,
        "computed_at": now_iso(),
    }


def compute_accounting(
    conn: sqlite3.Connection,
    site_id: str,
    activity_id: str,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """按任务口径计算单场活动的削峰 / 反弹 / 净削减。

    读取阶段在单个延迟读事务内完成（事务内首次读建立快照），随后提交、
    在事务外做纯计算；``persist=True`` 时再以独立写事务落一条
    ``accounting_runs`` 留痕。
    """
    # 单个读事务 = 同一份已提交数据快照。
    conn.execute("BEGIN")
    try:
        snapshot = _load_accounting_snapshot(conn, site_id, activity_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    result = _assemble_accounting_result(snapshot)

    run_id: Optional[int] = None
    if persist:
        with transaction(conn, immediate=True):
            cur = conn.execute(
                """
                INSERT INTO accounting_runs
                    (site_id, activity_id, status, snapshot_hash, data_revision,
                     request_json, result_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    site_id,
                    activity_id,
                    result["status"],
                    snapshot["snapshot_hash"],
                    snapshot["revision"],
                    json.dumps(
                        {"site_id": site_id, "activity_id": activity_id},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    json.dumps(result, ensure_ascii=False, sort_keys=True),
                ),
            )
            run_id = int(cur.lastrowid)
            result["accounting_run_id"] = run_id
            conn.execute(
                "UPDATE accounting_runs SET result_json=? WHERE run_id=?",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), run_id),
            )
    return result


def compute_site_accounting(conn: sqlite3.Connection, site_id: str) -> dict[str, Any]:
    """按场汇总：该场地全部活动在**同一个读事务快照**内完成核算。

    一致性保证
    ----------
    - 活动清单、决定恢复期的下一场活动、基准日筛选与全部生效电量，都从事务
      首次读建立的同一份已提交快照读取；其它连接在本事务期间提交的
      补报/更正/复核/活动增删对本次查询整体不可见，因此每条明细的
      ``data_revision`` 必然相同，也不会出现清单活动中途被删导致的 404。
    - 查询本身只读：不写入 ``accounting_runs`` 或任何业务表；事务结束后
      下一次无并发写入的查询即看到最新已提交数据。
    """
    conn.execute("BEGIN")
    try:
        # 场地不存在仍按既有约定返回 404（在快照事务内判定并回滚）。
        ensure_site(conn, site_id)
        act_rows = conn.execute(
            """
            SELECT * FROM response_activities
             WHERE site_id=?
             ORDER BY activity_date, start_hour, activity_id
            """,
            (site_id,),
        ).fetchall()
        snapshots = [
            _load_accounting_snapshot(conn, site_id, row["activity_id"])
            for row in act_rows
        ]
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    results = [_assemble_accounting_result(snap) for snap in snapshots]
    revisions = {snap["revision"] for snap in snapshots}
    if len(revisions) > 1:  # 理论上不可达：同一事务内修订号恒定
        raise RuntimeError(
            f"按场汇总快照内 data_revision 不一致: {sorted(revisions)}"
        )
    summary = [
        {
            "activity_id": r["activity"]["activity_id"],
            "activity_date": r["activity"]["activity_date"],
            "status": r["status"],
            "metrics": r["metrics"],
            "pending_reasons": r["pending_reasons"],
            "accounting_run_id": r.get("accounting_run_id"),
        }
        for r in results
    ]
    return {
        "site_id": site_id,
        "activity_count": len(results),
        "accounting": summary,
        "details": results,
    }


def list_accounting_runs(
    conn: sqlite3.Connection, site_id: Optional[str] = None, limit: int = 50
) -> list[dict[str, Any]]:
    sql = "SELECT run_id, site_id, activity_id, status, snapshot_hash, data_revision, created_at FROM accounting_runs"
    params: list[Any] = []
    if site_id:
        sql += " WHERE site_id=?"
        params.append(site_id)
    sql += " ORDER BY run_id DESC LIMIT ?"
    params.append(min(max(limit, 1), 500))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_accounting_run(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM accounting_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise NotFoundError("accounting_run", str(run_id))
    result = json.loads(row["result_json"])
    result["run"] = {
        "run_id": row["run_id"],
        "site_id": row["site_id"],
        "activity_id": row["activity_id"],
        "status": row["status"],
        "snapshot_hash": row["snapshot_hash"],
        "data_revision": row["data_revision"],
        "created_at": row["created_at"],
    }
    return result
