"""pytest 共享夹具。

在导入 app 之前把 DB_PATH 指向临时文件，并打开演示接口，
保证测试互不污染、且不依赖工作目录下的 data/。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TMP_DIR = tempfile.mkdtemp(prefix="gsb-accounting-test-")
os.environ["DB_PATH"] = str(Path(_TMP_DIR) / "test_accounting.db")
os.environ["ENABLE_DEMO_ENDPOINTS"] = "1"
# 测试中回溯窗口保持默认 400 天；PARK-03 场景依赖它扫描完仍只有 3 个基准日。

from app.db import connect, init_db  # noqa: E402


@pytest.fixture()
def conn():
    connection = connect(os.environ["DB_PATH"])
    init_db(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture()
def client(conn):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
