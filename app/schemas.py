"""Request / response models for the FastAPI layer."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class RollCreate(BaseModel):
    id: str = Field(..., min_length=1, description="剪单（底片卷）编号")
    frame_count: int = Field(..., ge=1, le=36, description="画格数，最多 36")
    allowed_gaps: list[int] = Field(
        ...,
        description="允许下剪的格缝：格缝 g 位于第 g 格与第 g+1 格之间，取值范围 1–frame_count-1",
    )


class CutOrderRequest(BaseModel):
    id: str = Field(..., min_length=1, description="剪单编号；客户端指定，可用于重试")
    gaps: list[int] = Field(..., min_length=1, description="本次剪单包含的剪口，可成组发单")


class CutOrderBatchCreate(BaseModel):
    orders: list[CutOrderRequest] = Field(..., min_length=1, description="成组发单：一次可发多张剪单")


class CutOrderReport(BaseModel):
    roll_id: str = Field(..., min_length=1, description="该剪单所属的底片卷，用于校验凭单归属")
    outcome: Literal["cut", "untouched"] = Field(
        ..., description="cut=已剪；untouched=未动，格缝随后可再领"
    )


class ScanCreate(BaseModel):
    id: str = Field(..., min_length=1, description="扫描申请编号；客户端指定，可用于重试")
    roll_id: str = Field(..., min_length=1)
    start_frame: int = Field(..., ge=1, le=36)
    end_frame: int = Field(..., ge=1, le=36)

    @model_validator(mode="after")
    def check_range(self) -> ScanCreate:
        if not (self.start_frame <= self.end_frame):
            raise ValueError("start_frame 不能大于 end_frame")
        return self


class SleeveLoadCreate(BaseModel):
    id: str = Field(..., min_length=1, description="凭条编号；客户端指定，可用于重试")
    roll_id: str = Field(..., min_length=1)
    start_frame: int = Field(..., ge=1, le=36, description="片条首格")
    end_frame: int = Field(..., ge=1, le=36, description="片条末格")
    slot: str = Field(..., min_length=1, description="槽号；一槽同时只放一条")

    @model_validator(mode="after")
    def check_range(self) -> SleeveLoadCreate:
        if not (self.start_frame <= self.end_frame):
            raise ValueError("start_frame 不能大于 end_frame")
        return self


class SleeveMoveCreate(BaseModel):
    id: str = Field(..., min_length=1, description="新凭条编号；客户端指定，可用于重试")
    slot: str = Field(..., min_length=1, description="目标槽号")
