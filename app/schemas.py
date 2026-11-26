"""Pydantic request/response schemas.

Every input datetime must be timezone-aware; naive values are rejected with
HTTP 422 so that half-open window semantics stay unambiguous.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware, e.g. 2026-11-26T08:00:00Z")
    return dt


class EdgeIn(BaseModel):
    edge_id: str = Field(min_length=1)
    from_node: str = Field(min_length=1)
    to_node: str = Field(min_length=1)


class ZoneIn(BaseModel):
    zone_id: str = Field(min_length=1)
    entries: list[str] = Field(min_length=1)
    exits: list[str] = Field(min_length=1)


class NetworkIn(BaseModel):
    nodes: list[str] = Field(default_factory=list)
    edges: list[EdgeIn]
    zones: list[ZoneIn]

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

    @field_validator("effective_at")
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
