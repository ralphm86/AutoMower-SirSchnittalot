"""Validated request DTOs for the web API."""

import itertools
import re
import time
from typing import Literal, Self

from pydantic import BaseModel, Field, field_validator, model_validator


_MONTH_DAY_PATTERN = r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"
_TIME_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
_GPS_MIN_TS = 1_577_836_800
_GPS_MAX_TS_AHEAD_S = 3600
_GPS_BATCH_MAX = 500


class ConnectRequest(BaseModel):
    address: str = Field(min_length=1, max_length=64)
    channel_id: int = Field(default=1197489078, ge=0)
    pin: int | None = Field(default=None, ge=0, le=999999)

    @field_validator("address")
    @classmethod
    def strip_address(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("address cannot be blank")
        return value


class TaskModel(BaseModel):
    start_seconds: int = Field(ge=0, le=86399)
    duration_seconds: int = Field(gt=0, le=86400)
    monday: bool = False
    tuesday: bool = False
    wednesday: bool = False
    thursday: bool = False
    friday: bool = False
    saturday: bool = False
    sunday: bool = False

    @model_validator(mode="after")
    def require_day(self) -> Self:
        if not any(
            (
                self.monday,
                self.tuesday,
                self.wednesday,
                self.thursday,
                self.friday,
                self.saturday,
                self.sunday,
            )
        ):
            raise ValueError("at least one weekday must be selected")
        return self


class ScheduleRequest(BaseModel):
    tasks: list[TaskModel]


class ScheduleRestoreRequest(BaseModel):
    backup_id: str = Field(min_length=1)


class ControlModeRequest(BaseModel):
    target_mode: Literal["smart", "classic"]
    restore_calendar: bool = True
    backup_id: str | None = Field(default=None, min_length=1)
    tasks: list[TaskModel] | None = None

    @model_validator(mode="after")
    def validate_calendar_choice(self) -> Self:
        if self.target_mode == "smart" and (
            self.tasks is not None or self.backup_id is not None
        ):
            raise ValueError(
                "Smart mode uses an automatic calendar backup, not replacement tasks"
            )
        if self.target_mode == "classic" and self.restore_calendar and self.tasks is not None:
            raise ValueError(
                "Choose either a saved backup or replacement tasks, not both"
            )
        if self.target_mode == "classic" and not self.restore_calendar and self.backup_id:
            raise ValueError("A backup id requires restore_calendar=true")
        return self


class MowRequest(BaseModel):
    duration_hours: float = 3.0


class ParkDurationRequest(BaseModel):
    duration_hours: float = 1.0


class WindowModel(BaseModel):
    day: int = Field(ge=0, le=6)
    start_hour: int = Field(ge=0, le=23)
    end_hour: int = Field(ge=1, le=24)

    @model_validator(mode="after")
    def ordered_window(self) -> Self:
        if self.end_hour <= self.start_hour:
            raise ValueError("end_hour must be after start_hour")
        return self


class PlannerConfigRequest(BaseModel):
    enabled: bool = False
    location_lat: float = Field(default=52.52, ge=-90, le=90)
    location_lon: float = Field(default=13.40, ge=-180, le=180)
    location_name: str = ""
    available_windows: list[WindowModel] = Field(default_factory=list)
    target_hours_per_day: float = Field(default=2.0, ge=0.25, le=12)
    min_duration_minutes: int = Field(default=30, ge=15, le=720)
    max_duration_minutes: int = Field(default=180, ge=15, le=720)
    mowing_interval_days: int = Field(default=2, ge=1, le=14)
    replan_interval_hours: float = Field(default=6.0, ge=1, le=168)
    replan_time: str = ""
    max_wind_speed_ms: float = Field(default=10.0, ge=0)
    max_rain_mm_h: float = Field(default=0.5, ge=0)
    min_temp_celsius: float = Field(default=5.0, ge=-10, le=30)
    rain_delay_minutes: int = Field(default=0, ge=0)
    watchdog_enabled: bool = False
    watchdog_interval_minutes: int = Field(default=5, ge=1, le=1440)
    watchdog_dry_delay_minutes: int = Field(default=0, ge=0, le=1440)
    hedgehog_protection: bool = False
    heat_stress_protection: bool = False
    heat_stress_temp_celsius: float = Field(default=28.0, ge=20, le=45)
    heat_stress_no_mow_start_hour: int = Field(default=11, ge=0, le=23)
    heat_stress_no_mow_end_hour: int = Field(default=17, ge=1, le=24)
    heat_stress_interval_days: int = Field(default=2, ge=1, le=14)
    dew_avoidance_enabled: bool = False
    dew_avoidance_auto: bool = True
    dew_avoidance_hours_after_sunrise: float = Field(
        default=2.0, ge=0.25, le=4
    )
    adaptive_enabled: bool = False
    adaptive_session_hours: float = Field(default=3.0, ge=0.25, le=12)
    adaptive_peak_interval_days: int = Field(default=2, ge=1, le=14)
    adaptive_soil_capacity_mm: float = Field(default=40.0, gt=0)
    winter_earliest_md: str = Field("10-01", pattern=_MONTH_DAY_PATTERN)
    winter_exit_earliest_md: str = Field("03-01", pattern=_MONTH_DAY_PATTERN)

    @field_validator("replan_time")
    @classmethod
    def validate_replan_time(cls, value: str) -> str:
        if value and not re.fullmatch(_TIME_PATTERN, value):
            raise ValueError("replan_time must be HH:MM or empty")
        return value

    @model_validator(mode="after")
    def validate_relationships(self) -> Self:
        if self.min_duration_minutes > self.max_duration_minutes:
            raise ValueError(
                "min_duration_minutes cannot exceed max_duration_minutes"
            )
        ordered = sorted(
            self.available_windows,
            key=lambda window: (window.day, window.start_hour, window.end_hour),
        )
        for previous, current in itertools.pairwise(ordered):
            if previous.day == current.day and current.start_hour < previous.end_hour:
                raise ValueError("mowing windows on the same day cannot overlap")
        return self


class GpsUpdate(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0)
    ts: int | None = None
    mowing: bool | None = None

    @field_validator("ts")
    @classmethod
    def validate_timestamp(cls, value: int | None) -> int | None:
        if value is not None and not (
            _GPS_MIN_TS <= value <= time.time() + _GPS_MAX_TS_AHEAD_S
        ):
            raise ValueError("ts is not a plausible epoch time")
        return value


class GpsBatch(BaseModel):
    fixes: list[GpsUpdate] = Field(min_length=1, max_length=_GPS_BATCH_MAX)
