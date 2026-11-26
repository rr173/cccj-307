"""Domain model: network, permits, closures and version snapshots.

The domain layer is pure: it never opens the database. A :class:`Snapshot`
is the materialized state obtained by replaying the immutable event log up
to a given version, and every policy decision is a function of a snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .timeutil import ensure_aware


@dataclass(frozen=True)
class Window:
    """Half-open time window ``[start, end)``."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", ensure_aware(self.start))
        object.__setattr__(self, "end", ensure_aware(self.end))
        if self.end <= self.start:
            raise ValueError("window end must be strictly after start")

    def overlaps(self, other: "Window") -> bool:
        return self.start < other.end and other.start < self.end

    def clip(self, lo: datetime, hi: datetime | None) -> "Window | None":
        """Intersect this window with ``[lo, hi)``; return None if empty."""
        lo = ensure_aware(lo)
        s = self.start if self.start > lo else lo
        e = self.end
        if hi is not None:
            hi = ensure_aware(hi)
            e = e if e < hi else hi
        if s < e:
            return Window(s, e)
        return None


@dataclass(frozen=True)
class Zone:
    zone_id: str
    entries: frozenset[str]
    exits: frozenset[str]


@dataclass(frozen=True)
class Network:
    nodes: frozenset[str]
    # directed edges, keyed by edge id
    edges: dict[str, tuple[str, str]]
    zones: dict[str, Zone]

    def successors(self, blocked_edges: frozenset[str]) -> dict[str, list[str]]:
        adj: dict[str, list[str]] = {n: [] for n in self.nodes}
        for edge_id, (u, v) in self.edges.items():
            if edge_id not in blocked_edges:
                adj[u].append(v)
        return adj


@dataclass
class Permit:
    permit_id: str
    applicant: str
    reason: str
    status: str  # pending | approved | rejected | withdrawn
    # raw requested occupations, keyed by edge id
    occupations: dict[str, list[Window]]
    created_version: int
    decided_version: int | None = None
    withdrawn_version: int | None = None
    withdrawn_at: datetime | None = None

    def active_windows(self, at_or_after: datetime | None = None) -> dict[str, list[Window]]:
        """Occupations that have an un-ended portion.

        Withdrawal only ends portions that have not yet happened: the windows
        are clipped at the withdrawal effective time.
        """
        out: dict[str, list[Window]] = {}
        for edge_id, windows in self.occupations.items():
            kept: list[Window] = []
            for w in windows:
                clipped = w
                if self.withdrawn_at is not None:
                    clipped = w.clip(w.start, self.withdrawn_at)
                if at_or_after is not None and clipped is not None:
                    clipped = clipped.clip(at_or_after, None)
                if clipped is not None:
                    kept.append(clipped)
            if kept:
                out[edge_id] = kept
        return out


@dataclass
class Closure:
    closure_id: str
    edge_id: str
    reason: str
    start: datetime
    end: datetime | None  # None => still open at the snapshot version
    created_version: int
    ended_version: int | None = None


@dataclass
class Snapshot:
    """Materialized world state at version ``version``."""

    version: int
    network: Network | None
    permits: dict[str, Permit] = field(default_factory=dict)
    closures: dict[str, Closure] = field(default_factory=dict)
    # effective time of the last event included in this snapshot
    anchor: datetime | None = None

    # -- state queries -----------------------------------------------------

    def approved_permits(self) -> list[Permit]:
        return [p for p in self.permits.values() if p.status == "approved"]

    def closure_windows(self, horizon_end: datetime) -> dict[str, list[Window]]:
        """Bounded closure windows: open closures run to ``horizon_end``."""
        out: dict[str, list[Window]] = {}
        for c in self.closures.values():
            end = c.end if c.end is not None else horizon_end
            if c.start >= end:
                continue
            out.setdefault(c.edge_id, []).append(Window(c.start, end))
        return out

    def permit_windows(
        self,
        horizon_end: datetime,
        only: Permit | None = None,
        at_or_after: datetime | None = None,
    ) -> dict[str, list[Window]]:
        out: dict[str, list[Window]] = {}
        permits = [only] if only is not None else self.approved_permits()
        for p in permits:
            for edge_id, windows in p.active_windows(at_or_after).items():
                for w in windows:
                    clipped = w.clip(w.start, horizon_end)
                    if clipped is not None:
                        out.setdefault(edge_id, []).append(clipped)
        return out
