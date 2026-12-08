#!/usr/bin/env python3
"""直接用 SQLite 连接载入固定示范数据（不经过 HTTP）。

用法:
    python3 scripts/seed_demo.py [db_path]
默认读取环境变量 DB_PATH 或 ./data/accounting.db。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import connect, init_db  # noqa: E402
from app.demo import load_demo  # noqa: E402


def main() -> int:
    db_path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DB_PATH", str(ROOT / "data" / "accounting.db"))
    conn = connect(db_path)
    try:
        init_db(conn)
        summary = load_demo(conn)
    finally:
        conn.close()
    print(f"演示数据已载入: {db_path}")
    print(f"  revision={summary['data_revision']}")
    print(f"  主线活动={summary['main_activity_id']}")
    print(f"  待补报小时={summary['supplement']['hour']} kwh={summary['supplement']['kwh']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
