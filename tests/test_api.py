"""补取定位主流程的功能与边界自测。

运行：
    PYTHONPATH=/tmp/pydeps:/workspace python3 -m pytest tests/test_api.py -q
（标准环境中 pip install -r requirements-dev.txt 后直接 pytest -q）
"""

from __future__ import annotations

import pytest


API = "/api/v1"
HOLE = "ZK-01"


# ---------------------------------------------------------------- 基础

def test_health_root_and_docs(client):
    r = client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    assert client.get("/").status_code == 200
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower() or "fastapi" in docs.text.lower()
    schema = client.get("/openapi.json").json()
    assert "/api/v1/holes/{hole_code}/location" in schema["paths"]


def test_seed_holes_and_boxes(client):
    holes = client.get(f"{API}/holes").json()
    assert any(h["code"] == HOLE for h in holes)
    zk = next(h for h in holes if h["code"] == HOLE)
    assert zk["segment_count"] == 3
    assert zk["sample_count"] == 3

    boxes = {b["box_no"]: b for b in client.get(f"{API}/boxes").json()}
    assert set(boxes) == {"BX-01", "BX-02", "BX-03"}
    assert boxes["BX-02"]["segment_count"] == 1
    segs = client.get(f"{API}/boxes/BX-02/segments").json()
    assert segs[0]["segment_no"] == "SEG-ZK01-02"
    assert segs[0]["depth_start_mm"] == 750


# ---------------------------------------------------------------- 定位计算

def test_location_seed_partition_and_known_intervals(client):
    r = client.get(f"{API}/holes/{HOLE}/location",
                   params={"start_mm": 0, "end_mm": 1700})
    assert r.status_code == 200, r.text
    data = r.json()

    # 三类区间长度严格覆盖查询范围（整数毫米半开）
    s = data["summary"]
    assert s["partition_complete"] is True
    assert s["query_length_mm"] == 1700
    assert s["missing_length_mm"] == 200
    assert s["taken_length_mm"] == 250
    assert s["available_length_mm"] == 1250
    assert s["missing_length_mm"] + s["taken_length_mm"] + s["available_length_mm"] == 1700
    assert data["depth_revision"] == 0

    missing = {(m["depth_start_mm"], m["depth_end_mm"]) for m in data["missing"]}
    assert missing == {(600, 750), (1250, 1300)}

    taken = {(t["segment_no"], t["depth_start_mm"], t["depth_end_mm"],
              t["scale_start_mm"], t["scale_end_mm"], t["box_no"]): t
             for t in data["taken"]}
    assert ("SEG-ZK01-01", 100, 200, 100, 200, "BX-01") in taken
    assert ("SEG-ZK01-01", 400, 450, 400, 450, "BX-01") in taken
    assert ("SEG-ZK01-02", 800, 900, 50, 150, "BX-02") in taken
    # 已取项带得回记录 id / 样号
    t1 = taken[("SEG-ZK01-01", 100, 200, 100, 200, "BX-01")]
    assert t1["sample_codes"] == ["SMP-ZK01-001"]
    assert len(t1["sample_ids"]) == 1

    avail = [(a["segment_no"], a["scale_start_mm"], a["scale_end_mm"])
             for a in data["available"]]
    # 每段扣除已取后的刻度区间
    assert ("SEG-ZK01-01", 0, 100) in avail
    assert ("SEG-ZK01-01", 200, 400) in avail
    assert ("SEG-ZK01-01", 450, 600) in avail
    assert ("SEG-ZK01-02", 0, 50) in avail
    assert ("SEG-ZK01-02", 150, 500) in avail
    assert ("SEG-ZK01-03", 0, 400) in avail

    # 所有带标签区间的刻度换算自洽：孔深起点 - 刻度起点 == 芯段起点
    seg_starts = {s["segment_no"]: s["depth_start_mm"]
                  for s in client.get(f"{API}/segments", params={"hole_code": HOLE}).json()}
    for item in data["taken"] + data["available"]:
        assert item["depth_start_mm"] - item["scale_start_mm"] == seg_starts[item["segment_no"]]
        assert item["depth_end_mm"] - item["scale_end_mm"] == seg_starts[item["segment_no"]]
        assert item["length_mm"] == item["scale_end_mm"] - item["scale_start_mm"]


def test_location_query_clipping_and_partition(client):
    r = client.get(f"{API}/holes/{HOLE}/location",
                   params={"start_mm": 50, "end_mm": 700})
    data = r.json()
    assert data["summary"]["partition_complete"] is True
    assert data["summary"]["query_length_mm"] == 650
    # 缺芯只保留 [600,700)（原缺口 [600,750) 被查询右端裁掉）
    assert [(m["depth_start_mm"], m["depth_end_mm"]) for m in data["missing"]] == [(600, 700)]
    # 已取的 SMP-001 [100,200)、SMP-002 [400,450) 完整落在窗内
    taken_ranges = {(t["depth_start_mm"], t["depth_end_mm"]) for t in data["taken"]}
    assert (100, 200) in taken_ranges and (400, 450) in taken_ranges
    assert all(t["depth_start_mm"] >= 50 and t["depth_end_mm"] <= 700
               for t in data["taken"] + data["available"])


def test_location_gap_only(client):
    r = client.get(f"{API}/holes/{HOLE}/location",
                   params={"start_mm": 600, "end_mm": 750})
    data = r.json()
    assert data["missing"] == [{"depth_start_mm": 600, "depth_end_mm": 750, "length_mm": 150}]
    assert data["taken"] == [] and data["available"] == []
    assert data["summary"]["partition_complete"] is True


def test_location_unknown_hole_404(client):
    r = client.get(f"{API}/holes/NOPE/location", params={"start_mm": 0, "end_mm": 10})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "HOLE_NOT_FOUND"


def test_location_bad_range_400(client):
    r = client.get(f"{API}/holes/{HOLE}/location",
                   params={"start_mm": 100, "end_mm": 100})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "INVALID_QUERY_RANGE"


# ---------------------------------------------------------------- 切样登记

def test_register_sample_from_available_then_appears_taken(client):
    payload = {
        "segment_no": "SEG-ZK01-03",
        "scale_start_mm": 100,
        "scale_end_mm": 200,
        "sample_code": "SMP-TEST-01",
        "operator": "测试切样员",
    }
    r = client.post(f"{API}/samples", json=payload)
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["depth_start_mm"] == 1400  # 1300 + 100
    assert created["depth_end_mm"] == 1500
    assert created["box_no"] == "BX-03"

    data = client.get(f"{API}/holes/{HOLE}/location",
                      params={"start_mm": 1300, "end_mm": 1700}).json()
    taken = {(t["segment_no"], t["scale_start_mm"], t["scale_end_mm"]): t
             for t in data["taken"]}
    assert ("SEG-ZK01-03", 100, 200) in taken
    assert taken[("SEG-ZK01-03", 100, 200)]["sample_codes"] == ["SMP-TEST-01"]
    # 对应可取区间被切走
    avail_scales = [(a["scale_start_mm"], a["scale_end_mm"])
                    for a in data["available"] if a["segment_no"] == "SEG-ZK01-03"]
    assert (100, 200) not in avail_scales
    assert (0, 100) in avail_scales and (200, 400) in avail_scales


def test_overlapping_sample_rejected_and_nothing_written(client):
    # 先登记 [100,200)
    r1 = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 100, "scale_end_mm": 200})
    assert r1.status_code == 201, r1.text

    # 相交 [150,250) -> 409 整笔退回
    r2 = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 150, "scale_end_mm": 250})
    assert r2.status_code == 409
    body = r2.json()["error"]
    assert body["code"] == "SAMPLE_OVERLAP"
    assert body["details"]["conflicts"][0]["reason"] == "overlaps_existing_taken"

    # 相邻 [200,250) 不含交集，应允许（含首不含尾）
    r3 = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 200, "scale_end_mm": 250})
    assert r3.status_code == 201, r3.text

    samples = client.get(f"{API}/samples",
                         params={"segment_no": "SEG-ZK01-03"}).json()
    assert [(s["scale_start_mm"], s["scale_end_mm"]) for s in samples] == \
        [(100, 200), (200, 250)]


def test_sample_scale_out_of_range_and_bad_payload(client):
    r = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 300, "scale_end_mm": 401})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "SCALE_OUT_OF_RANGE"

    r = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 200, "scale_end_mm": 200})
    assert r.status_code == 422  # 模型校验：end > start

    r = client.post(f"{API}/samples", json={
        "segment_no": "NO-SUCH-SEG", "scale_start_mm": 0, "scale_end_mm": 10})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "SEGMENT_NOT_FOUND"


def test_batch_atomic_rollback(client):
    before = client.get(f"{API}/samples", params={"hole_code": HOLE}).json()
    n_before = len(before)

    # 一笔里两条互相重叠 -> 整批退回，第一条也不得落库
    payload = {"items": [
        {"segment_no": "SEG-ZK01-03", "scale_start_mm": 0, "scale_end_mm": 100,
         "sample_code": "SMP-BATCH-A"},
        {"segment_no": "SEG-ZK01-03", "scale_start_mm": 50, "scale_end_mm": 150,
         "sample_code": "SMP-BATCH-B"},
    ]}
    r = client.post(f"{API}/samples/batch", json=payload)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SAMPLE_OVERLAP"
    reasons = {c["reason"] for c in r.json()["error"]["details"]["conflicts"]}
    assert "overlaps_within_batch" in reasons

    after = client.get(f"{API}/samples", params={"hole_code": HOLE}).json()
    assert len(after) == n_before
    assert not any(s["sample_code"] in {"SMP-BATCH-A", "SMP-BATCH-B"} for s in after)

    # 合法批次（不同段 + 同段相邻）成功
    ok = {"items": [
        {"segment_no": "SEG-ZK01-03", "scale_start_mm": 0, "scale_end_mm": 100,
         "sample_code": "SMP-BATCH-C"},
        {"segment_no": "SEG-ZK01-01", "scale_start_mm": 0, "scale_end_mm": 80,
         "sample_code": "SMP-BATCH-D"},
    ]}
    r2 = client.post(f"{API}/samples/batch", json=ok)
    assert r2.status_code == 201, r2.text
    assert r2.json()["count"] == 2
    assert len(client.get(f"{API}/samples", params={"hole_code": HOLE}).json()) == n_before + 2


def test_duplicate_sample_code_rejected(client):
    payload = {"segment_no": "SEG-ZK01-03", "scale_start_mm": 0, "scale_end_mm": 10,
               "sample_code": "DUP-CODE"}
    assert client.post(f"{API}/samples", json=payload).status_code == 201
    r = client.post(f"{API}/samples", json={**payload, "scale_start_mm": 20,
                                            "scale_end_mm": 30})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "SAMPLE_CODE_EXISTS"


# ---------------------------------------------------------------- 芯段登记

def test_register_segment_fill_gap_then_overlap_rejected(client):
    # 合法：填满 [600,750) 缺芯
    ok = client.post(f"{API}/segments", json={
        "hole_code": HOLE, "box_no": "BX-04", "segment_no": "SEG-ZK01-04",
        "length_mm": 150, "depth_start_mm": 600})
    assert ok.status_code == 201, ok.text
    assert ok.json()["depth_end_mm"] == 750
    data = client.get(f"{API}/holes/{HOLE}/location",
                     params={"start_mm": 0, "end_mm": 1700}).json()
    assert data["summary"]["missing_length_mm"] == 50  # 仅剩 [1250,1300)
    assert (600, 750) not in {(m["depth_start_mm"], m["depth_end_mm"]) for m in data["missing"]}

    # 重叠：[500,600) 与 SEG-01 [0,600) 在半开语义下相交于 [500,600)
    bad = client.post(f"{API}/segments", json={
        "hole_code": HOLE, "box_no": "BX-99", "segment_no": "SEG-BAD-1",
        "length_mm": 100, "depth_start_mm": 500})
    assert bad.status_code == 409
    err = bad.json()["error"]
    assert err["code"] == "SEGMENT_OVERLAP"
    assert err["details"]["conflicts"][0]["conflict_with"]["segment_no"] == "SEG-ZK01-01"

    # 唯一段号重复
    dup = client.post(f"{API}/segments", json={
        "hole_code": HOLE, "box_no": "BX-04", "segment_no": "SEG-ZK01-04",
        "length_mm": 10, "depth_start_mm": 5000})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "SEGMENT_EXISTS"

    # 被拒段号未落库
    detail = client.get(f"{API}/segments/SEG-BAD-1")
    assert detail.status_code == 404


def test_create_hole_and_cross_hole_independence(client):
    r = client.post(f"{API}/holes", json={"code": "ZK-02", "name": "二号孔"})
    assert r.status_code == 201, r.text
    assert client.post(f"{API}/holes", json={"code": "ZK-02", "name": "重复"}).status_code == 409

    # 不同孔可以使用相同箱号字符串与相近孔深，互不判重叠
    r = client.post(f"{API}/segments", json={
        "hole_code": "ZK-02", "box_no": "BX-01", "segment_no": "SEG-ZK02-01",
        "length_mm": 300, "depth_start_mm": 0})
    assert r.status_code == 201, r.text
    loc = client.get(f"{API}/holes/ZK-02/location",
                     params={"start_mm": 0, "end_mm": 300}).json()
    assert loc["available"][0]["segment_no"] == "SEG-ZK02-01"


# ---------------------------------------------------------------- 校深批次

def test_correction_preview_valid_and_invalid(client):
    valid = client.post(f"{API}/holes/{HOLE}/depth-corrections/preview", json={
        "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}],
        "reason": "孔口标高复核 +10mm"})
    assert valid.status_code == 200, valid.text
    plan = valid.json()
    assert plan["valid"] is True
    ch = plan["changes"][0]
    assert ch["old_depth_start_mm"] == 750 and ch["new_depth_start_mm"] == 760
    assert ch["delta_mm"] == 10
    assert plan["conflicts"] == []

    invalid = client.post(f"{API}/holes/{HOLE}/depth-corrections/preview", json={
        "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 1200}]})
    assert invalid.status_code == 200
    bad_plan = invalid.json()
    assert bad_plan["valid"] is False
    assert bad_plan["conflicts"][0]["segment_a"]["segment_no"] == "SEG-ZK01-02"
    assert bad_plan["conflicts"][0]["segment_b"]["segment_no"] == "SEG-ZK01-03"


def test_apply_invalid_correction_rolls_back_entire_batch(client):
    # 批次含两条：第一条合法移动，第二条制造重叠；整批退回
    body = {"corrections": [
        {"segment_no": "SEG-ZK01-01", "depth_start_mm": 10},   # [10,610)
        {"segment_no": "SEG-ZK01-02", "depth_start_mm": 600},  # [600,1100) 与 SEG-01 重叠
    ], "operator": "校深员甲"}
    r = client.post(f"{API}/holes/{HOLE}/depth-corrections", json=body)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "CORRECTION_OVERLAP"

    # 所有起点保持原样，版本不前进，无批次记录
    segs = {s["segment_no"]: s for s in
            client.get(f"{API}/segments", params={"hole_code": HOLE}).json()}
    assert segs["SEG-ZK01-01"]["depth_start_mm"] == 0
    assert segs["SEG-ZK01-02"]["depth_start_mm"] == 750
    hole = client.get(f"{API}/holes/{HOLE}").json()
    assert hole["depth_revision"] == 0
    history = client.get(f"{API}/holes/{HOLE}/depth-corrections").json()
    assert history == []


def test_apply_valid_correction_shifts_taken_positions(client):
    r = client.post(f"{API}/holes/{HOLE}/depth-corrections", json={
        "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}],
        "reason": "复核校深 +10", "operator": "校深员甲"})
    assert r.status_code == 201, r.text
    corr = r.json()
    assert corr["revision_after"] == 1
    assert corr["items"][0]["delta_mm"] == 10

    hole = client.get(f"{API}/holes/{HOLE}").json()
    assert hole["depth_revision"] == 1

    # 已取位置随芯段换算到新孔深：刻度不变，孔深整体 +10
    data = client.get(f"{API}/holes/{HOLE}/location",
                      params={"start_mm": 0, "end_mm": 1700}).json()
    assert data["depth_revision"] == 1
    taken_003 = next(t for t in data["taken"]
                     if t["segment_no"] == "SEG-ZK01-02" and t["sample_codes"] == ["SMP-ZK01-003"])
    assert (taken_003["scale_start_mm"], taken_003["scale_end_mm"]) == (50, 150)
    assert (taken_003["depth_start_mm"], taken_003["depth_end_mm"]) == (810, 910)

    missing = {(m["depth_start_mm"], m["depth_end_mm"]) for m in data["missing"]}
    assert (600, 760) in missing   # 原缺口起点随 SEG-02 后移而扩大
    assert (1260, 1300) in missing  # SEG-02 终点后移，右侧缺口缩小
    assert data["summary"]["partition_complete"] is True

    # 切样列表的孔深换算同步更新
    samples = client.get(f"{API}/samples",
                          params={"segment_no": "SEG-ZK01-02"}).json()
    s3 = next(s for s in samples if s["sample_code"] == "SMP-ZK01-003")
    assert (s3["depth_start_mm"], s3["depth_end_mm"]) == (810, 910)

    # 历史可查
    history = client.get(f"{API}/holes/{HOLE}/depth-corrections").json()
    assert len(history) == 1 and history[0]["id"] == corr["id"]
    detail = client.get(f"{API}/depth-corrections/{corr['id']}")
    assert detail.status_code == 200
    assert detail.json()["items"][0]["new_depth_start_mm"] == 760


def test_registration_works_during_correction_workflow(client):
    """核对（preview）期间登记切样照常；生效后新登记也按新孔深换算。"""
    # 先发起一次核对（不落库）
    pv = client.post(f"{API}/holes/{HOLE}/depth-corrections/preview", json={
        "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}]})
    assert pv.json()["valid"] is True

    # 核对期间照常登记切样（在 SEG-03 的可取刻度上）
    reg = client.post(f"{API}/samples", json={
        "segment_no": "SEG-ZK01-03", "scale_start_mm": 250, "scale_end_mm": 300,
        "sample_code": "SMP-DURING-CHECK"})
    assert reg.status_code == 201, reg.text

    # 校深生效
    applied = client.post(f"{API}/holes/{HOLE}/depth-corrections", json={
        "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}]})
    assert applied.status_code == 201

    # 校深后登记的切样按当前（新）孔深换算；核对期间登记的记录刻度保持
    data = client.get(f"{API}/holes/{HOLE}/location",
                     params={"start_mm": 1300, "end_mm": 1700}).json()
    during = next(t for t in data["taken"]
                  if "SMP-DURING-CHECK" in t["sample_codes"])
    assert (during["scale_start_mm"], during["scale_end_mm"]) == (250, 300)
    assert (during["depth_start_mm"], during["depth_end_mm"]) == (1550, 1600)
