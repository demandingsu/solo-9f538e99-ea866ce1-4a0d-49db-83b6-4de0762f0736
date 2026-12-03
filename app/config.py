"""运行配置。数据库路径每次读取环境变量，便于测试注入临时库。"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_DB_PATH = Path("data/core_lab.db")
API_PREFIX = "/api/v1"
APP_TITLE = "单孔岩芯补取定位 API"
APP_VERSION = "1.0.0"


def db_path() -> Path:
    """SQLite 数据库文件路径，可用 ``CORE_DB_PATH`` 覆盖。"""
    return Path(os.environ.get("CORE_DB_PATH", str(DEFAULT_DB_PATH)))
