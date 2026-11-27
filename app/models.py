"""Domain model: network, permits, closures and version snapshots.

The domain layer is pure: it never opens the database. A :class:`Snapshot`
is the materialized state obtained by replaying the immutable event log up
to a given version, and every policy decision is a function of a snapshot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .timeutil import ensure_aware

#: A closure with no recorded end blocks travel indefinitely. Planning uses
#: this concrete far-future point so half-open arithmetic stays simple.
OPEN_END = datetime(9999, 1, 1, tzinfo=timezone.utc)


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
    # edges that emergency vehicles may reserve, with whole-minute travel time
    reserve_edges: frozenset[str] = frozenset()
    transit_minutes: dict[str, int] = field(default_factory=dict)

    @property
    def reservable(self) -> bool:
        return bool(self.reserve_edges)

    def travel_time(self, edge_id: str) -> "timedelta | None":
        minutes = self.transit_minutes.get(edge_id)
        return None if minutes is None else timedelta(minutes=minutes)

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
    #: edge id -> UTC days already settled (billed) for this permit. Recorded
    #: on the bill event so replay can never re-bill or retro-change a day.
    processed_days: dict[str, set[date]] = field(default_factory=dict)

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


@dataclass(frozen=True)
class TripLeg:
    """One booked edge traversal, with entry and exit instants."""

    edge_id: str
    from_node: str
    to_node: str
    enter_at: datetime
    exit_at: datetime

    @property
    def window(self) -> Window:
        return Window(self.enter_at, self.exit_at)


@dataclass
class Reservation:
    """A confirmed (or interrupted) rescue-vehicle itinerary.

    A reservation holds one half-open occupancy window per travelled edge. It
    becomes ``interrupted`` when an emergency closure is registered while it
    is under way: every leg that had not yet been entered is released and the
    vehicle is pinned at the stop node (the end of the last kept leg, or the
    origin when the very first leg is cut).
    """

    reservation_id: str
    vehicle_id: str
    origin: str
    destination: str
    earliest_departure: datetime
    latest_arrival: datetime
    #: eligibility anchor: created_version for a new booking, or the
    #: interrupted reservation it continues
    created_version: int
    status: str  # confirmed | interrupted
    legs: list[TripLeg]
    #: instant from which the vehicle may depart again (booking time / stop
    #: ready time); legs before it are kept but cannot be edited
    effective_from: datetime
    #: version at which the trip last reached confirmed (booked or renewed)
    confirmed_version: int
    interrupted_version: int | None = None
    interrupted_at: datetime | None = None
    stop_node: str | None = None
    stop_arrival: datetime | None = None
    #: optional cause/source metadata for the latest interruption
    interruption_reason: str | None = None
    interruption_source_type: str | None = None
    interruption_source_id: str | None = None
    #: legs cut by the closure that interrupted this trip (kept for audit)
    released_legs: list[TripLeg] = field(default_factory=list)


@dataclass
class Closure:
    closure_id: str
    edge_id: str
    reason: str
    start: datetime
    end: datetime | None  # None => still open at the snapshot version
    created_version: int
    ended_version: int | None = None
    #: :class:`Reservation` legs released the moment this closure was filed
    released_legs: list[dict] = field(default_factory=list)
    #: per-reservation stop records recorded with this closure
    interruptions: list[dict] = field(default_factory=list)


@dataclass
class SiteWork:
    """An officer-registered physical occupation of one directed edge.

    The permit's printed end time is not proof that the site has been cleared.
    A registration therefore blocks from its server-recorded start until the
    promised return deadline. If that deadline passes without a return
    confirmation, the block becomes open-ended until clearance is recorded.
    """

    registration_id: str
    permit_id: str
    edge_id: str
    started_at: datetime
    due_at: datetime
    created_version: int
    #: active | overdue | returned
    status: str = "active"
    overdue_at: datetime | None = None
    overdue_version: int | None = None
    returned_at: datetime | None = None
    returned_version: int | None = None
    #: interruption summaries carried by the overdue version for this site
    interruptions: list[dict] = field(default_factory=list)

    @property
    def returned(self) -> bool:
        return self.returned_at is not None

    def window_end(self) -> datetime:
        if self.returned_at is not None:
            return self.returned_at
        if self.overdue_at is not None:
            return OPEN_END
        return self.due_at


@dataclass
class Snapshot:
    """Materialized world state at version ``version``."""

    version: int
    network: Network | None
    permits: dict[str, Permit] = field(default_factory=dict)
    closures: dict[str, Closure] = field(default_factory=dict)
    reservations: dict[str, Reservation] = field(default_factory=dict)
    site_works: dict[str, "SiteWork"] = field(default_factory=dict)
    # -- finance -----------------------------------------------------------
    #: one-time per-edge daily rate (same positive integer for every road)
    daily_rate: int | None = None
    #: array of the version that configured the rate (chronological ties)
    daily_rate_seq: int = 0
    funds: dict[str, "Fund"] = field(default_factory=dict)
    vouchers: dict[str, "Voucher"] = field(default_factory=dict)
    bills: dict[str, "Bill"] = field(default_factory=dict)
    # effective time of the last event included in this snapshot
    anchor: datetime | None = None

    # -- state queries -----------------------------------------------------

    def approved_permits(self) -> list[Permit]:
        return [p for p in self.permits.values() if p.status == "approved"]

    def confirmed_reservations(self) -> list[Reservation]:
        return [r for r in self.reservations.values() if r.status == "confirmed"]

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

    def site_windows(
        self,
        horizon_end: datetime | None = None,
        overdue_as_of: datetime | None = None,
    ) -> dict[str, list[Window]]:
        """Physical site-occupation windows.

        A still-active registration is bounded by its promised return deadline.
        When ``overdue_as_of`` is supplied, deadlines reached at that judgment
        instant are treated as open-ended even if the lazy overdue event has
        not yet been replayed in this particular snapshot/version.
        """
        out: dict[str, list[Window]] = {}
        for site in self.site_works.values():
            end = site.window_end()
            if (
                site.returned_at is None
                and site.overdue_at is None
                and overdue_as_of is not None
                and site.due_at <= overdue_as_of
            ):
                end = OPEN_END
            window = Window(site.started_at, end)
            if horizon_end is not None:
                clipped = window.clip(window.start, horizon_end)
                if clipped is None:
                    continue
                window = clipped
            out.setdefault(site.edge_id, []).append(window)
        return out


# ---------------------------------------------------------------------------
# Finance: prepaid guarantee funds, subsidy grants, settlement bills
# ---------------------------------------------------------------------------

CASH = "cash"
SUBSIDY = "subsidy"

#: A "unit" is one (permit, road segment, UTC day) triple and costs exactly one
#: day at the configured rate, no matter how many windows or minutes fall in
#: that day.
UNIT_DAYS = 1


@dataclass
class Fund:
    """A prepaid cash top-up or a purpose-restricted grant of subsidy.

    ``cash`` funds may cover anything. ``subsidy`` funds may only cover a
    configured subset of road segments (empty set means every road) and a UTC
    day range inclusive of both ends; they are never refundable.
    """

    fund_id: str
    applicant: str
    kind: str  # cash | subsidy
    amount: int
    registered_version: int
    #: subsidy only: covered edges (empty == any edge)
    edges: frozenset[str] = frozenset()
    #: subsidy only: inclusive UTC day bounds
    coverage_start_day: date | None = None
    coverage_end_day: date | None = None
    #: subsidy only: the voucher that granted it
    voucher_id: str | None = None
    #: bill id -> amount actually charged to this fund
    charged: dict[str, int] = field(default_factory=dict)
    #: total cash drawn back out of this fund by refund vouchers
    refunded: int = 0

    @property
    def used(self) -> int:
        return sum(self.charged.values())


@dataclass
class Voucher:
    """A financial voucher: deposit, subsidy grant, or cash refund.

    Vouchers are the one and only way money enters or leaves the books. A
    retried voucher with identical content is a no-op; reusing a voucher
    number with different content is rejected.
    """

    voucher_id: str
    kind: str  # deposit | subsidy | refund
    applicant: str
    amount: int
    payload: dict
    created_version: int


@dataclass
class BillLine:
    """One settled billing unit: (permit, road segment, UTC day)."""

    permit_id: str
    edge_id: str
    day: date
    rate: int
    charges: list[dict] = field(default_factory=list)  # [{fund_id, amount}]


@dataclass
class Bill:
    """An immutable settlement of one applicant through one UTC day (inclusive)."""

    bill_id: str
    applicant: str
    through_day: date
    created_version: int
    lines: list[BillLine] = field(default_factory=list)
    total_charged: int = 0
    total_subsidy: int = 0
    total_cash: int = 0
    #: [{fund_id, fund_kind, amount, registered_version}]
    sources: list[dict] = field(default_factory=list)
