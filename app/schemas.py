"""请求与响应模型。

区间约定（全系统一致）：
- 单位均为整数毫米；
- 区间半开 ``[start_mm, end_mm)``，含首不含尾；
- 段内刻度 ``scale_*_mm`` 从芯段实物刻度零点（0）起算；
- 孔深区间 = ``[segment.depth_start_mm + scale_start_mm,
  segment.depth_start_mm + scale_end_mm)``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------- 请求

class HoleCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64, description="钻孔编号，如 ZK-01")
    name: str = Field(min_length=1, max_length=128, description="钻孔名称/说明")


class SegmentCreate(BaseModel):
    hole_code: str = Field(default="ZK-01", min_length=1, max_length=64,
                           description="所属钻孔编号（单孔演示默认 ZK-01）")
    box_no: str = Field(min_length=1, max_length=64, description="岩芯箱号（实物箱子）")
    segment_no: str = Field(min_length=1, max_length=64, description="唯一段号，全局唯一")
    length_mm: int = Field(gt=0, le=10_000_000, description="芯段实长（整数毫米）")
    depth_start_mm: int = Field(ge=0, le=100_000_000,
                                description="孔深起点：段内刻度 0 对应的孔深（毫米）")


class SampleRegister(BaseModel):
    segment_no: str = Field(min_length=1, max_length=64, description="凭段号登记")
    scale_start_mm: int = Field(ge=0, description="段内起始刻度（含），从 0 起")
    scale_end_mm: int = Field(ge=0, description="段内结束刻度（不含），不得超过芯段实长")
    sample_code: str | None = Field(default=None, max_length=64, description="可选切样编号")
    operator: str | None = Field(default=None, max_length=64, description="切样员")
    note: str | None = Field(default=None, max_length=500, description="备注")

    @model_validator(mode="after")
    def _check_scale_order(self) -> "SampleRegister":
        if self.scale_end_mm <= self.scale_start_mm:
            raise ValueError("刻度区间必须满足 scale_end_mm > scale_start_mm（含首不含尾）")
        return self


class SampleBatchCreate(BaseModel):
    items: list[SampleRegister] = Field(min_length=1, max_length=500,
                                        description="同一笔登记的多段切样；任一区间碰到已取部分则整笔退回")


class CorrectionItem(BaseModel):
    segment_no: str = Field(min_length=1, max_length=64)
    depth_start_mm: int = Field(ge=0, le=100_000_000,
                                description="校正后的孔深起点（毫米）")


class CorrectionCreate(BaseModel):
    corrections: list[CorrectionItem] = Field(min_length=1, max_length=500,
                                              description="本批校深的段号与新孔深起点")
    reason: str | None = Field(default=None, max_length=500, description="校深依据/原因")
    operator: str | None = Field(default=None, max_length=64, description="校深核对人")


# ---------------------------------------------------------------- 响应

class IntervalOut(BaseModel):
    depth_start_mm: int
    depth_end_mm: int
    length_mm: int


class LocatedIntervalOut(IntervalOut):
    """已取/可取区间：除孔深区间外，带实物箱号、唯一段号与段内刻度。"""

    box_no: str
    segment_no: str
    scale_start_mm: int = Field(description="区间起点对应的段内刻度（含）")
    scale_end_mm: int = Field(description="区间终点对应的段内刻度（不含）")
    sample_ids: list[int] = Field(default_factory=list,
                                  description="已取区间合并自哪些切样记录（仅 taken）")
    sample_codes: list[str | None] = Field(default_factory=list)


class LocationSummary(BaseModel):
    query_length_mm: int
    missing_length_mm: int
    taken_length_mm: int
    available_length_mm: int
    segment_count: int
    sample_count_in_hole: int
    partition_complete: bool = Field(description="三类区间长度之和是否等于查询长度")


class LocationResponse(BaseModel):
    hole_code: str
    query_start_mm: int
    query_end_mm: int
    generated_at: datetime = Field(description="本次查询的统一时刻（UTC）")
    depth_revision: int = Field(description="查询所用孔深起点校深版本")
    missing: list[IntervalOut]
    taken: list[LocatedIntervalOut]
    available: list[LocatedIntervalOut]
    summary: LocationSummary


class SegmentOut(BaseModel):
    segment_no: str
    hole_code: str
    box_no: str
    length_mm: int
    depth_start_mm: int
    depth_end_mm: int
    created_at: str


class SampleOut(BaseModel):
    id: int
    sample_code: str | None
    segment_no: str
    box_no: str | None = None
    hole_code: str | None = None
    scale_start_mm: int
    scale_end_mm: int
    scale_length_mm: int
    segment_length_mm: int | None = None
    depth_start_mm: int
    depth_end_mm: int
    operator: str | None
    note: str | None
    created_at: str


class CorrectionChangeOut(BaseModel):
    segment_no: str
    box_no: str
    old_depth_start_mm: int
    new_depth_start_mm: int
    delta_mm: int
    old_depth_end_mm: int
    new_depth_end_mm: int


class CorrectionPlanOut(BaseModel):
    hole_code: str
    valid: bool
    changes: list[CorrectionChangeOut]
    conflicts: list[dict[str, Any]]
    resulting_segments: list[dict[str, Any]]


class CorrectionItemOut(BaseModel):
    id: int
    correction_id: int
    segment_no: str
    old_depth_start_mm: int
    new_depth_start_mm: int
    delta_mm: int


class CorrectionOut(BaseModel):
    id: int
    hole_code: str
    reason: str | None
    operator: str | None
    status: str
    revision_after: int | None
    created_at: str
    items: list[CorrectionItemOut]
