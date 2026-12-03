"""SQLite 连接、建表与事务边界。

设计要点：
- 每个请求使用独立连接；读查询在单个 ``BEGIN`` 事务内读取全部孔深与取样记录，
  得到同一时刻的一致性快照。
- 所有写操作使用 ``BEGIN IMMEDIATE`` 提前取得写锁，配合 busy_timeout，
  让“先查重叠再插入”在多线程/多进程下也串行化，保证整笔退回语义。
- 启用 WAL，读不阻塞写、写不阻塞读。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import config

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS holes (
    code            TEXT PRIMARY KEY,          -- 钻孔编号，如 ZK-01
    name            TEXT NOT NULL,
    depth_revision  INTEGER NOT NULL DEFAULT 0, -- 校深批次生效版本号
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS boxes (
    box_no      TEXT PRIMARY KEY,               -- 岩芯箱号（实物箱子标识）
    note        TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS segments (
    segment_no      TEXT PRIMARY KEY,           -- 唯一段号
    hole_code       TEXT NOT NULL REFERENCES holes(code),
    box_no          TEXT NOT NULL REFERENCES boxes(box_no),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),          -- 芯段实长（整数毫米）
    depth_start_mm  INTEGER NOT NULL CHECK (depth_start_mm >= 0),    -- 孔深起点：段内刻度 0 对应的孔深
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_segments_hole_depth
    ON segments(hole_code, depth_start_mm);
CREATE INDEX IF NOT EXISTS idx_segments_box ON segments(box_no);

CREATE TABLE IF NOT EXISTS samples (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    sample_code       TEXT UNIQUE,              -- 可选样号
    segment_no        TEXT NOT NULL REFERENCES segments(segment_no),
    scale_start_mm    INTEGER NOT NULL CHECK (scale_start_mm >= 0),  -- 段内起始刻度（含）
    scale_end_mm      INTEGER NOT NULL CHECK (scale_end_mm > scale_start_mm), -- 段内结束刻度（不含）
    operator          TEXT,                      -- 切样员
    note              TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_samples_segment ON samples(segment_no);

CREATE TABLE IF NOT EXISTS depth_corrections (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    hole_code       TEXT NOT NULL REFERENCES holes(code),
    reason          TEXT,
    operator        TEXT,
    status          TEXT NOT NULL DEFAULT 'applied',
    revision_after  INTEGER,                    -- 生效后 holes.depth_revision
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS depth_correction_items (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_id         INTEGER NOT NULL
        REFERENCES depth_corrections(id) ON DELETE CASCADE,
    segment_no            TEXT NOT NULL,
    old_depth_start_mm    INTEGER NOT NULL,
    new_depth_start_mm    INTEGER NOT NULL,
    delta_mm              INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_correction_items_correction
    ON depth_correction_items(correction_id);
"""


def connect() -> sqlite3.Connection:
    """打开一个配置好的 SQLite 连接（autocommit，事务由 :func:`tx` 显式控制）。"""
    path = config.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 20000")
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 是数据库持久属性，已设置时返回 wal，无副作用。
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    """创建表结构（幂等）。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    """请求级连接上下文。

    同步 FastAPI 路由整体运行在同一个线程池工作线程中，因此在路由函数内
    打开并关闭连接可以满足 sqlite3 的线程亲和要求；不要把连接放在跨线程
    进出的 yield 依赖里。
    """
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx(conn: sqlite3.Connection, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """显式事务上下文。

    ``immediate=True`` 使用 ``BEGIN IMMEDIATE``，立即获取保留写锁，
    用于所有需要“校验 + 写入”的业务操作；异常时回滚整笔。
    """
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
