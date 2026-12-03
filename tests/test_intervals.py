"""区间数学工具的边界单元测试（整数毫米、半开）。"""

from __future__ import annotations

from app import intervals as iv


def test_half_open_adjacent_intervals_do_not_overlap():
    assert iv.intersects((0, 100), (100, 200)) is False
    assert iv.intersection((0, 100), (100, 200)) is None
    assert iv.intersects((0, 101), (100, 200)) is True
    assert iv.intersection((0, 101), (100, 200)) == (100, 101)


def test_merge_adjacent_and_overlapping():
    assert iv.merge_intervals([(100, 200), (0, 100), (300, 400), (350, 450)]) == \
        [(0, 200), (300, 450)]


def test_subtract_basic_gap():
    # [0,1700) 扣除两段芯段覆盖 -> 两个缺芯
    pieces = iv.subtract((0, 1700), [(0, 600), (750, 1250), (1300, 1700)])
    assert pieces == [(600, 750), (1250, 1300)]


def test_subtract_samples_from_segment():
    # 段 [0,600)，已取 [100,200) 与 [400,450)
    pieces = iv.subtract((0, 600), [(100, 200), (400, 450)])
    assert pieces == [(0, 100), (200, 400), (450, 600)]


def test_subtract_cuts_outside_base_and_overlapping_cuts():
    pieces = iv.subtract((100, 500), [(0, 200), (150, 300), (400, 999)])
    # 并集切口裁剪到 base 后为 [100,300) 与 [400,500)
    assert pieces == [(300, 400)]


def test_partition_length_invariant():
    assert iv.partition_length([(0, 100), (100, 200), (150, 250)]) == 250
