"""并发自测：真实 uvicorn 子进程 + 多线程 HTTP。

验证：
1. 同一芯段上互不相交的切样登记并发时全部成功（写事务串行化）；
2. 同一刻度区间并发登记只有一笔成功，其余 409（无重复已取）；
3. 校深批次生效与切样登记、定位查询并发时：登记不丢、校深可生效，
   且每次查询内部三类区间严格分区、同一芯段的孔深换算只用一个起点
   （同一时刻快照）。
"""

from __future__ import annotations

import concurrent.futures
import threading

import httpx

API = "/api/v1"
BASE_PORT = 8765


def _client(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, timeout=30.0)


def _post_segment(base: str, segment_no: str, box_no: str, length: int, start: int):
    r = _client(base).post(f"{API}/segments", json={
        "hole_code": "ZK-01", "box_no": box_no, "segment_no": segment_no,
        "length_mm": length, "depth_start_mm": start})
    assert r.status_code == 201, r.text


def test_concurrent_disjoint_samples_all_commit(live_base):
    seg = "SEG-CONC-DISJOINT"
    _post_segment(live_base, seg, "BX-CONC-1", 2000, 50000)

    def register(i: int):
        with _client(live_base) as c:
            r = c.post(f"{API}/samples", json={
                "segment_no": seg,
                "scale_start_mm": i * 100,
                "scale_end_mm": (i + 1) * 100,
                "sample_code": f"SMP-CONC-D-{i:02d}",
            })
            return i, r.status_code, r.json() if r.status_code != 201 else r.json()["id"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(register, range(20)))

    assert all(code == 201 for _, code, _ in results), results
    with _client(live_base) as c:
        rows = c.get(f"{API}/samples", params={"segment_no": seg}).json()
    assert len(rows) == 20
    assert sum(s["scale_length_mm"] for s in rows) == 2000


def test_concurrent_identical_interval_only_one_wins(live_base):
    seg = "SEG-CONC-SAME"
    _post_segment(live_base, seg, "BX-CONC-2", 500, 60000)

    barrier = threading.Barrier(12)

    def register(_i: int):
        barrier.wait()
        with _client(live_base) as c:
            r = c.post(f"{API}/samples", json={
                "segment_no": seg, "scale_start_mm": 0, "scale_end_mm": 50,
                "sample_code": f"SMP-CONC-S-{_i:02d}"})
            return r.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(register, range(12)))

    assert sorted(codes) == [201] + [409] * 11, codes
    with _client(live_base) as c:
        rows = c.get(f"{API}/samples", params={"segment_no": seg}).json()
    assert len(rows) == 1
    assert (rows[0]["scale_start_mm"], rows[0]["scale_end_mm"]) == (0, 50)


def test_correction_registration_and_queries_concurrent(live_base):
    seg = "SEG-CONC-MIX"
    _post_segment(live_base, seg, "BX-CONC-3", 1000, 70000)

    errors: list[Exception] = []
    query_snapshots: list[dict] = []
    snap_lock = threading.Lock()
    stop = threading.Event()

    def register_slices(i: int):
        try:
            with _client(live_base) as c:
                r = c.post(f"{API}/samples", json={
                    "segment_no": seg,
                    "scale_start_mm": i * 100,
                    "scale_end_mm": (i + 1) * 100,
                    "sample_code": f"SMP-CONC-M-{i:02d}",
                })
                if r.status_code != 201:
                    errors.append(AssertionError(f"slice {i} -> {r.status_code} {r.text}"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def apply_correction():
        try:
            with _client(live_base) as c:
                r = c.post(f"{API}/holes/ZK-01/depth-corrections", json={
                    "corrections": [{"segment_no": seg, "depth_start_mm": 70100}],
                    "reason": "并发校深自测", "operator": "concurrency-test"})
                if r.status_code != 201:
                    errors.append(AssertionError(f"correction -> {r.status_code} {r.text}"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def query_loop():
        try:
            with _client(live_base) as c:
                while not stop.is_set():
                    r = c.get(f"{API}/holes/ZK-01/location",
                              params={"start_mm": 70000, "end_mm": 72000})
                    if r.status_code != 200:
                        errors.append(AssertionError(f"query -> {r.status_code} {r.text}"))
                        continue
                    data = r.json()
                    with snap_lock:
                        query_snapshots.append(data)
                    # 同一时刻快照不变量：三类长度分区完整
                    s = data["summary"]
                    if not s["partition_complete"]:
                        errors.append(AssertionError("partition_complete False"))
                    if s["missing_length_mm"] + s["taken_length_mm"] + \
                            s["available_length_mm"] != 2000:
                        errors.append(AssertionError("partition length mismatch"))
                    # 同一芯段在本次响应中必须共用同一个孔深起点换算
                    origins = {
                        t["depth_start_mm"] - t["scale_start_mm"]
                        for t in data["taken"] + data["available"]
                        if t["segment_no"] == seg
                    }
                    if len(origins) > 1:
                        errors.append(AssertionError(
                            f"mixed depth origins in one snapshot: {origins}"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        sample_futures = [pool.submit(register_slices, i) for i in range(10)]
        corr_future = pool.submit(apply_correction)
        query_futures = [pool.submit(query_loop) for _ in range(4)]
        for f in sample_futures:
            f.result(timeout=60)
        corr_future.result(timeout=60)
        stop.set()
        for f in query_futures:
            f.result(timeout=60)

    assert not errors, errors[:3]
    assert len(query_snapshots) >= 10  # 查询线程确实执行了多轮

    # 最终状态：校深生效到 70100，10 个切片全部登记（整段已取）
    with _client(live_base) as c:
        seg_row = next(s for s in c.get(f"{API}/segments",
                                        params={"hole_code": "ZK-01"}).json()
                       if s["segment_no"] == seg)
        assert seg_row["depth_start_mm"] == 70100
        rows = c.get(f"{API}/samples", params={"segment_no": seg}).json()
        assert len(rows) == 10
        loc = c.get(f"{API}/holes/ZK-01/location",
                    params={"start_mm": 70000, "end_mm": 72000}).json()
    assert loc["summary"]["partition_complete"] is True
    assert loc["summary"]["taken_length_mm"] == 1000
    assert loc["summary"]["available_length_mm"] == 0
    # 校深后整段已取区间映射到 [70100, 71100)
    seg_taken = [t for t in loc["taken"] if t["segment_no"] == seg]
    assert sum(t["length_mm"] for t in seg_taken) == 1000
    assert min(t["depth_start_mm"] for t in seg_taken) == 70100
    assert max(t["depth_end_mm"] for t in seg_taken) == 71100


def test_two_concurrent_valid_corrections_both_serialize(live_base):
    seg = "SEG-CONC-CORR"
    _post_segment(live_base, seg, "BX-CONC-4", 500, 80000)

    def apply(target: int):
        with _client(live_base) as c:
            r = c.post(f"{API}/holes/ZK-01/depth-corrections", json={
                "corrections": [{"segment_no": seg, "depth_start_mm": target}],
                "operator": "concurrency-corr"})
            return r.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(apply, [80200, 80400]))
    assert all(code == 201 for code in codes), codes

    with _client(live_base) as c:
        seg_row = next(s for s in c.get(f"{API}/segments",
                                        params={"hole_code": "ZK-01"}).json()
                       if s["segment_no"] == seg)
        history = c.get(f"{API}/holes/ZK-01/depth-corrections").json()
    assert seg_row["depth_start_mm"] in (80200, 80400)
    # 两条批次都落了审计记录（它们分别针对同一批的绝对起点，各自合法）
    assert sum(1 for h in history
               if any(i["segment_no"] == seg for i in h["items"])) >= 2
