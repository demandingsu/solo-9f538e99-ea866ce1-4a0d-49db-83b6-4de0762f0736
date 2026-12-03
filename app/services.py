"""领域服务：登记校验、补取定位计算、校深批次校正。

事务与一致性约定见 :mod:`app.database`。所有“校验 + 写入”都在
``BEGIN IMMEDIATE`` 事务内完成；定位查询在单个只读事务内读取
孔深起点与取样记录后一次性计算。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from . import intervals as iv
from .database import tx
from .errors import ApiError
from .schemas import CorrectionCreate, SampleBatchCreate, SampleRegister, SegmentCreate


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- 基础查询

def get_hole_or_404(conn: sqlite3.Connection, hole_code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM holes WHERE code = ?", (hole_code,)).fetchone()
    if row is None:
        raise ApiError(404, "HOLE_NOT_FOUND", f"钻孔 {hole_code} 不存在",
                       {"hole_code": hole_code})
    return row


def list_holes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT h.code, h.name, h.depth_revision, h.created_at,
               (SELECT COUNT(*) FROM segments s WHERE s.hole_code = h.code) AS segment_count,
               (SELECT COUNT(*) FROM samples sm
                  JOIN segments sg ON sg.segment_no = sm.segment_no
                 WHERE sg.hole_code = h.code) AS sample_count
          FROM holes h
         ORDER BY h.created_at, h.code
        """
    ).fetchall()
    return [dict(r) for r in rows]


def create_hole(conn: sqlite3.Connection, code: str, name: str) -> dict[str, Any]:
    with tx(conn, immediate=True):
        try:
            conn.execute("INSERT INTO holes(code, name) VALUES (?, ?)", (code, name))
        except sqlite3.IntegrityError:
            raise ApiError(409, "HOLE_EXISTS", f"钻孔 {code} 已存在",
                           {"hole_code": code})
        row = conn.execute("SELECT * FROM holes WHERE code = ?", (code,)).fetchone()
        return dict(row)


def list_boxes(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT b.box_no, b.note, b.created_at,
               COUNT(s.segment_no) AS segment_count,
               COALESCE(SUM(s.length_mm), 0) AS total_length_mm
          FROM boxes b
          LEFT JOIN segments s ON s.box_no = b.box_no
         GROUP BY b.box_no
         ORDER BY b.box_no
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_segments(conn: sqlite3.Connection,
                  hole_code: str | None = None,
                  box_no: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM segments WHERE 1 = 1"
    params: list[Any] = []
    if hole_code:
        sql += " AND hole_code = ?"
        params.append(hole_code)
    if box_no:
        sql += " AND box_no = ?"
        params.append(box_no)
    sql += " ORDER BY hole_code, depth_start_mm, segment_no"
    out: list[dict[str, Any]] = []
    for r in conn.execute(sql, params).fetchall():
        d = dict(r)
        d["depth_end_mm"] = d["depth_start_mm"] + d["length_mm"]
        out.append(d)
    return out


def get_segment_detail(conn: sqlite3.Connection, segment_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM segments WHERE segment_no = ?",
                       (segment_no,)).fetchone()
    if row is None:
        raise ApiError(404, "SEGMENT_NOT_FOUND", f"段号 {segment_no} 不存在",
                       {"segment_no": segment_no})
    seg = dict(row)
    seg["depth_end_mm"] = seg["depth_start_mm"] + seg["length_mm"]
    samples = conn.execute(
        "SELECT * FROM samples WHERE segment_no = ? ORDER BY scale_start_mm, id",
        (segment_no,),
    ).fetchall()
    seg["samples"] = [sample_to_dict(dict(s), seg) for s in samples]
    return seg


def list_samples(conn: sqlite3.Connection,
                 segment_no: str | None = None,
                 hole_code: str | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT sm.*, sg.box_no AS box_no, sg.hole_code AS hole_code,
               sg.length_mm AS segment_length_mm, sg.depth_start_mm AS segment_depth_start
          FROM samples sm
          JOIN segments sg ON sg.segment_no = sm.segment_no
         WHERE 1 = 1
    """
    params: list[Any] = []
    if segment_no:
        sql += " AND sm.segment_no = ?"
        params.append(segment_no)
    if hole_code:
        sql += " AND sg.hole_code = ?"
        params.append(hole_code)
    sql += " ORDER BY sg.hole_code, sg.depth_start_mm, sm.scale_start_mm, sm.id"
    out = []
    for r in conn.execute(sql, params).fetchall():
        d = dict(r)
        seg_view = {
            "box_no": d["box_no"],
            "hole_code": d["hole_code"],
            "length_mm": d["segment_length_mm"],
            "depth_start_mm": d["segment_depth_start"],
        }
        out.append(sample_to_dict(d, seg_view))
    return out


def sample_to_dict(sample: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any]:
    """把段内刻度换算为当前孔深区间（校深后自动随芯段平移）。"""
    d0 = int(seg["depth_start_mm"])
    s0 = int(sample["scale_start_mm"])
    s1 = int(sample["scale_end_mm"])
    return {
        "id": sample["id"],
        "sample_code": sample.get("sample_code"),
        "segment_no": sample["segment_no"],
        "box_no": seg.get("box_no"),
        "hole_code": seg.get("hole_code"),
        "scale_start_mm": s0,
        "scale_end_mm": s1,
        "scale_length_mm": s1 - s0,
        "segment_length_mm": seg.get("length_mm"),
        "depth_start_mm": d0 + s0,
        "depth_end_mm": d0 + s1,
        "operator": sample.get("operator"),
        "note": sample.get("note"),
        "created_at": sample.get("created_at"),
    }


# ---------------------------------------------------------------- 芯段登记

def _segment_ref(row: sqlite3.Row | dict[str, Any], interval: iv.Interval) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        no = row["segment_no"]
        box = row["box_no"]
    else:
        no = row["segment_no"]
        box = row["box_no"]
    return {
        "segment_no": no,
        "box_no": box,
        "depth_start_mm": interval[0],
        "depth_end_mm": interval[1],
        "length_mm": interval[1] - interval[0],
    }


def register_segment(conn: sqlite3.Connection, data: SegmentCreate) -> dict[str, Any]:
    """登记一根芯段；同孔内孔深区间重叠则整笔拒绝（单条即整笔）。"""
    new_interval = (data.depth_start_mm, data.depth_start_mm + data.length_mm)
    candidate = {
        "hole_code": data.hole_code,
        "segment_no": data.segment_no,
        "box_no": data.box_no,
        **_segment_ref({"segment_no": data.segment_no, "box_no": data.box_no}, new_interval),
    }
    with tx(conn, immediate=True):
        get_hole_or_404(conn, data.hole_code)
        conn.execute("INSERT OR IGNORE INTO boxes(box_no) VALUES (?)", (data.box_no,))

        existing = conn.execute(
            "SELECT segment_no, box_no, depth_start_mm, length_mm "
            "FROM segments WHERE hole_code = ?",
            (data.hole_code,),
        ).fetchall()
        conflicts: list[dict[str, Any]] = []
        for row in existing:
            cur = (int(row["depth_start_mm"]),
                   int(row["depth_start_mm"]) + int(row["length_mm"]))
            if iv.intersects(new_interval, cur):
                conflicts.append({
                    "reason": "depth_interval_overlap",
                    "candidate": candidate,
                    "conflict_with": _segment_ref(row, cur),
                    "overlap_interval": iv.intersection(new_interval, cur),
                })
        if conflicts:
            raise ApiError(
                409, "SEGMENT_OVERLAP",
                "新芯段按孔深与已登记芯段重叠，整笔登记已退回，未写入任何数据",
                {"conflicts": conflicts},
            )
        try:
            conn.execute(
                """INSERT INTO segments
                   (segment_no, hole_code, box_no, length_mm, depth_start_mm)
                   VALUES (?, ?, ?, ?, ?)""",
                (data.segment_no, data.hole_code, data.box_no,
                 data.length_mm, data.depth_start_mm),
            )
        except sqlite3.IntegrityError:
            raise ApiError(
                409, "SEGMENT_EXISTS",
                f"唯一段号 {data.segment_no} 已登记，不能重复",
                {"segment_no": data.segment_no},
            )
        row = conn.execute("SELECT * FROM segments WHERE segment_no = ?",
                           (data.segment_no,)).fetchone()
    return get_segment_detail(conn, data.segment_no)


# ---------------------------------------------------------------- 切样登记

def _sample_ref(item: SampleRegister, scale_iv: iv.Interval) -> dict[str, Any]:
    return {
        "segment_no": item.segment_no,
        "sample_code": item.sample_code,
        "scale_start_mm": scale_iv[0],
        "scale_end_mm": scale_iv[1],
        "scale_length_mm": scale_iv[1] - scale_iv[0],
    }


def register_samples(conn: sqlite3.Connection,
                     batch: SampleBatchCreate) -> list[dict[str, Any]]:
    """原子登记一笔切样（可含多条）。

    任一条刻度区间与库内已取部分或本批其他条目相交，整批回滚，
    已成功的校验结果不产生任何写入。
    """
    items = batch.items
    segment_nos = sorted({it.segment_no for it in items})
    placeholders = ",".join("?" for _ in segment_nos)

    with tx(conn, immediate=True):
        seg_rows = conn.execute(
            f"SELECT * FROM segments WHERE segment_no IN ({placeholders})",
            segment_nos,
        ).fetchall()
        segments = {r["segment_no"]: r for r in seg_rows}
        missing = [no for no in segment_nos if no not in segments]
        if missing:
            raise ApiError(
                404, "SEGMENT_NOT_FOUND",
                "登记的段号不存在，整笔切样登记已退回",
                {"missing_segment_no": missing},
            )

        # 刻度边界校验（段内刻度从零起，终点不得超过芯段实长）
        candidates: list[tuple[int, SampleRegister, iv.Interval]] = []
        for index, item in enumerate(items):
            seg = segments[item.segment_no]
            scale_iv = (item.scale_start_mm, item.scale_end_mm)
            if item.scale_end_mm > int(seg["length_mm"]):
                raise ApiError(
                    400, "SCALE_OUT_OF_RANGE",
                    "段内刻度超出芯段实长，整笔登记已退回",
                    {"index": index, "segment_no": item.segment_no,
                     "segment_length_mm": int(seg["length_mm"]),
                     **_sample_ref(item, scale_iv)},
                )
            candidates.append((index, item, scale_iv))

        existing_samples = conn.execute(
            f"SELECT * FROM samples WHERE segment_no IN ({placeholders})",
            segment_nos,
        ).fetchall()

        conflicts: list[dict[str, Any]] = []

        # 1) 与库内已取区间冲突
        for sm in existing_samples:
            exist_iv = (int(sm["scale_start_mm"]), int(sm["scale_end_mm"]))
            for index, item, scale_iv in candidates:
                if item.segment_no != sm["segment_no"]:
                    continue
                if iv.intersects(scale_iv, exist_iv):
                    conflicts.append({
                        "reason": "overlaps_existing_taken",
                        "index": index,
                        "requested": _sample_ref(item, scale_iv),
                        "conflict_with": {
                            "sample_id": sm["id"],
                            "sample_code": sm["sample_code"],
                            "segment_no": sm["segment_no"],
                            "scale_start_mm": exist_iv[0],
                            "scale_end_mm": exist_iv[1],
                        },
                        "overlap_scale_interval": iv.intersection(scale_iv, exist_iv),
                    })

        # 2) 本批内部互相冲突（同段号）
        by_segment: dict[str, list[tuple[int, SampleRegister, iv.Interval]]] = defaultdict(list)
        for cand in candidates:
            by_segment[cand[1].segment_no].append(cand)
        for seg_no, lst in by_segment.items():
            for i in range(len(lst)):
                for j in range(i + 1, len(lst)):
                    idx_i, item_i, iv_i = lst[i]
                    idx_j, item_j, iv_j = lst[j]
                    if iv.intersects(iv_i, iv_j):
                        conflicts.append({
                            "reason": "overlaps_within_batch",
                            "index_a": idx_i,
                            "index_b": idx_j,
                            "segment_no": seg_no,
                            "interval_a": _sample_ref(item_i, iv_i),
                            "interval_b": _sample_ref(item_j, iv_j),
                            "overlap_scale_interval": iv.intersection(iv_i, iv_j),
                        })

        if conflicts:
            raise ApiError(
                409, "SAMPLE_OVERLAP",
                "切样刻度碰到已取部分（或本笔内区间重叠），整笔登记已退回",
                {"conflicts": conflicts},
            )

        created: list[dict[str, Any]] = []
        for _index, item, _scale_iv in candidates:
            try:
                cur = conn.execute(
                    """INSERT INTO samples
                       (sample_code, segment_no, scale_start_mm, scale_end_mm,
                        operator, note)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (item.sample_code, item.segment_no,
                     item.scale_start_mm, item.scale_end_mm,
                     item.operator, item.note),
                )
            except sqlite3.IntegrityError:
                raise ApiError(
                    409, "SAMPLE_CODE_EXISTS",
                    f"切样编号 {item.sample_code} 已存在，整笔登记已退回",
                    {"sample_code": item.sample_code},
                )
            row = conn.execute("SELECT * FROM samples WHERE id = ?",
                               (cur.lastrowid,)).fetchone()
            created.append(sample_to_dict(dict(row), dict(segments[item.segment_no])))
        return created


# ---------------------------------------------------------------- 补取定位

def _interval_item(a: int, b: int) -> dict[str, int]:
    return {"depth_start_mm": a, "depth_end_mm": b, "length_mm": b - a}


def _located_item(a: int, b: int, depth_start: int, seg: sqlite3.Row,
                  refs: list[sqlite3.Row] | None) -> dict[str, Any]:
    item: dict[str, Any] = {
        **_interval_item(a, b),
        "box_no": seg["box_no"],
        "segment_no": seg["segment_no"],
        "scale_start_mm": a - depth_start,
        "scale_end_mm": b - depth_start,
    }
    if refs is not None:
        item["sample_ids"] = [int(r["id"]) for r in refs]
        item["sample_codes"] = [r["sample_code"] for r in refs]
    return item


def _merge_taken_refs(
    pieces: list[tuple[iv.Interval, sqlite3.Row]],
) -> list[tuple[iv.Interval, list[sqlite3.Row]]]:
    """合并同段内相交/相邻的已取刻度区间，并保留构成记录。"""
    ordered = sorted(pieces, key=lambda x: (x[0][0], x[0][1]))
    merged: list[list[Any]] = []  # [start, end, refs]
    for (s, e), ref in ordered:
        if not merged or s > merged[-1][1]:
            merged.append([s, e, [ref]])
        else:
            if e > merged[-1][1]:
                merged[-1][1] = e
            merged[-1][2].append(ref)
    return [((s, e), refs) for s, e, refs in merged]


def compute_location(conn: sqlite3.Connection,
                     hole_code: str,
                     start_mm: int,
                     end_mm: int) -> dict[str, Any]:
    """计算一个孔深查询区间内的缺芯/已取/可取区间。

    孔深起点与取样记录在同一个只读事务、同一个连接中读取，
    保证本次结果对应同一时刻的数据状态。
    """
    if end_mm <= start_mm:
        raise ApiError(400, "INVALID_QUERY_RANGE",
                       "起止孔深必须满足 end_mm > start_mm（整数毫米）",
                       {"start_mm": start_mm, "end_mm": end_mm})

    with tx(conn):  # 只读快照事务
        hole = get_hole_or_404(conn, hole_code)
        seg_rows = conn.execute(
            "SELECT * FROM segments WHERE hole_code = ? ORDER BY depth_start_mm, segment_no",
            (hole_code,),
        ).fetchall()
        sample_rows = conn.execute(
            """
            SELECT sm.* FROM samples sm
              JOIN segments sg ON sg.segment_no = sm.segment_no
             WHERE sg.hole_code = ?
             ORDER BY sm.segment_no, sm.scale_start_mm, sm.id
            """,
            (hole_code,),
        ).fetchall()
        depth_revision = int(hole["depth_revision"])

    q: iv.Interval = (start_mm, end_mm)

    # 缺芯：查询范围减去全部芯段孔深覆盖
    segment_parts: list[iv.Interval] = []
    per_segment: list[dict[str, Any]] = []
    samples_by_segment: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for sm in sample_rows:
        samples_by_segment[sm["segment_no"]].append(sm)

    for seg in seg_rows:
        d0 = int(seg["depth_start_mm"])
        d1 = d0 + int(seg["length_mm"])
        part = iv.intersection((d0, d1), q)
        if part is not None:
            segment_parts.append(part)
        per_segment.append({"seg": seg, "d0": d0, "d1": d1, "part": part})

    missing = [_interval_item(a, b) for a, b in iv.subtract(q, segment_parts)]

    taken: list[dict[str, Any]] = []
    available: list[dict[str, Any]] = []

    for entry in per_segment:
        seg = entry["seg"]
        d0 = entry["d0"]
        part: iv.Interval | None = entry["part"]
        if part is None:
            continue

        taken_pieces: list[tuple[iv.Interval, sqlite3.Row]] = []
        for sm in samples_by_segment.get(seg["segment_no"], []):
            depth_iv = (d0 + int(sm["scale_start_mm"]),
                        d0 + int(sm["scale_end_mm"]))
            clipped = iv.intersection(depth_iv, part)
            if clipped is not None:
                taken_pieces.append((clipped, sm))

        for merged_iv, refs in _merge_taken_refs(taken_pieces):
            taken.append(_located_item(merged_iv[0], merged_iv[1], d0, seg, refs))

        taken_intervals = [p[0] for p in taken_pieces]
        for a, b in iv.subtract(part, taken_intervals):
            available.append(_located_item(a, b, d0, seg, None))

    taken.sort(key=lambda x: (x["depth_start_mm"], x["depth_end_mm"]))
    available.sort(key=lambda x: (x["depth_start_mm"], x["depth_end_mm"]))
    missing.sort(key=lambda x: (x["depth_start_mm"], x["depth_end_mm"]))

    missing_len = sum(x["length_mm"] for x in missing)
    taken_len = sum(x["length_mm"] for x in taken)
    available_len = sum(x["length_mm"] for x in available)
    query_len = end_mm - start_mm

    return {
        "hole_code": hole_code,
        "query_start_mm": start_mm,
        "query_end_mm": end_mm,
        "generated_at": _now(),
        "depth_revision": depth_revision,
        "missing": missing,
        "taken": taken,
        "available": available,
        "summary": {
            "query_length_mm": query_len,
            "missing_length_mm": missing_len,
            "taken_length_mm": taken_len,
            "available_length_mm": available_len,
            "segment_count": len(seg_rows),
            "sample_count_in_hole": len(sample_rows),
            "partition_complete": missing_len + taken_len + available_len == query_len,
        },
    }


# ---------------------------------------------------------------- 校深批次

def build_correction_plan(
    corrections: list[Any],
    segments: dict[str, sqlite3.Row],
) -> dict[str, Any]:
    """纯计算：在当前芯段状态上套用本批新起点，检查全孔重叠。"""
    seen: set[str] = set()
    changes: list[dict[str, Any]] = []
    new_starts: dict[str, int] = {}

    for item in corrections:
        no = item.segment_no
        if no in seen:
            raise ApiError(400, "DUPLICATE_CORRECTION_ITEM",
                           f"校深批次中段号 {no} 出现多次",
                           {"segment_no": no})
        seen.add(no)
        seg = segments.get(no)
        if seg is None:
            raise ApiError(404, "SEGMENT_NOT_FOUND",
                           f"校深批次包含不存在的段号 {no}",
                           {"segment_no": no})
        old_start = int(seg["depth_start_mm"])
        new_start = int(item.depth_start_mm)
        new_starts[no] = new_start
        changes.append({
            "segment_no": no,
            "box_no": seg["box_no"],
            "old_depth_start_mm": old_start,
            "new_depth_start_mm": new_start,
            "delta_mm": new_start - old_start,
            "old_depth_end_mm": old_start + int(seg["length_mm"]),
            "new_depth_end_mm": new_start + int(seg["length_mm"]),
        })

    candidates: list[tuple[int, int, sqlite3.Row]] = []
    resulting: list[dict[str, Any]] = []
    for no, seg in segments.items():
        start = new_starts.get(no, int(seg["depth_start_mm"]))
        end = start + int(seg["length_mm"])
        candidates.append((start, end, seg))
        resulting.append({
            "segment_no": no,
            "box_no": seg["box_no"],
            "depth_start_mm": start,
            "depth_end_mm": end,
            "length_mm": int(seg["length_mm"]),
            "changed": no in new_starts,
        })
    candidates.sort(key=lambda x: (x[0], x[1]))
    resulting.sort(key=lambda x: (x["depth_start_mm"], x["depth_end_mm"]))

    conflicts: list[dict[str, Any]] = []
    for i in range(len(candidates)):
        s_i, e_i, seg_i = candidates[i]
        for j in range(i + 1, len(candidates)):
            s_j, e_j, seg_j = candidates[j]
            if s_j >= e_i:
                break  # 后续起点更靠后，不可能再与 i 重叠
            if s_i < e_j and s_j < e_i:
                conflicts.append({
                    "reason": "depth_interval_overlap_after_correction",
                    "segment_a": _segment_ref(seg_i, (s_i, e_i)),
                    "segment_b": _segment_ref(seg_j, (s_j, e_j)),
                    "overlap_interval": iv.intersection((s_i, e_i), (s_j, e_j)),
                })

    return {
        "valid": not conflicts,
        "changes": changes,
        "conflicts": conflicts,
        "resulting_segments": resulting,
    }


def preview_correction(conn: sqlite3.Connection,
                        hole_code: str,
                        body: CorrectionCreate) -> dict[str, Any]:
    """核对（不落库）：返回批次套用后的变化与重叠冲突。"""
    with tx(conn):
        get_hole_or_404(conn, hole_code)
        seg_rows = conn.execute(
            "SELECT * FROM segments WHERE hole_code = ?", (hole_code,)
        ).fetchall()
        segments = {r["segment_no"]: r for r in seg_rows}
        plan = build_correction_plan(body.corrections, segments)
    plan["hole_code"] = hole_code
    return plan


def apply_correction(conn: sqlite3.Connection,
                     hole_code: str,
                     body: CorrectionCreate) -> dict[str, Any]:
    """生效校深批次：单事务内重新校验并整批更新；重叠则整批回滚。"""
    with tx(conn, immediate=True):
        get_hole_or_404(conn, hole_code)
        seg_rows = conn.execute(
            "SELECT * FROM segments WHERE hole_code = ?", (hole_code,)
        ).fetchall()
        segments = {r["segment_no"]: r for r in seg_rows}
        # 以当前最新状态重新计算，堵住预览与生效之间的并发窗口
        plan = build_correction_plan(body.corrections, segments)
        if not plan["valid"]:
            raise ApiError(
                409, "CORRECTION_OVERLAP",
                "校深批次会导致芯段孔深重叠，整批退回，所有孔深起点保持不变",
                {"conflicts": plan["conflicts"], "changes": plan["changes"]},
            )

        cur = conn.execute(
            "INSERT INTO depth_corrections (hole_code, reason, operator, status) "
            "VALUES (?, ?, ?, 'applied')",
            (hole_code, body.reason, body.operator),
        )
        correction_id = int(cur.lastrowid)
        for ch in plan["changes"]:
            conn.execute(
                """INSERT INTO depth_correction_items
                   (correction_id, segment_no, old_depth_start_mm,
                    new_depth_start_mm, delta_mm)
                   VALUES (?, ?, ?, ?, ?)""",
                (correction_id, ch["segment_no"], ch["old_depth_start_mm"],
                 ch["new_depth_start_mm"], ch["delta_mm"]),
            )
            conn.execute(
                "UPDATE segments SET depth_start_mm = ? WHERE segment_no = ?",
                (ch["new_depth_start_mm"], ch["segment_no"]),
            )
        conn.execute(
            "UPDATE holes SET depth_revision = depth_revision + 1 WHERE code = ?",
            (hole_code,),
        )
        revision = int(conn.execute(
            "SELECT depth_revision FROM holes WHERE code = ?", (hole_code,)
        ).fetchone()["depth_revision"])
        conn.execute(
            "UPDATE depth_corrections SET revision_after = ? WHERE id = ?",
            (revision, correction_id),
        )
    return get_correction(conn, correction_id)


def _correction_to_dict(row: sqlite3.Row,
                       items: list[sqlite3.Row]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "hole_code": row["hole_code"],
        "reason": row["reason"],
        "operator": row["operator"],
        "status": row["status"],
        "revision_after": row["revision_after"],
        "created_at": row["created_at"],
        "items": [dict(i) for i in items],
    }


def list_corrections(conn: sqlite3.Connection, hole_code: str) -> list[dict[str, Any]]:
    get_hole_or_404(conn, hole_code)
    rows = conn.execute(
        "SELECT * FROM depth_corrections WHERE hole_code = ? ORDER BY id DESC",
        (hole_code,),
    ).fetchall()
    result = []
    for row in rows:
        items = conn.execute(
            "SELECT * FROM depth_correction_items WHERE correction_id = ? "
            "ORDER BY id",
            (row["id"],),
        ).fetchall()
        result.append(_correction_to_dict(row, items))
    return result


def get_correction(conn: sqlite3.Connection, correction_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM depth_corrections WHERE id = ?", (correction_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "CORRECTION_NOT_FOUND",
                       f"校深批次 {correction_id} 不存在",
                       {"correction_id": correction_id})
    items = conn.execute(
        "SELECT * FROM depth_correction_items WHERE correction_id = ? ORDER BY id",
        (correction_id,),
    ).fetchall()
    return _correction_to_dict(row, items)
