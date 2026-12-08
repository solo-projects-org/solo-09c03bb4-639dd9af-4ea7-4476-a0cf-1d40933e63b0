"""SQLite 连接与表结构。

设计要点
--------
- ``reading_reports`` 是不可变的报数事件流水：常规上报 / 补报 / 更正（改报），
  更正带复核状态（pending / approved / rejected）与被替代报告指针。
- ``hourly_readings`` 是每个 (site, hour) 当前“已提交数据集”中的生效值，
  核算只读取这张表，保证一次查询看到同一份数据。
- 更正提交后即作为当前提交数据生效（临时值）；复核退回时把生效指针还原到
  原报告，原数据始终保留在流水里。
- ``accounting_runs`` 持久化每次核算的状态、输入快照哈希与结果，便于复核/重放。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sites (
    site_id TEXT PRIMARY KEY,
    name    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS response_activities (
    activity_id   TEXT PRIMARY KEY,
    site_id       TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    activity_date TEXT NOT NULL,              -- UTC 日历日 YYYY-MM-DD
    start_hour    INTEGER NOT NULL CHECK (start_hour BETWEEN 0 AND 23),
    end_hour      INTEGER NOT NULL CHECK (end_hour BETWEEN 1 AND 24),
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK (start_hour < end_hour)
);
CREATE INDEX IF NOT EXISTS idx_activities_site_date
    ON response_activities(site_id, activity_date, start_hour);

CREATE TABLE IF NOT EXISTS reading_reports (
    report_id           TEXT PRIMARY KEY,
    site_id             TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    hour                TEXT NOT NULL,        -- UTC 整点键
    kwh                 REAL NOT NULL CHECK (kwh >= 0),
    report_kind         TEXT NOT NULL CHECK (report_kind IN ('initial','supplement','correction')),
    review_state        TEXT NOT NULL CHECK (review_state IN ('none','pending','approved','rejected')),
    prev_report_id      TEXT REFERENCES reading_reports(report_id),
    submitted_by        TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    submitted_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    reviewed_by         TEXT,
    reviewed_at         TEXT,
    review_note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_reports_site_hour
    ON reading_reports(site_id, hour, submitted_at);
CREATE INDEX IF NOT EXISTS idx_reports_review
    ON reading_reports(review_state, submitted_at);

CREATE TABLE IF NOT EXISTS hourly_readings (
    site_id             TEXT NOT NULL REFERENCES sites(site_id) ON DELETE CASCADE,
    hour                TEXT NOT NULL,
    kwh                 REAL NOT NULL CHECK (kwh >= 0),
    effective_report_id TEXT NOT NULL REFERENCES reading_reports(report_id) ON DELETE CASCADE,
    version             INTEGER NOT NULL DEFAULT 1,
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (site_id, hour)
);
CREATE INDEX IF NOT EXISTS idx_readings_site_hour ON hourly_readings(site_id, hour);

CREATE TABLE IF NOT EXISTS accounting_runs (
    run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id         TEXT NOT NULL,
    activity_id     TEXT NOT NULL,
    status          TEXT NOT NULL,           -- computed | pending_verification
    snapshot_hash   TEXT NOT NULL,
    data_revision   INTEGER NOT NULL,
    request_json    TEXT NOT NULL,
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_runs_site ON accounting_runs(site_id, run_id);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta(key, value) VALUES ('dataset_revision', '0');
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个连接。使用 autocommit 模式，事务由服务层显式控制。

    ``check_same_thread=False``：FastAPI 依赖注入创建的连接可能在线程池的
    不同工作线程中执行与关闭；事务边界完全由服务层显式 ``BEGIN/COMMIT``
    控制（autocommit 隔离），不存在隐式共享事务，因此允许跨线程使用。
    """
    path = db_path or config.DB_PATH
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path, timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """建表并开启 WAL（持久化库时）。"""
    conn.executescript(SCHEMA)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        # 内存库或特殊文件系统上 WAL 不可用时退回默认模式。
        pass


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """显式事务上下文。

    写操作使用 ``BEGIN IMMEDIATE`` 立即取得写锁，保证“重叠校验 + 插入”
    等复合操作在并发请求下仍然串行、正确。
    """
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def bump_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS rev FROM meta WHERE key='dataset_revision'"
    ).fetchone()
    rev = int(row["rev"]) + 1
    conn.execute(
        "UPDATE meta SET value=? WHERE key='dataset_revision'", (str(rev),)
    )
    return rev


def get_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT CAST(value AS INTEGER) AS rev FROM meta WHERE key='dataset_revision'"
    ).fetchone()
    return int(row["rev"]) if row else 0
