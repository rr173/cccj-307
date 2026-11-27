"""Policy engine: reachability, application evaluation, coordination and trips.

Everything here is a pure function over a :class:`~app.models.Snapshot`,
so the same code computes the current view and any historical version.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .models import (
    CASH,
    SUBSIDY,
    UNIT_DAYS,
    OPEN_END,
    Fund,
    Network,
    Reservation,
    SiteWork,
    Snapshot,
    Window,
)
from .timeutil import ensure_aware, to_iso


@dataclass(frozen=True)
class BlockedEntry:
    zone_id: str
    entry: str
    exits: tuple[str, ...]


@dataclass
class Violation:
    start: datetime
    end: datetime
    blocked: list[BlockedEntry] = field(default_factory=list)


@dataclass
class Evaluation:
    feasible: bool
    window_start: datetime
    window_end: datetime
    violations: list[Violation]


@dataclass
class CoordinationRecord:
    start: datetime
    end: datetime | None  # None => open-ended (extends beyond every known horizon)
    zone_id: str
    entry: str
    exits: tuple[str, ...]
    cause: str  # "needs_coordination" | "unavoidable"
    blocking_closures: list[str] = field(default_factory=list)
    blocking_sites: list[str] = field(default_factory=list)
    blocking_permits: list[str] = field(default_factory=list)
    # for needs_coordination: permits whose full removal restores this entry
    restoring_permits: list[str] = field(default_factory=list)


@dataclass
class CoordinationReport:
    anchor: datetime
    horizon_end: datetime | None
    permits: dict[str, list[CoordinationRecord]]
    unavoidable: list[CoordinationRecord]
    # blocked only by construction (closures alone are survivable), yet no
    # single permit's full removal restores the entry: joint action required
    joint: list[CoordinationRecord]


# ---------------------------------------------------------------------------
# Reachability
# ---------------------------------------------------------------------------


def blocked_entries(network: Network, blocked_edges: frozenset[str]) -> list[BlockedEntry]:
    """Entries that cannot reach ANY of their zone's accepted exits."""
    adj = network.successors(blocked_edges)
    result: list[BlockedEntry] = []
    for zone in network.zones.values():
        for entry in sorted(zone.entries):
            if entry not in network.nodes:
                result.append(
                    BlockedEntry(zone.zone_id, entry, tuple(sorted(zone.exits)))
                )
                continue
            seen = {entry}
            stack = [entry]
            while stack:
                node = stack.pop()
                for nxt in adj.get(node, ()):
                    if nxt not in seen:
                        seen.add(nxt)
                        stack.append(nxt)
            if not (seen & zone.exits):
                result.append(
                    BlockedEntry(zone.zone_id, entry, tuple(sorted(zone.exits)))
                )
    return result


# ---------------------------------------------------------------------------
# Time slicing
# ---------------------------------------------------------------------------


def atomic_intervals(boundaries: list[datetime], horizon_end: datetime) -> list[Window]:
    """Split the range ending at ``horizon_end`` at every boundary.

    Returns half-open ``[p_i, p_{i+1})`` windows covering
    ``[min(boundaries), horizon_end)``.
    """
    points = sorted({ensure_aware(b) for b in boundaries if b < horizon_end})
    cuts = points + [horizon_end]
    if len(cuts) < 2:
        return []
    out: list[Window] = []
    prev = cuts[0]
    for p in cuts[1:]:
        if p > prev:
            out.append(Window(prev, p))
        prev = p
    return out


def merge_records(records: list[CoordinationRecord]) -> list[CoordinationRecord]:
    """Merge adjacent records with identical zone/entry/cause/context."""
    keyed: dict[tuple, list[CoordinationRecord]] = {}
    for r in records:
        key = (
            r.zone_id,
            r.entry,
            r.cause,
            tuple(r.blocking_closures),
            tuple(r.blocking_sites),
            tuple(r.blocking_permits),
            tuple(r.restoring_permits),
            tuple(r.exits),
        )
        keyed.setdefault(key, []).append(r)

    merged: list[CoordinationRecord] = []
    for key, group in keyed.items():
        group.sort(key=lambda r: r.start)
        cur = group[0]
        for r in group[1:]:
            if r.start == cur.end and (r.end is None) == (cur.end is None):
                cur = CoordinationRecord(
                    start=cur.start,
                    end=r.end,
                    zone_id=cur.zone_id,
                    entry=cur.entry,
                    exits=cur.exits,
                    cause=cur.cause,
                    blocking_closures=cur.blocking_closures,
                    blocking_sites=cur.blocking_sites,
                    blocking_permits=cur.blocking_permits,
                    restoring_permits=cur.restoring_permits,
                )
            else:
                merged.append(cur)
                cur = r
        merged.append(cur)
    merged.sort(key=lambda r: (r.start, r.zone_id, r.entry, r.cause))
    return merged


def _flatten(windows_by_edge: dict[str, list[Window]]) -> list[Window]:
    return [w for ws in windows_by_edge.values() for w in ws]


def _edges_active_at(
    windows_by_edge: dict[str, list[Window]], t: datetime
) -> frozenset[str]:
    active: set[str] = set()
    for edge_id, windows in windows_by_edge.items():
        if any(w.start <= t < w.end for w in windows):
            active.add(edge_id)
    return frozenset(active)


def _site_contains(site: "SiteWork", t: datetime, anchor: datetime) -> bool:
    """Whether a site registration physically occupies its edge at ``t``."""
    if site.started_at > t:
        return False
    if site.returned_at is not None:
        return t < site.returned_at
    if site.overdue_at is not None:
        return True
    if site.due_at <= anchor:
        # Version-aware projection: no return is known and the deadline has
        # already been reached at the report anchor.
        return True
    return t < site.due_at


# ---------------------------------------------------------------------------
# Application evaluation (approval rule)
# ---------------------------------------------------------------------------


def evaluate_application(
    snapshot: Snapshot,
    candidate_occupations: dict[str, list[Window]],
) -> Evaluation:
    """Check the approval condition over the whole requested window.

    For every atomic interval inside the request span, all approved
    occupations, active emergency closures and this request's occupations
    are applied; every zone entry must still reach one accepted exit.
    """
    if snapshot.network is None:
        raise ValueError("no network defined")

    candidate_windows = _flatten(candidate_occupations)
    if not candidate_windows:
        raise ValueError("application contains no occupations")

    win_start = min(w.start for w in candidate_windows)
    win_end = max(w.end for w in candidate_windows)

    boundaries = {win_start, win_end}
    relevant_approved: dict[str, list[Window]] = {}
    for p in snapshot.approved_permits():
        for edge_id, windows in p.active_windows().items():
            kept = [w.clip(win_start, win_end) for w in windows]
            kept = [w for w in kept if w is not None]
            if kept:
                relevant_approved.setdefault(edge_id, []).extend(kept)
                for w in kept:
                    boundaries.add(w.start)
                    boundaries.add(w.end)

    relevant_closures: dict[str, list[Window]] = {}
    for c in snapshot.closures.values():
        c_start = c.start
        c_end = c.end if c.end is not None else win_end
        if c_start >= win_end or c_end <= win_start:
            continue
        w = Window(c_start, c_end).clip(win_start, win_end)
        if w is not None:
            relevant_closures.setdefault(c.edge_id, []).append(w)
            boundaries.add(w.start)
            boundaries.add(w.end)

    relevant_sites: dict[str, list[Window]] = {}
    for edge_id, windows in snapshot.site_windows().items():
        for source_window in windows:
            w = source_window.clip(win_start, win_end)
            if w is not None:
                relevant_sites.setdefault(edge_id, []).append(w)
                boundaries.add(w.start)
                boundaries.add(w.end)

    for w in candidate_windows:
        boundaries.add(w.start)
        boundaries.add(w.end)

    intervals = atomic_intervals(list(boundaries), win_end)
    violations: list[Violation] = []
    for iv in intervals:
        t = iv.start
        blocked = (
            _edges_active_at(relevant_approved, t)
            | _edges_active_at(relevant_closures, t)
            | _edges_active_at(relevant_sites, t)
            | _edges_active_at(candidate_occupations, t)
        )
        bad = blocked_entries(snapshot.network, blocked)
        if bad:
            violations.append(Violation(iv.start, iv.end, bad))

    return Evaluation(
        feasible=not violations,
        window_start=win_start,
        window_end=win_end,
        violations=violations,
    )


# ---------------------------------------------------------------------------
# Coordination after emergency closures
# ---------------------------------------------------------------------------


def _future_horizon(
    snapshot: Snapshot, anchor: datetime
) -> tuple[datetime | None, datetime | None, dict[str, list[Window]], bool]:
    """Return ``(horizon_end, open_end, closure_windows, open_only)``.

    ``horizon_end`` bounds every known finite future occupation/closure.
    ``open_end`` is set when an emergency closure is still open at the
    snapshot: its effect continues past ``horizon_end`` as an open-ended
    interval. ``open_only`` means there is no finite future work at all,
    only one or more still-open closures.
    """
    ends: list[datetime] = []
    for p in snapshot.approved_permits():
        for w in _flatten(p.active_windows(anchor)):
            if w.end > anchor:
                ends.append(w.end)
    for c in snapshot.closures.values():
        if c.end is not None and c.end > anchor:
            ends.append(c.end)
    for site in snapshot.site_works.values():
        if site.returned_at is not None:
            if site.returned_at > anchor:
                ends.append(site.returned_at)
        elif site.overdue_at is not None and site.overdue_at > anchor:
            ends.append(site.overdue_at)
        elif site.overdue_at is None and site.due_at > anchor:
            ends.append(site.due_at)

    open_closures = [
        c for c in snapshot.closures.values()
        if c.end is None and c.start <= anchor
    ]
    open_sites = [
        s for s in snapshot.site_works.values()
        if s.returned_at is None
        and s.started_at <= anchor
        and (s.overdue_at is not None and s.overdue_at <= anchor
             or s.overdue_at is None and s.due_at <= anchor)
    ]

    if not ends:
        return None, None, {}, bool(open_closures or open_sites)

    horizon = max(ends)
    open_end = horizon if (open_closures or open_sites) else None
    closures = snapshot.closure_windows(horizon)
    future_closures: dict[str, list[Window]] = {}
    for edge_id, windows in closures.items():
        kept = [w.clip(anchor, horizon) for w in windows]
        kept = [w for w in kept if w is not None]
        if kept:
            future_closures[edge_id] = kept
    return horizon, open_end, future_closures, bool(open_closures or open_sites)


def coordination_report(snapshot: Snapshot, anchor: datetime) -> CoordinationReport:
    """Classify the un-ended portion of every approved permit.

    For each future atomic interval and each entry:
      * closure-only blocked  -> entry is blocked even with all construction
        occupations removed ("unavoidable" while the emergency closure stands)
      * blocked only when a permit's full occupation set is present, and
        restored by removing that whole permit -> "needs_coordination"
    Removing a permit is never an automatic withdrawal.
    """
    anchor = ensure_aware(anchor)
    if snapshot.network is None:
        raise ValueError("no network defined")

    horizon, open_end, closure_windows, open_only = _future_horizon(snapshot, anchor)
    if horizon is None:
        if not open_only:
            return CoordinationReport(
                anchor=anchor, horizon_end=None, permits={}, unavoidable=[], joint=[]
            )
        # No finite future work, but an emergency closure or un-cleared site
        # stands: every entry it blocks is unavoidable open-endedly.
        active_closure_edges = frozenset(
            c.edge_id
            for c in snapshot.closures.values()
            if c.end is None and c.start <= anchor
        )
        active_site_edges = frozenset(
            s.edge_id
            for s in snapshot.site_works.values()
            if s.returned_at is None
            and s.started_at <= anchor
            and (
                s.overdue_at is not None and s.overdue_at <= anchor
                or s.overdue_at is None and s.due_at <= anchor
            )
        )
        active_open = active_closure_edges | active_site_edges

        def _site_ids_for_blocked_set() -> list[str]:
            return sorted(
                s.registration_id
                for s in snapshot.site_works.values()
                if s.edge_id in active_site_edges and s.returned_at is None
            )

        unavoidable = [
            CoordinationRecord(
                start=anchor,
                end=None,
                zone_id=b.zone_id,
                entry=b.entry,
                exits=b.exits,
                cause="unavoidable",
                blocking_closures=sorted(
                    c.closure_id
                    for c in snapshot.closures.values()
                    if c.edge_id in active_closure_edges
                    and c.end is None
                    and c.start <= anchor
                ),
                blocking_sites=_site_ids_for_blocked_set(),
            )
            for b in blocked_entries(snapshot.network, active_open)
        ]
        return CoordinationReport(
            anchor=anchor,
            horizon_end=None,
            permits={},
            unavoidable=merge_records(unavoidable),
            joint=[],
        )

    approved = snapshot.approved_permits()
    # future clipped occupations per permit
    permit_occupations: dict[str, dict[str, list[Window]]] = {}
    boundaries = {anchor, horizon}
    for p in approved:
        occ = p.active_windows(anchor)
        clipped: dict[str, list[Window]] = {}
        for edge_id, windows in occ.items():
            kept = [w.clip(anchor, horizon) for w in windows]
            kept = [w for w in kept if w is not None]
            if kept:
                clipped[edge_id] = kept
                for w in kept:
                    boundaries.add(w.start)
                    boundaries.add(w.end)
        if clipped:
            permit_occupations[p.permit_id] = clipped

    site_windows: dict[str, list[Window]] = {}
    for edge_id, windows in snapshot.site_windows(horizon, overdue_as_of=anchor).items():
        kept = [w.clip(anchor, horizon) for w in windows]
        kept = [w for w in kept if w is not None]
        if kept:
            site_windows[edge_id] = kept

    for windows in closure_windows.values():
        for w in windows:
            boundaries.add(w.start)
            boundaries.add(w.end)
    for windows in site_windows.values():
        for w in windows:
            boundaries.add(w.start)
            boundaries.add(w.end)

    intervals = atomic_intervals(list(boundaries), horizon)

    def _end(iv: Window, edges: frozenset[str]) -> datetime | None:
        # The last finite interval runs into an open emergency closure whose
        # end is not known: represent it as an open-ended record.
        if iv.end == horizon and open_end is not None and edges:
            return None
        return iv.end

    records: dict[str, list[CoordinationRecord]] = {p.permit_id: [] for p in approved}
    unavoidable: list[CoordinationRecord] = []
    joint: list[CoordinationRecord] = []

    for iv in intervals:
        t = iv.start
        closure_edges = _edges_active_at(closure_windows, t)
        site_edges = _edges_active_at(site_windows, t)
        baseline_edges = closure_edges | site_edges
        per_permit_edges: dict[str, frozenset[str]] = {
            pid: _edges_active_at(occ, t) for pid, occ in permit_occupations.items()
        }
        all_permit_edges = frozenset().union(*per_permit_edges.values()) if per_permit_edges else frozenset()

        baseline_blocked = {
            (b.zone_id, b.entry): b
            for b in blocked_entries(snapshot.network, baseline_edges)
        }
        full_blocked = {
            (b.zone_id, b.entry): b
            for b in blocked_entries(snapshot.network, baseline_edges | all_permit_edges)
        }

        active_closures_at_t = sorted(
            c.closure_id
            for c in snapshot.closures.values()
            if c.edge_id in closure_edges and c.start <= t < (c.end or horizon)
        )
        active_sites_at_t = sorted(
            s.registration_id
            for s in snapshot.site_works.values()
            if _site_contains(s, t, anchor)
        )

        # 1) unavoidable: blocked even after removing every construction occupation
        for key, b in baseline_blocked.items():
            unavoidable.append(
                CoordinationRecord(
                    start=iv.start,
                    end=_end(iv, baseline_edges),
                    zone_id=b.zone_id,
                    entry=b.entry,
                    exits=b.exits,
                    cause="unavoidable",
                    blocking_closures=active_closures_at_t,
                    blocking_sites=active_sites_at_t,
                )
            )

        # 2) needs_coordination: blocked in full state, not in baseline,
        #    and removing THIS permit's whole occupation restores the entry.
        #    If no single permit suffices, the entry goes to "joint" instead.
        active_permit_ids = sorted(pid for pid, edges in per_permit_edges.items() if edges)
        for key, b in full_blocked.items():
            if key in baseline_blocked:
                continue
            zone_id, entry = key
            restored_by_any_single = False
            for p in approved:
                own = per_permit_edges.get(p.permit_id, frozenset())
                if not own:
                    continue
                others = frozenset(
                    e for pid, edges in per_permit_edges.items() if pid != p.permit_id for e in edges
                )
                without_p = blocked_entries(
                    snapshot.network, baseline_edges | others
                )
                still_blocked = any(x.zone_id == zone_id and x.entry == entry for x in without_p)
                if still_blocked:
                    continue
                restored_by_any_single = True
                records[p.permit_id].append(
                    CoordinationRecord(
                        start=iv.start,
                        end=_end(iv, baseline_edges),
                        zone_id=zone_id,
                        entry=entry,
                        exits=b.exits,
                        cause="needs_coordination",
                        blocking_closures=active_closures_at_t,
                        blocking_sites=active_sites_at_t,
                        blocking_permits=active_permit_ids,
                        restoring_permits=[p.permit_id],
                    )
                )
            if not restored_by_any_single:
                # Construction is responsible (baseline is fine), but only
                # joint removal of several permits can restore the entry.
                joint.append(
                    CoordinationRecord(
                        start=iv.start,
                        end=_end(iv, baseline_edges),
                        zone_id=zone_id,
                        entry=entry,
                        exits=b.exits,
                        cause="joint_action_required",
                        blocking_closures=active_closures_at_t,
                        blocking_sites=active_sites_at_t,
                        blocking_permits=active_permit_ids,
                        restoring_permits=active_permit_ids,
                    )
                )

    merged_permits = {pid: merge_records(rs) for pid, rs in records.items()}
    merged_permits = {pid: rs for pid, rs in merged_permits.items() if rs}
    return CoordinationReport(
        anchor=anchor,
        horizon_end=horizon,
        permits=merged_permits,
        unavoidable=merge_records(unavoidable),
        joint=merge_records(joint),
    )


# ---------------------------------------------------------------------------
# Rescue-vehicle travel reservations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Leg:
    edge_id: str
    from_node: str
    to_node: str
    enter_at: datetime
    exit_at: datetime

    @property
    def window(self) -> Window:
        return Window(self.enter_at, self.exit_at)


@dataclass
class Itinerary:
    feasible: bool
    origin: str
    destination: str
    not_before: datetime
    latest_arrival: datetime
    legs: list[Leg] = field(default_factory=list)
    reason: str | None = None

    @property
    def departure_at(self) -> datetime | None:
        return self.legs[0].enter_at if self.legs else None

    @property
    def arrival_at(self) -> datetime | None:
        return self.legs[-1].exit_at if self.legs else None


@dataclass(frozen=True)
class ReservationConflict:
    reservation_id: str
    vehicle_id: str
    edge_id: str
    start: datetime
    end: datetime


def ceil_minute(dt: datetime) -> datetime:
    """Round ``dt`` up to the next whole minute (seconds zeroed)."""
    dt = ensure_aware(dt)
    if dt.second or dt.microsecond:
        return dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return dt


def _merge_windows(windows: list[Window]) -> list[Window]:
    if not windows:
        return []
    ordered = sorted(windows, key=lambda w: (w.start, w.end))
    merged = [ordered[0]]
    for w in ordered[1:]:
        cur = merged[-1]
        if w.start <= cur.end:
            if w.end > cur.end:
                merged[-1] = Window(cur.start, w.end)
        else:
            merged.append(w)
    return merged


def earliest_free_entry(
    ready: datetime, duration: timedelta, blocked: list[Window]
) -> datetime | None:
    """Earliest whole-minute entry ``t >= ready`` with ``[t, t+duration)`` free."""
    t = ceil_minute(ready)
    for w in _merge_windows(blocked):
        if w.end <= t:
            continue
        if w.start >= t + duration:
            break
        # half-open overlap: w.start < t+duration and t < w.end
        t = ceil_minute(w.end)
    return t


def travel_blockers(
    snapshot: Snapshot,
    exclude_vehicle: str | None = None,
    as_of: datetime | None = None,
) -> dict[str, list[Window]]:
    """Everything a new rescue trip must avoid on each edge."""
    out: dict[str, list[Window]] = {}

    for edge_id, windows in snapshot.permit_windows(OPEN_END).items():
        out.setdefault(edge_id, []).extend(windows)

    for edge_id, windows in snapshot.site_windows(OPEN_END, overdue_as_of=as_of).items():
        out.setdefault(edge_id, []).extend(windows)

    for closure in snapshot.closures.values():
        end = closure.end if closure.end is not None else OPEN_END
        if closure.start < end:
            out.setdefault(closure.edge_id, []).append(Window(closure.start, end))

    for reservation in snapshot.reservations.values():
        if exclude_vehicle is not None and reservation.vehicle_id == exclude_vehicle:
            continue
        for leg in reservation.legs:
            out.setdefault(leg.edge_id, []).append(leg.window)
    return out


def plan_itinerary(
    network: Network,
    origin: str,
    destination: str,
    not_before: datetime,
    latest_arrival: datetime,
    blocked_by_edge: dict[str, list[Window]],
) -> Itinerary:
    """Earliest-arrival itinerary over reservable edges.

    Time-dependent Dijkstra: waiting at nodes is free, every leg enters on a
    whole minute and occupies ``[enter, exit)`` with no overlap against the
    caller-supplied blockers. Because waiting is allowed, the earliest arrival
    at a node dominates every later one, so one label per node suffices.
    """
    not_before = ceil_minute(not_before)
    latest_arrival = ensure_aware(latest_arrival)
    result = Itinerary(
        feasible=False,
        origin=origin,
        destination=destination,
        not_before=not_before,
        latest_arrival=latest_arrival,
    )
    if origin not in network.nodes or destination not in network.nodes:
        result.reason = "origin or destination is not part of the network"
        return result
    if origin == destination:
        result.reason = "origin and destination must differ"
        return result
    if not network.reservable:
        result.reason = "network has no reservation travel times configured"
        return result
    if not_before > latest_arrival:
        result.reason = "no feasible itinerary within the requested time limit"
        return result

    outgoing: dict[str, list[str]] = {}
    for edge_id in sorted(network.reserve_edges):
        u, _v = network.edges[edge_id]
        outgoing.setdefault(u, []).append(edge_id)

    best: dict[str, datetime] = {origin: not_before}
    prev: dict[str, tuple[str, str, datetime]] = {}
    finalized: set[str] = set()
    heap: list[tuple[datetime, int, str]] = [(not_before, 0, origin)]
    counter = 1

    while heap:
        arrival, _seq, node = heapq.heappop(heap)
        if node in finalized:
            continue
        finalized.add(node)
        if node == destination:
            break
        for edge_id in outgoing.get(node, []):
            v = network.edges[edge_id][1]
            if v in finalized:
                continue
            duration = network.travel_time(edge_id)
            if duration is None:
                continue
            entry = earliest_free_entry(arrival, duration, blocked_by_edge.get(edge_id, []))
            assert entry is not None
            exit_at = entry + duration
            if exit_at > latest_arrival:
                continue
            if v not in best or exit_at < best[v]:
                best[v] = exit_at
                prev[v] = (node, edge_id, entry)
                heapq.heappush(heap, (exit_at, counter, v))
                counter += 1

    if destination not in best or destination not in prev:
        result.reason = "no feasible itinerary within the requested time limit"
        return result

    legs: list[Leg] = []
    node = destination
    while node != origin:
        from_node, edge_id, enter_at = prev[node]
        duration = network.travel_time(edge_id)
        assert duration is not None
        u, v = network.edges[edge_id]
        legs.append(Leg(edge_id, u, v, enter_at, enter_at + duration))
        node = from_node
    legs.reverse()
    result.feasible = True
    result.legs = legs
    return result


def reservation_conflicts(
    snapshot: Snapshot,
    candidate_occupations: dict[str, list[Window]],
    processed_at: datetime,
) -> list[ReservationConflict]:
    """Overlaps between a new construction application and live trips.

    A reservation leg counts while the vehicle has not finished it yet
    (``exit_at > processed_at``). Released legs no longer exist on the
    reservation, so an interrupted trip only exposes the part still driven.
    """
    processed_at = ensure_aware(processed_at)
    raw: list[ReservationConflict] = []
    for reservation in snapshot.reservations.values():
        for leg in reservation.legs:
            if leg.exit_at <= processed_at:
                continue
            for window in candidate_occupations.get(leg.edge_id, []):
                start = max(window.start, leg.enter_at)
                end = min(window.end, leg.exit_at)
                if start < end:
                    raw.append(
                        ReservationConflict(
                            reservation_id=reservation.reservation_id,
                            vehicle_id=reservation.vehicle_id,
                            edge_id=leg.edge_id,
                            start=start,
                            end=end,
                        )
                    )
    raw.sort(key=lambda c: (c.reservation_id, c.edge_id, c.start, c.end))
    merged: list[ReservationConflict] = []
    for conflict in raw:
        if (
            merged
            and merged[-1].reservation_id == conflict.reservation_id
            and merged[-1].edge_id == conflict.edge_id
            and conflict.start <= merged[-1].end
        ):
            last = merged[-1]
            merged[-1] = ReservationConflict(
                last.reservation_id, last.vehicle_id, last.edge_id,
                last.start, max(last.end, conflict.end),
            )
        else:
            merged.append(conflict)
    return merged


def interruption_for_closure(
    reservation: Reservation,
    edge_id: str,
    closure_window: Window,
    processed_at: datetime,
) -> dict | None:
    """Compute which legs an emergency closure releases for one trip.

    Legs already entered at ``processed_at`` are kept. For the remaining legs,
    the first one that lies on the closed edge and intersects the closure's
    time window is cut, together with every later leg. The stop node is the
    head of the last kept leg, or the trip origin when even the first leg is
    cut (the vehicle can set off from the origin again).
    """
    if reservation.status != "confirmed":
        return None
    kept: list[Leg] = []
    cut_at = None
    for index, leg in enumerate(reservation.legs):
        if leg.enter_at <= processed_at:
            kept.append(leg)
            continue
        if leg.edge_id == edge_id and leg.window.overlaps(closure_window):
            cut_at = index
            break
        kept.append(leg)
    if cut_at is None:
        return None
    released = reservation.legs[cut_at:]
    if kept:
        stop_node = kept[-1].to_node
        stop_arrival = kept[-1].exit_at
    else:
        stop_node = reservation.origin
        stop_arrival = processed_at
    return {
        "reservation_id": reservation.reservation_id,
        "vehicle_id": reservation.vehicle_id,
        "destination": reservation.destination,
        "kept_legs": [leg_to_payload(leg) for leg in kept],
        "released_legs": [leg_to_payload(leg) for leg in released],
        "stop_node": stop_node,
        "stop_arrival": stop_arrival,
    }


def interruption_for_site_deadline(
    reservation: Reservation,
    site_by_edge: dict[str, "SiteWork"],
    deadline: datetime,
) -> dict | None:
    """Release future legs hit by an un-cleared site at its return deadline.

    Entry at exactly the deadline counts as not yet entered and is released.
    Legs entered strictly before the deadline are retained, including a leg
    whose exit is after the deadline. Confirmed trips and the retained prefix
    of already interrupted trips are both checked.
    """
    if reservation.status not in ("confirmed", "interrupted"):
        return None

    cut_at = None
    site = None
    for index, leg in enumerate(reservation.legs):
        if leg.edge_id in site_by_edge and leg.enter_at >= deadline:
            cut_at = index
            site = site_by_edge[leg.edge_id]
            break
    if cut_at is None or site is None:
        return None

    kept = reservation.legs[:cut_at]
    released = reservation.legs[cut_at:]
    if kept:
        stop_node = kept[-1].to_node
        stop_arrival = kept[-1].exit_at
    elif reservation.legs:
        # A renewed itinerary can start at a prior stop even though the
        # reservation's nominal origin remains the original origin.
        stop_node = reservation.legs[0].from_node
        # A first-leg cut becomes renewable at the promised return deadline.
        stop_arrival = deadline
    else:
        stop_node = reservation.origin
        stop_arrival = deadline
    return {
        "registration_id": site.registration_id,
        "site_id": site.registration_id,
        "permit_id": site.permit_id,
        "edge_id": site.edge_id,
        "reservation_id": reservation.reservation_id,
        "vehicle_id": reservation.vehicle_id,
        "destination": reservation.destination,
        "kept_legs": [leg_to_payload(leg) for leg in kept],
        "released_legs": [leg_to_payload(leg) for leg in released],
        "stop_node": stop_node,
        "stop_arrival": stop_arrival,
    }


def leg_to_payload(leg: Leg) -> dict:
    return {
        "edge_id": leg.edge_id,
        "from_node": leg.from_node,
        "to_node": leg.to_node,
        "enter_at": to_iso(leg.enter_at),
        "exit_at": to_iso(leg.exit_at),
    }






# ---------------------------------------------------------------------------
# Finance: billing units, coverage and settlement allocation
# ---------------------------------------------------------------------------

Unit = tuple[str, str, date]  # (permit_id, edge_id, UTC day)


def utc_day(dt: datetime) -> date:
    return ensure_aware(dt).astimezone(timezone.utc).date()


def day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def day_end(day: date) -> datetime:
    return day_start(day) + timedelta(days=1)


def occupied_days(windows: list[Window]) -> set[date]:
    """UTC days touched by half-open windows.

    ``[start, end)`` touches each UTC day whose half-open day interval
    intersects it. A window ending exactly at midnight does not touch the next
    day, and windows inside the same day collapse to a single day.
    """
    days: set[date] = set()
    for w in windows:
        if w.end <= w.start:
            continue
        first = utc_day(w.start)
        last = utc_day(w.end - timedelta(microseconds=1))
        cur = first
        while cur <= last:
            days.add(cur)
            cur += timedelta(days=1)
    return days


def unit_cost(snapshot: Snapshot) -> int:
    return (snapshot.daily_rate or 0) * UNIT_DAYS


def permit_units(permit) -> list[Unit]:
    """Billable units a permit would generate from its active occupations."""
    out: list[Unit] = []
    for edge_id, windows in permit.active_windows().items():
        for day in sorted(occupied_days(windows)):
            out.append((permit.permit_id, edge_id, day))
    return out


def settled_through(snapshot: Snapshot, applicant: str) -> date | None:
    """The latest UTC day already settled for ``applicant`` (the cut-off).

    Settlement is a water-mark: every day at or before it is closed and can
    never be billed again, so later approvals or withdrawals touching those
    days cannot change a settled result.
    """
    days = [b.through_day for b in snapshot.bills.values() if b.applicant == applicant]
    return max(days) if days else None


def due_units(
    snapshot: Snapshot,
    applicant: str | None = None,
    through_day: date | None = None,
    extra: list[Unit] | None = None,
) -> list[Unit]:
    """Unsettled billable units; ``through_day`` is inclusive.

    A unit is one ``(permit_id, edge_id, UTC day)``. It is billable when the
    permit was approved at or after finance was enabled, the day is not yet
    settled, and the permit's active (post-withdrawal) occupation touches that
    day. ``extra`` adds candidate units (e.g. a permit awaiting approval).

    When an applicant is given, days at or before that applicant's settlement
    cut-off are excluded entirely: settling closes a day for good.
    """
    if snapshot.daily_rate is None:
        return []
    rate_seq = snapshot.daily_rate_seq
    cutoff = settled_through(snapshot, applicant) if applicant is not None else None
    units: set[Unit] = set()

    def closed(day: date) -> bool:
        return cutoff is not None and day <= cutoff

    for permit in snapshot.permits.values():
        # Approved permits bill their full active occupation. Withdrawn permits
        # keep billing the portion that already happened: ``active_windows``
        # clips at the withdrawal instant, so future spans drop out while
        # occurred spans remain chargeable ("already-incurred costs still post").
        if permit.status not in ("approved", "withdrawn"):
            continue
        if permit.decided_version is None or permit.decided_version < rate_seq:
            continue
        if applicant is not None and permit.applicant != applicant:
            continue
        for unit in permit_units(permit):
            if through_day is not None and unit[2] > through_day:
                continue
            if closed(unit[2]):
                continue
            if unit[2] in permit.processed_days.get(unit[1], set()):
                continue
            units.add(unit)
    if extra:
        for unit in extra:
            if through_day is not None and unit[2] > through_day:
                continue
            if closed(unit[2]):
                continue
            permit = snapshot.permits.get(unit[0])
            if permit is not None:
                # ``extra`` units are candidate charges (e.g. a permit awaiting
                # approval); keep the applicant scope consistent with the pool.
                if applicant is not None and permit.applicant != applicant:
                    continue
                if unit[2] in permit.processed_days.get(unit[1], set()):
                    continue
            units.add(unit)
    return sorted(units)


def fund_applicable(fund: Fund, edge_id: str, day: date) -> bool:
    """Whether a fund may pay for a unit; cash covers everything."""
    if fund.kind == CASH:
        return True
    if fund.edges and edge_id not in fund.edges:
        return False
    if (
        fund.coverage_start_day is None
        or fund.coverage_end_day is None
        or day < fund.coverage_start_day
        or day > fund.coverage_end_day
    ):
        return False
    return True


def fund_remaining(fund: Fund) -> int:
    """Spendable amount left: granted minus billed charges minus refunds."""
    return max(0, fund.amount - fund.used - fund.refunded)


def applicant_funds(snapshot: Snapshot, applicant: str) -> list[Fund]:
    """Funds in registration order (the order subsidy is consumed in)."""
    return sorted(
        (f for f in snapshot.funds.values() if f.applicant == applicant),
        key=lambda f: (f.registered_version, f.fund_id),
    )


class _MinCostFlow:
    """Successive-shortest-path min-cost flow (SPFA); integer caps and costs.

    Handles negative edge costs; the initial graph is a DAG so there are no
    negative cycles, and augmenting along shortest paths preserves that.
    """

    def __init__(self, n: int):
        self.n = n
        self.graph: list[list[list[int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, cost: int) -> int:
        self.graph[u].append([v, cap, cost, len(self.graph[v])])
        self.graph[v].append([u, 0, -cost, len(self.graph[u]) - 1])
        return len(self.graph[u]) - 1

    def send(self, source: int, sink: int) -> tuple[int, int]:
        from collections import deque

        total_flow = 0
        total_cost = 0
        while True:
            dist: dict[int, int] = {source: 0}
            in_q = {source: True}
            prev_node: dict[int, int] = {}
            prev_edge: dict[int, int] = {}
            q = deque([source])
            while q:
                u = q.popleft()
                in_q[u] = False
                du = dist[u]
                for i, (v, cap, cost, _rev) in enumerate(self.graph[u]):
                    if cap <= 0:
                        continue
                    nd = du + cost
                    if v not in dist or nd < dist[v]:
                        dist[v] = nd
                        prev_node[v] = u
                        prev_edge[v] = i
                        if not in_q.get(v):
                            q.append(v)
                            in_q[v] = True
            if sink not in dist:
                return total_flow, total_cost
            add = None
            v = sink
            while v != source:
                u = prev_node[v]
                cap = self.graph[u][prev_edge[v]][1]
                add = cap if add is None else min(add, cap)
                v = u
            assert add is not None and add > 0
            v = sink
            while v != source:
                u = prev_node[v]
                e = self.graph[u][prev_edge[v]]
                e[1] -= add
                self.graph[v][e[3]][1] += add
                v = u
            total_flow += add
            total_cost += add * dist[sink]


def _pool_network(
    snapshot: Snapshot,
    applicant: str,
    units: list[Unit],
    subsidy_cost,
    cash_cost,
):
    """source -> funds -> units -> sink; returns layout handles."""
    rate = unit_cost(snapshot)
    funds = applicant_funds(snapshot, applicant)
    src = 0
    fund_base = 1
    unit_base = fund_base + len(funds)
    sink = unit_base + len(units)
    net = _MinCostFlow(sink + 1)
    for i, f in enumerate(funds):
        rem = fund_remaining(f)
        if rem > 0:
            net.add_edge(src, fund_base + i, rem, 0)
    fund_edges: dict[tuple[int, int], int] = {}
    for i, f in enumerate(funds):
        if fund_remaining(f) <= 0:
            continue
        cost = subsidy_cost(i) if f.kind == SUBSIDY else cash_cost(i)
        for j, (_p, edge_id, day) in enumerate(units):
            if fund_applicable(f, edge_id, day):
                fund_edges[(i, j)] = net.add_edge(
                    fund_base + i, unit_base + j, rate, cost
                )
    for j in range(len(units)):
        net.add_edge(unit_base + j, sink, rate, 0)
    return net, src, sink, fund_edges, funds, fund_base, unit_base


def _read_allocations(
    snapshot: Snapshot,
    units: list[Unit],
    net: _MinCostFlow,
    fund_edges: dict[tuple[int, int], int],
    funds: list[Fund],
    fund_base: int,
    unit_base: int,
) -> tuple[bool, dict[Unit, list[tuple[str, int]]]]:
    rate = unit_cost(snapshot)
    alloc: dict[Unit, list[tuple[str, int]]] = {u: [] for u in units}
    complete = True
    for j, unit in enumerate(units):
        total = 0
        for i, f in enumerate(funds):
            key = (i, j)
            if key not in fund_edges:
                continue
            e = net.graph[fund_base + i][fund_edges[key]]
            used = net.graph[unit_base + j][e[3]][1]
            if used > 0:
                alloc[unit].append((f.fund_id, used))
                total += used
        if total < rate:
            complete = False
    return complete, alloc


def coverage_feasible(
    snapshot: Snapshot,
    applicant: str,
    extra_units: list[Unit] | None = None,
) -> tuple[bool, list[Unit]]:
    """Whether remaining funds cover every due unit (plus ``extra_units``)."""
    if snapshot.daily_rate is None:
        return True, []
    units = due_units(snapshot, applicant, extra=extra_units)
    if not units:
        return True, []
    net, src, sink, _fe, _funds, _fb, _ub = _pool_network(
        snapshot, applicant, units, lambda _i: 0, lambda _i: 0
    )
    flow, _cost = net.send(src, sink)
    return flow >= unit_cost(snapshot) * len(units), units


def billable_units(
    snapshot: Snapshot,
    applicant: str,
    through_day: date,
) -> list[Unit]:
    """Unsettled units for one applicant whose UTC day is <= ``through_day``."""
    return due_units(snapshot, applicant, through_day=through_day)


def min_cash_needed(
    snapshot: Snapshot,
    applicant: str,
    units: list[Unit],
) -> tuple[bool, int]:
    """Minimum unrestricted cash needed to cover ``units`` with the pool.

    Min-cost max-flow: subsidy edges cost 0, cash edges cost 1 per money unit,
    so the minimum full-cover cost equals the cash that cannot be replaced by
    subsidy. ``(False, 0)`` when the pool cannot cover the units at all.
    """
    if snapshot.daily_rate is None or not units:
        return True, 0
    net, src, sink, _fe, _funds, _fb, _ub = _pool_network(
        snapshot, applicant, units, lambda _i: 0, lambda _i: 1
    )
    flow, cost = net.send(src, sink)
    rate = unit_cost(snapshot)
    if flow < rate * len(units):
        return False, 0
    return True, cost


def settle_allocations(
    snapshot: Snapshot,
    applicant: str,
    bill_units: list[Unit],
    future_units: list[Unit],
) -> tuple[bool, dict[Unit, list[tuple[str, int]]]]:
    """Assign this bill's units to funds while keeping future units coverable.

    The whole pool (bill + future units) must be fully coverable, so settling
    never strips the guarantee from unbilled charges. Within that constraint:
      1. maximise subsidy dollars charged to *this bill*;
      2. on equal totals, prefer earlier-registered subsidy;
      3. cash fills only what subsidy cannot.

    Min-cost max-flow: a subsidy edge into a bill unit carries a large negative
    reward (earlier funds marginally cheaper), every other edge is free. The
    max-flow requirement enforces future coverage; the reward then pulls as
    much subsidy as possible onto the bill.
    """
    rate = unit_cost(snapshot)
    if snapshot.daily_rate is None:
        return True, {u: [] for u in bill_units}
    all_units = bill_units + future_units
    if not all_units:
        return True, {}
    funds = applicant_funds(snapshot, applicant)
    n_bill = len(bill_units)
    src = 0
    fund_base = 1
    bill_base = fund_base + len(funds)
    future_base = bill_base + n_bill
    sink = future_base + len(future_units)
    net = _MinCostFlow(sink + 1)

    BIG = 10**9
    for i, f in enumerate(funds):
        rem = fund_remaining(f)
        if rem > 0:
            net.add_edge(src, fund_base + i, rem, 0)

    bill_edges: dict[tuple[int, int], int] = {}
    for i, f in enumerate(funds):
        if fund_remaining(f) <= 0:
            continue
        for j, (_p, edge_id, day) in enumerate(bill_units):
            if not fund_applicable(f, edge_id, day):
                continue
            cost = (-BIG + i) if f.kind == SUBSIDY else 0
            bill_edges[(i, j)] = net.add_edge(fund_base + i, bill_base + j, rate, cost)
        for k, (_p, edge_id, day) in enumerate(future_units):
            if fund_applicable(f, edge_id, day):
                net.add_edge(fund_base + i, future_base + k, rate, 0)

    for j in range(n_bill):
        net.add_edge(bill_base + j, sink, rate, 0)
    for k in range(len(future_units)):
        net.add_edge(future_base + k, sink, rate, 0)

    flow, _cost = net.send(src, sink)
    if flow < rate * len(all_units):
        return False, {u: [] for u in bill_units}

    alloc: dict[Unit, list[tuple[str, int]]] = {u: [] for u in bill_units}
    for j, unit in enumerate(bill_units):
        total = 0
        for i, f in enumerate(funds):
            key = (i, j)
            if key not in bill_edges:
                continue
            e = net.graph[fund_base + i][bill_edges[key]]
            used = net.graph[bill_base + j][e[3]][1]
            if used > 0:
                alloc[unit].append((f.fund_id, used))
                total += used
        if total < rate:
            return False, {u: [] for u in bill_units}
    return True, alloc
