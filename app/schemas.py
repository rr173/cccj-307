"""Pydantic request/response schemas.

Every input datetime must be timezone-aware; naive values are rejected with
HTTP 422 so that half-open window semantics stay unambiguous.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware, e.g. 2026-11-26T08:00:00Z")
    return dt


class EdgeIn(BaseModel):
    edge_id: str = Field(min_length=1)
    from_node: str = Field(min_length=1)
    to_node: str = Field(min_length=1)


class ReserveEdgeIn(BaseModel):
    edge_id: str = Field(min_length=1)
    minutes: int = Field(gt=0, description="Whole-minute traversal time (positive integer)")


class ZoneIn(BaseModel):
    zone_id: str = Field(min_length=1)
    entries: list[str] = Field(min_length=1)
    exits: list[str] = Field(min_length=1)


class NetworkIn(BaseModel):
    nodes: list[str] = Field(default_factory=list)
    edges: list[EdgeIn]
    zones: list[ZoneIn]
    # Optional one-time rescue-reservation configuration. Once present the
    # network becomes immutable.
    reserve_edges: list[ReserveEdgeIn] = Field(default_factory=list)

    @field_validator("nodes")
    @classmethod
    def _unique_nodes(cls, v: list[str]) -> list[str]:
        if len(v) != len(set(v)):
            raise ValueError("duplicate node ids are not allowed")
        return v

    @field_validator("edges")
    @classmethod
    def _unique_edges(cls, v: list["EdgeIn"]) -> list["EdgeIn"]:
        ids = [e.edge_id for e in v]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate edge ids are not allowed")
        return v

    @field_validator("zones")
    @classmethod
    def _unique_zones(cls, v: list["ZoneIn"]) -> list["ZoneIn"]:
        ids = [z.zone_id for z in v]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate zone ids are not allowed")
        return v

    @field_validator("reserve_edges")
    @classmethod
    def _unique_reserve(cls, v: list["ReserveEdgeIn"]) -> list["ReserveEdgeIn"]:
        ids = [e.edge_id for e in v]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate reserve edge ids are not allowed")
        return v


class WindowIn(BaseModel):
    start: datetime
    end: datetime

    @field_validator("start", "end")
    @classmethod
    def _tz(cls, v: datetime) -> datetime:
        return _aware(v)


class OccupationIn(BaseModel):
    edge_id: str = Field(min_length=1)
    windows: list[WindowIn] = Field(min_length=1)


class PermitIn(BaseModel):
    applicant: str = Field(min_length=1)
    reason: str = ""
    occupations: list[OccupationIn] = Field(min_length=1)


class DecisionIn(BaseModel):
    expected_version: int = Field(ge=0)
    note: str = ""
    # Instant at which the decision is processed; defaults to the server clock.
    # Reservations whose last leg already exited by then no longer block.
    processed_at: datetime | None = None

    @field_validator("processed_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class WithdrawIn(BaseModel):
    expected_version: int = Field(ge=0)
    effective_at: datetime | None = None

    @field_validator("effective_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class ClosureIn(BaseModel):
    edge_id: str = Field(min_length=1)
    reason: str = ""
    expected_version: int = Field(ge=0)
    effective_at: datetime | None = None
    # Filing instant ("办理封路时"); default is the server clock. It decides
    # which reservation legs count as already entered.
    processed_at: datetime | None = None

    @field_validator("effective_at", "processed_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class ReopenIn(BaseModel):
    expected_version: int = Field(ge=0)
    effective_at: datetime | None = None

    @field_validator("effective_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class EvaluateIn(BaseModel):
    occupations: list[OccupationIn] = Field(min_length=1)
    at_version: int | None = Field(default=None, ge=0)
    # Decision instant for reservation-overlap checks; defaults to server clock.
    processed_at: datetime | None = None

    @field_validator("processed_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class ReservationConfigIn(BaseModel):
    expected_version: int = Field(ge=0)
    reserve_edges: list[ReserveEdgeIn] = Field(min_length=1)


class ReservationPlanIn(BaseModel):
    """Dry-run request; no version guard because nothing is written."""

    vehicle_id: str = Field(default="", description="Only used to ignore own trips")
    origin: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    earliest_departure: datetime
    latest_arrival: datetime
    requested_at: datetime | None = None
    at_version: int | None = Field(default=None, ge=0)

    @field_validator("earliest_departure", "latest_arrival", "requested_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)

    @field_validator("destination")
    @classmethod
    def _distinct(cls, v: str, info) -> str:
        if info.data.get("origin") == v:
            raise ValueError("destination must differ from origin")
        return v

    @model_validator(mode="after")
    def _time_order(self) -> "ReservationPlanIn":
        if self.latest_arrival <= self.earliest_departure:
            raise ValueError("latest_arrival must be after earliest_departure")
        return self


class ReservationIn(ReservationPlanIn):
    expected_version: int = Field(ge=0)


class RenewalIn(BaseModel):
    expected_version: int = Field(ge=0)
    # Processing instant; the renewed trip may not set off before it.
    requested_at: datetime | None = None

    @field_validator("requested_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)


class SiteWorkStartIn(BaseModel):
    """Register the server-accepted actual start and promised return deadline."""

    model_config = {"extra": "ignore"}

    expected_version: int | None = Field(default=None, ge=0)
    permit_id: str | None = None
    edge_id: str | None = None
    due_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _aliases_and_required(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if out.get("edge_id") is None:
            for key in ("edge", "edgeId", "road_edge_id", "segment_id"):
                if out.get(key):
                    out["edge_id"] = out[key]
                    break
        if out.get("permit_id") is None:
            for key in ("permit", "permitId", "permit_no", "permit_number"):
                if out.get(key):
                    out["permit_id"] = out[key]
                    break
        if out.get("due_at") is None:
            for key in (
                "latest_return_time",
                "return_time",
                "latest_handover_at",
                "latest_handover_time",
                "handover_time",
                "return_deadline",
                "handover_deadline",
                "must_return_at",
                "required_return_at",
                "return_by",
                "return_before",
                "latest_clear_at",
                "clear_by",
                "handover_at",
                "completion_deadline",
                "finish_by",
                "deadline",
                "due",
            ):
                if out.get(key) is not None:
                    out["due_at"] = out[key]
                    break
        return out

    @field_validator("due_at")
    @classmethod
    def _tz(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _aware(v)

    @model_validator(mode="after")
    def _required(self) -> "SiteWorkStartIn":
        if not self.edge_id:
            raise ValueError("edge_id is required")
        if self.due_at is None:
            raise ValueError(
                "due_at/latest_return_at (latest handover time) is required"
            )
        return self


class SiteWorkReturnIn(BaseModel):
    expected_version: int | None = Field(default=None, ge=0)
    registration_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if not out.get("registration_id"):
            for key in (
                "site_id",
                "work_id",
                "work_registration_id",
                "site_registration_id",
                "start_id",
                "id",
            ):
                if out.get(key):
                    out["registration_id"] = out[key]
                    break
        return out


# -- finance ----------------------------------------------------------------


class FinanceEnableIn(BaseModel):
    expected_version: int = Field(ge=0)
    daily_rate: int = Field(gt=0, description="Positive integer charged per road per UTC day")


class VoucherIn(BaseModel):
    """A financial voucher: deposit, subsidy grant, or cash refund.

    Reusing a voucher id with identical content is an idempotent retry; reusing
    it with different content is rejected.
    """

    expected_version: int = Field(ge=0)
    voucher_id: str = Field(min_length=1)
    kind: Literal["deposit", "subsidy", "refund"]
    applicant: str = Field(min_length=1)
    amount: int = Field(gt=0)
    # subsidy only: covered road segments (empty == any segment)
    edges: list[str] = Field(default_factory=list)
    # subsidy only: inclusive UTC day range
    coverage_start_day: date | None = None
    coverage_end_day: date | None = None

    @field_validator("edges")
    @classmethod
    def _unique_edges(cls, v: list[str]) -> list[str]:
        if len(v) != len(set(v)):
            raise ValueError("duplicate subsidy edges are not allowed")
        return v

    @model_validator(mode="after")
    def _subsidy_bounds(self) -> "VoucherIn":
        if self.kind == "subsidy":
            if self.coverage_start_day is None or self.coverage_end_day is None:
                raise ValueError(
                    "subsidy vouchers require coverage_start_day and coverage_end_day"
                )
            if self.coverage_end_day < self.coverage_start_day:
                raise ValueError(
                    "coverage_end_day must be on or after coverage_start_day"
                )
        elif self.coverage_start_day is not None or self.coverage_end_day is not None:
            raise ValueError("coverage days are only valid on subsidy vouchers")
        elif self.edges:
            raise ValueError("edges are only valid on subsidy vouchers")
        return self


class SettlementIn(BaseModel):
    expected_version: int = Field(ge=0)
    applicant: str = Field(min_length=1)
    through_day: date = Field(description="Settle all ended UTC days up to and including this one")
