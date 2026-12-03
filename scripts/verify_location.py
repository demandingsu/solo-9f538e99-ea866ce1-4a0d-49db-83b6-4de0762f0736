#!/usr/bin/env python3
"""对运行中的服务做一次定位结果不变量核对（仅用标准库）。

用法：
    python3 scripts/verify_location.py [BASE_URL] [HOLE] [START] [END]
默认：http://127.0.0.1:8000 ZK-01 0 1700

核对项：
1. 三类区间长度之和 == 查询长度（半开整数毫米分区）；
2. 每条已取/可取区间的孔深-刻度换算与所属芯段孔深起点一致；
3. 已取/可取区间的刻度落在芯段实长内。
任何一项不满足则以非零码退出。
"""

from __future__ import annotations

import json
import sys
import urllib.request


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    hole = sys.argv[2] if len(sys.argv) > 2 else "ZK-01"
    start = int(sys.argv[3]) if len(sys.argv) > 3 else 0
    end = int(sys.argv[4]) if len(sys.argv) > 4 else 1700

    loc = get_json(f"{base}/api/v1/holes/{hole}/location?start_mm={start}&end_mm={end}")
    segs = {s["segment_no"]: s for s in get_json(f"{base}/api/v1/segments?hole_code={hole}")}

    errors: list[str] = []
    s = loc["summary"]
    if not s["partition_complete"]:
        errors.append("partition_complete=false")
    if s["missing_length_mm"] + s["taken_length_mm"] + s["available_length_mm"] != end - start:
        errors.append("长度分区之和不等于查询长度")

    for kind in ("taken", "available"):
        for item in loc[kind]:
            seg = segs.get(item["segment_no"])
            if seg is None:
                errors.append(f"{kind} 引用未知段号 {item['segment_no']}")
                continue
            origin = seg["depth_start_mm"]
            if item["depth_start_mm"] - item["scale_start_mm"] != origin:
                errors.append(f"{kind} {item['segment_no']} 起点刻度换算不一致")
            if item["depth_end_mm"] - item["scale_end_mm"] != origin:
                errors.append(f"{kind} {item['segment_no']} 终点刻度换算不一致")
            if not (0 <= item["scale_start_mm"] < item["scale_end_mm"] <= seg["length_mm"]):
                errors.append(f"{kind} {item['segment_no']} 刻度越界")
            if item["length_mm"] != item["depth_end_mm"] - item["depth_start_mm"]:
                errors.append(f"{kind} 长度字段不一致")

    print(f"hole={hole} range=[{start},{end}) revision={loc['depth_revision']}")
    print(f"missing={s['missing_length_mm']}mm "
          f"taken={s['taken_length_mm']}mm available={s['available_length_mm']}mm "
          f"query={s['query_length_mm']}mm")
    print(f"intervals: missing={len(loc['missing'])} taken={len(loc['taken'])} "
          f"available={len(loc['available'])}")
    if errors:
        print("VERIFY FAILED:")
        for e in errors:
            print(" -", e)
        return 1
    print("VERIFY OK：分区完整，箱/段/刻度/孔深换算全部自洽")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
