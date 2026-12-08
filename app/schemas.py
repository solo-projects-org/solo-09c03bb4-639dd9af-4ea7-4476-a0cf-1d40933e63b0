"""API 请求模型。响应统一用 dict 序列化，便于携带核算明细。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .timeutil import TimeParseError, parse_hour


class SiteCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: Optional[str] = Field(default=None, max_length=128)


class ActivityCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    activity_date: str = Field(description="UTC 日历日 YYYY-MM-DD")
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=1, le=24)
    activity_id: Optional[str] = Field(default=None, max_length=96)
    note: str = Field(default="", max_length=500)

    @field_validator("activity_date")
    @classmethod
    def _check_date(cls, v: str) -> str:
        from .timeutil import parse_date

        parse_date(v)
        return v

    def model_post_init(self, __context: object) -> None:
        if self.start_hour >= self.end_hour:
            from .errors import ValidationError

            raise ValidationError(
                "活动必须覆盖至少一个整点小时：start_hour 必须小于 end_hour",
                {"start_hour": self.start_hour, "end_hour": self.end_hour},
            )


class ReadingCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    hour: str = Field(description="UTC 整点，如 2026-11-18T11:00:00Z")
    kwh: float = Field(ge=0)
    report_type: Literal["initial", "supplement"] = "initial"
    submitted_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)

    @field_validator("hour")
    @classmethod
    def _check_hour(cls, v: str) -> str:
        try:
            return parse_hour(v)
        except TimeParseError as exc:
            from .errors import ValidationError

            raise ValidationError(str(exc)) from exc


class BulkReadingCreate(BaseModel):
    readings: list[ReadingCreate] = Field(min_length=1, max_length=2000)


class CorrectionCreate(BaseModel):
    site_id: str = Field(min_length=1, max_length=64)
    hour: str
    kwh: float = Field(ge=0)
    submitted_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)

    @field_validator("hour")
    @classmethod
    def _check_hour(cls, v: str) -> str:
        try:
            return parse_hour(v)
        except TimeParseError as exc:
            from .errors import ValidationError

            raise ValidationError(str(exc)) from exc


class ReviewAction(BaseModel):
    reviewed_by: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=500)
    reason: Optional[str] = Field(default=None, max_length=500)
