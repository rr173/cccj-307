"""Time helpers.

All business time is stored and handled as timezone-aware UTC datetimes.
All windows are half-open intervals ``[start, end)``.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_aware(dt: datetime) -> datetime:
    """Return ``dt`` as a timezone-aware UTC datetime.

    Naive datetimes are rejected by the API schema, but this guard keeps the
    domain layer safe against direct callers.
    """
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware (use e.g. '2026-11-26T08:00:00Z')")
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime) -> str:
    return ensure_aware(dt).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return ensure_aware(dt)
