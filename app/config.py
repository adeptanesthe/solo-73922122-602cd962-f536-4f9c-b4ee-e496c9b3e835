"""运行期配置。

演练库路径可通过环境变量 DRILL_DB 覆盖，便于测试与 Docker 挂载卷分离。
"""
from __future__ import annotations

import os

DB_PATH = os.environ.get("DRILL_DB", "/data/drill.db")
