"""整数毫米半开区间工具。

所有区间统一为 ``[start, end)``：含首、不含尾，端点均为整数毫米。
段内刻度以芯段物理刻度零点为起点，因此段内刻度区间 ``[s0, s1)``
映射到孔深区间 ``[depth_start + s0, depth_start + s1)``。
"""

from __future__ import annotations

from typing import Iterable, Sequence

Interval = tuple[int, int]


def valid(iv: Interval) -> bool:
    return isinstance(iv, tuple) and len(iv) == 2 and iv[0] < iv[1]


def intersects(a: Interval, b: Interval) -> bool:
    """两个半开区间是否有非空交集（相邻 ``[0,100)`` 与 ``[100,200)`` 不算重叠）。"""
    return max(a[0], b[0]) < min(a[1], b[1])


def intersection(a: Interval, b: Interval) -> Interval | None:
    """返回交集；无交集返回 None。"""
    lo = max(a[0], b[0])
    hi = min(a[1], b[1])
    return (lo, hi) if lo < hi else None


def clamp(iv: Interval, bounds: Interval) -> Interval | None:
    """把区间裁剪到 ``bounds`` 内。"""
    return intersection(iv, bounds)


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """合并相交或首尾相接的区间，返回按起点排序的并集。"""
    items = sorted((s, e) for s, e in intervals if s < e)
    merged: list[Interval] = []
    for s, e in items:
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        elif e > merged[-1][1]:
            merged[-1] = (merged[-1][0], e)
    return merged


def subtract(base: Interval, cuts: Sequence[Interval] | Iterable[Interval]) -> list[Interval]:
    """从 ``base`` 中扣除 ``cuts`` 的并集，返回剩余的若干半开区间。

    ``cuts`` 可以超出 ``base``，会先被裁剪；切口之间允许重叠或相邻。
    """
    bs, be = base
    pieces: list[Interval] = [(bs, be)]
    clipped: list[Interval] = []
    for cs, ce in cuts:
        lo = max(cs, bs)
        hi = min(ce, be)
        if lo < hi:
            clipped.append((lo, hi))
    for cs, ce in merge_intervals(clipped):
        next_pieces: list[Interval] = []
        for ps, pe in pieces:
            if ce <= ps or cs >= pe:
                # 切口与该段不相交
                next_pieces.append((ps, pe))
                continue
            if cs > ps:
                next_pieces.append((ps, min(cs, pe)))
            if ce < pe:
                next_pieces.append((max(ce, ps), pe))
        pieces = [(s, e) for s, e in next_pieces if e > s]
    return pieces


def length(iv: Interval) -> int:
    return iv[1] - iv[0]


def partition_length(intervals: Iterable[Interval]) -> int:
    """区间并集的总长度（自动合并重叠/相邻）。"""
    return sum(e - s for s, e in merge_intervals(intervals))
