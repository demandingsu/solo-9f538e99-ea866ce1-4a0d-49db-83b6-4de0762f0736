"""首次启动时写入的演示数据（幂等）。

钻孔 ZK-01，查询 [0, 1700) mm 时天然覆盖：
- 缺芯：[600,750) 与 [1250,1300)；
- 已取：三段种子切样（含段内刻度与箱号/段号）；
- 可取：各芯段扣除已取后的剩余刻度区间。

校深演示：SEG-ZK01-02 起点 750 -> 760（+10）合法；
改成 1200 则与 SEG-ZK01-03 [1300,1700) 重叠，用于演示整批退回。
"""

from __future__ import annotations

from .database import connect, tx

DEMO_HOLE_CODE = "ZK-01"
DEMO_HOLE_NAME = "ZK-01 单孔补取演示孔（整数毫米 / 半开区间）"

# (segment_no, box_no, length_mm, depth_start_mm)
DEMO_SEGMENTS: list[tuple[str, str, int, int]] = [
    ("SEG-ZK01-01", "BX-01", 600, 0),
    ("SEG-ZK01-02", "BX-02", 500, 750),
    ("SEG-ZK01-03", "BX-03", 400, 1300),
]

# (sample_code, segment_no, scale_start, scale_end, operator, note)
DEMO_SAMPLES: list[tuple[str, str, int, int, str, str]] = [
    ("SMP-ZK01-001", "SEG-ZK01-01", 100, 200, "王切样", "首轮化验取样"),
    ("SMP-ZK01-002", "SEG-ZK01-01", 400, 450, "王切样", "首轮化验取样"),
    ("SMP-ZK01-003", "SEG-ZK01-02", 50, 150, "李切样", "岩性鉴定样"),
]

DEMO_BOX_NOTES = {
    "BX-01": "1 号岩芯箱：SEG-ZK01-01（刻度 0-600）",
    "BX-02": "2 号岩芯箱：SEG-ZK01-02（刻度 0-500）",
    "BX-03": "3 号岩芯箱：SEG-ZK01-03（刻度 0-400）",
}


def seed_demo() -> bool:
    """写入演示数据。已存在 ZK-01 时跳过，返回是否本次写入。"""
    conn = connect()
    try:
        with tx(conn, immediate=True):
            if conn.execute(
                "SELECT 1 FROM holes WHERE code = ?", (DEMO_HOLE_CODE,)
            ).fetchone() is not None:
                return False

            conn.execute(
                "INSERT INTO holes(code, name) VALUES (?, ?)",
                (DEMO_HOLE_CODE, DEMO_HOLE_NAME),
            )
            for box_no, note in DEMO_BOX_NOTES.items():
                conn.execute(
                    "INSERT INTO boxes(box_no, note) VALUES (?, ?)",
                    (box_no, note),
                )
            for segment_no, box_no, length, start in DEMO_SEGMENTS:
                conn.execute(
                    """INSERT INTO segments
                       (segment_no, hole_code, box_no, length_mm, depth_start_mm)
                       VALUES (?, ?, ?, ?, ?)""",
                    (segment_no, DEMO_HOLE_CODE, box_no, length, start),
                )
            for code, segment_no, s0, s1, operator, note in DEMO_SAMPLES:
                conn.execute(
                    """INSERT INTO samples
                       (sample_code, segment_no, scale_start_mm, scale_end_mm,
                        operator, note)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (code, segment_no, s0, s1, operator, note),
                )
        return True
    finally:
        conn.close()
