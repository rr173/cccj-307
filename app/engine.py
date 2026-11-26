"""Policy engine: reachability, application evaluation, coordination and trips.

Everything here is a pure function over a :class:`~app.models.Snapshot`,
so the same code computes the current view and any historical version.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .models import OPEN_END, Network, Reservation, Snapshot, Window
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

    open_closures = [
        c for c in snapshot.closures.values()
        if c.end is None and c.start <= anchor
    ]

    if not ends:
        return None, None, {}, bool(open_closures)

    horizon = max(ends)
    open_end = horizon if open_closures else None
    closures = snapshot.closure_windows(horizon)
    future_closures: dict[str, list[Window]] = {}
    for edge_id, windows in closures.items():
        kept = [w.clip(anchor, horizon) for w in windows]
        kept = [w for w in kept if w is not None]
        if kept:
            future_closures[edge_id] = kept
    return horizon, open_end, future_closures, bool(open_closures)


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
        # No finite future work, but an emergency closure stands: every entry
        # it blocks is unavoidable for an open-ended period. Nothing a permit
        # removal could do, so no needs_coordination records exist.
        active_open = frozenset(
            c.edge_id
            for c in snapshot.closures.values()
            if c.end is None and c.start <= anchor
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
                    if c.edge_id in active_open and c.start <= anchor
                ),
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

    for windows in closure_windows.values():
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
        per_permit_edges: dict[str, frozenset[str]] = {
            pid: _edges_active_at(occ, t) for pid, occ in permit_occupations.items()
        }
        all_permit_edges = frozenset().union(*per_permit_edges.values()) if per_permit_edges else frozenset()

        baseline_blocked = {
            (b.zone_id, b.entry): b for b in blocked_entries(snapshot.network, closure_edges)
        }
        full_blocked = {
            (b.zone_id, b.entry): b
            for b in blocked_entries(snapshot.network, closure_edges | all_permit_edges)
        }

        active_closures_at_t = sorted(
            c.closure_id
            for c in snapshot.closures.values()
            if c.edge_id in closure_edges and c.start <= t < (c.end or horizon)
        )

        # 1) unavoidable: blocked even after removing every construction occupation
        for key, b in baseline_blocked.items():
            unavoidable.append(
                CoordinationRecord(
                    start=iv.start,
                    end=_end(iv, closure_edges),
                    zone_id=b.zone_id,
                    entry=b.entry,
                    exits=b.exits,
                    cause="unavoidable",
                    blocking_closures=active_closures_at_t,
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
                without_p = blocked_entries(snapshot.network, closure_edges | others)
                still_blocked = any(x.zone_id == zone_id and x.entry == entry for x in without_p)
                if still_blocked:
                    continue
                restored_by_any_single = True
                records[p.permit_id].append(
                    CoordinationRecord(
                        start=iv.start,
                        end=_end(iv, closure_edges),
                        zone_id=zone_id,
                        entry=entry,
                        exits=b.exits,
                        cause="needs_coordination",
                        blocking_closures=active_closures_at_t,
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
                        end=_end(iv, closure_edges),
                        zone_id=zone_id,
                        entry=entry,
                        exits=b.exits,
                        cause="joint_action_required",
                        blocking_closures=active_closures_at_t,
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
    snapshot: Snapshot, exclude_vehicle: str | None = None
) -> dict[str, list[Window]]:
    """Everything a new rescue trip must avoid on each edge."""
    out: dict[str, list[Window]] = {}

    for edge_id, windows in snapshot.permit_windows(OPEN_END).items():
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


def leg_to_payload(leg: Leg) -> dict:
    return {
        "edge_id": leg.edge_id,
        "from_node": leg.from_node,
        "to_node": leg.to_node,
        "enter_at": to_iso(leg.enter_at),
        "exit_at": to_iso(leg.exit_at),
    }
