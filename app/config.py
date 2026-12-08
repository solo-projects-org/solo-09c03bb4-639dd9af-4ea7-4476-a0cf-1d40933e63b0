"""运行配置：全部可通过环境变量覆盖。"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# SQLite 数据库路径。容器内默认 /data/accounting.db（挂载卷），本地默认 ./data。
DB_PATH = os.environ.get("DB_PATH", str(PROJECT_ROOT / "data" / "accounting.db"))

# 是否开放演示数据重置接口（/api/v1/admin/load-demo）。
# 交付的 docker-compose 与本地试跑脚本会显式打开；生产部署可关闭。
ENABLE_DEMO_ENDPOINTS = os.environ.get("ENABLE_DEMO_ENDPOINTS", "0") == "1"

# 基准规则常量（来自任务口径）
BASELINE_DAYS_NEEDED = 5
RECOVERY_MAX_HOURS = 2
# 向前寻找合格基准日的最大扫描天数，避免异常数据下无限回溯。
BASELINE_LOOKBACK_DAYS = int(os.environ.get("BASELINE_LOOKBACK_DAYS", "400"))

# 响应活动/电量时间一律按 UTC 整点处理
UTC = "UTC"
