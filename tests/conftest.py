"""pytest 公共夹具。

- ``client``：每个用例一个临时 SQLite 库 + FastAPI TestClient（覆盖启动建表与演示种子）。
- ``live_base``：会话级真实 uvicorn 子进程，用于多线程并发登记/校深测试。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test-core.db"
    monkeypatch.setenv("CORE_DB_PATH", str(db_path))

    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def live_base(tmp_path_factory):
    db_dir = tmp_path_factory.mktemp("live-core")
    db_path = db_dir / "live-core.db"
    server_log = open(db_dir / "uvicorn.log", "w", encoding="utf-8")

    env = os.environ.copy()
    env["CORE_DB_PATH"] = str(db_path)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8765",
            "--log-level",
            "info",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=server_log,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base_url = "http://127.0.0.1:8765"

    def _tail_log() -> str:
        try:
            server_log.flush()
            return (db_dir / "uvicorn.log").read_text(encoding="utf-8")[-4000:]
        except Exception:
            return "<无法读取服务器日志>"

    try:
        deadline = time.time() + 40
        last_error: Exception | None = None
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn 子进程提前退出：\n{_tail_log()}")
            try:
                resp = httpx.get(base_url + "/health", timeout=2.0)
                if resp.status_code == 200 and resp.json()["status"] == "ok":
                    break
            except Exception as exc:  # 服务尚未就绪
                last_error = exc
                time.sleep(0.25)
        else:
            raise RuntimeError(
                f"等待 uvicorn 健康检查超时：{last_error}\n{_tail_log()}"
            )
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        server_log.close()
