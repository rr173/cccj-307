"""Service layer: orchestrates the event store and the policy engine.

All mutating operations go through exactly one ``IMMEDIATE`` transaction and
produce exactly one new version. Operations that must decide on a complete,
externally observable state (approval, closures, reservations) require an
explicit ``expected_version``; a stale base raises :class:`ConflictError`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from .engine import (
    CoordinationReport,
    Evaluation,
    blocked_entries,
    coordination_report,
    evaluate_application,
    interruption_for_closure,
    plan_itinerary,
    reservation_conflicts,
    travel_blockers,
)
from .errors import ConflictError, DomainError
from .models import OPEN_END, Network, Permit, Reservation, Snapshot, Window
from .store import (
    CLOSURE_ENDED,
    CLOSURE_STARTED,
    NETWORK_SET,
    NETWORK_RESERVE_CONFIGURED,
    PERMIT_APPROVED,
    PERMIT_REJECTED,
    PERMIT_SUBMITTED,
    PERMIT_WITHDRAWN,
    RESERVATION_CONFIRMED,
    RESERVATION_RENEWED,
    EventStore,
)
from .timeutil import to_iso, utcnow


class Service:
    def __init__(self, store: EventStore):
        self.store = store

    # -- helpers -----------------------------------------------------------

    def snapshot(self, at_version: int | None = None) -> Snapshot:
        snap = self.store.replay(at_version)
        if at_version is not None and at_version > snap.version:
            raise DomainError(f"version {at_version} does not exist (head={snap.version})")
        return snap

    def _head_snapshot_for_write(self, expected_version: int) -> Snapshot:
        """Load the current head and verify an optimistic-concurrency base.

        The business rule is always evaluated against the head snapshot; the
        final append re-checks the version inside its own IMMEDIATE transaction.
        """
        snap = self.store.replay()
        if snap.version != expected_version:
            raise ConflictError(expected_version, snap.version)
        return snap

    @staticmethod
    def _require_network(snap: Snapshot):
        if snap.network is None:
            raise DomainError("no road network has been defined yet")

    @staticmethod
    def _occupations_to_windows(
        occupations: list[Any], network_edges: dict
    ) -> dict[str, list[Window]]:
        out: dict[str, list[Window]] = {}
        seen_edges: set[str] = set()
        for occ in occupations:
            if occ.edge_id in seen_edges:
                raise DomainError(f"edge {occ.edge_id} appears more than once in one request")
            if occ.edge_id not in network_edges:
                raise DomainError(f"edge {occ.edge_id} is not part of the network")
            seen_edges.add(occ.edge_id)
            windows: list[Window] = []
            for w in occ.windows:
                windows.append(Window(w.start, w.end))
            out[occ.edge_id] = windows
        return out

    # -- network -----------------------------------------------------------

    def set_network(self, payload, expected_version: int) -> dict[str, Any]:
        snap = self.store.replay()
        if snap.network is not None and snap.network.reservable:
            raise DomainError(
                "network is frozen once reservation travel times have been configured"
            )
        if snap.closures or snap.permits or snap.reservations:
            raise DomainError(
                "network cannot be replaced while permits, emergency closures "
                "or reservations exist"
            )
        self._validate_network_payload(payload)
        body = payload.model_dump()
        version = self.store.append(NETWORK_SET, body, expected_version)
        return {"version": version, "network": body}

    def configure_reservations(self, payload) -> dict[str, Any]:
        """One-time configuration of reservable edges and travel times.

        Applies to an already-registered network. Afterwards neither the
        network nor these durations may change; before this call the original
        endpoints behave exactly as they always did.
        """
        snap = self._head_snapshot_for_write(payload.expected_version)
        network = snap.network
        if network is None:
            raise DomainError("no road network has been defined yet")
        if network.reservable:
            raise DomainError(
                "reservation travel times are already configured and cannot be changed"
            )
        seen: set[str] = set()
        for r in payload.reserve_edges:
            if r.edge_id not in network.edges:
                raise DomainError(f"reserve edge {r.edge_id} is not part of the network")
            if r.edge_id in seen:
                raise DomainError(f"duplicate reserve edge id: {r.edge_id}")
            if r.minutes <= 0:
                raise DomainError(
                    f"reserve edge {r.edge_id}: travel time must be a positive number of minutes"
                )
            seen.add(r.edge_id)
        body = {"reserve_edges": payload.model_dump()["reserve_edges"]}
        version = self.store.append(NETWORK_RESERVE_CONFIGURED, body, payload.expected_version)
        return {
            "version": version,
            "network_frozen": True,
            "reserve_edges": body["reserve_edges"],
        }

    @staticmethod
    def _validate_network_payload(payload) -> None:
        edge_ids: set[str] = set()
        node_ids: set[str] = set(payload.nodes)
        for e in payload.edges:
            if e.edge_id in edge_ids:
                raise DomainError(f"duplicate edge id: {e.edge_id}")
            edge_ids.add(e.edge_id)
            node_ids.add(e.from_node)
            node_ids.add(e.to_node)
        reserve_ids: set[str] = set()
        for r in payload.reserve_edges:
            if r.edge_id not in edge_ids:
                raise DomainError(f"reserve edge {r.edge_id} is not part of the network")
            if r.edge_id in reserve_ids:
                raise DomainError(f"duplicate reserve edge id: {r.edge_id}")
            if r.minutes <= 0:
                raise DomainError(
                    f"reserve edge {r.edge_id}: travel time must be a positive number of minutes"
                )
            reserve_ids.add(r.edge_id)
        zone_ids: set[str] = set()
        for z in payload.zones:
            if z.zone_id in zone_ids:
                raise DomainError(f"duplicate zone id: {z.zone_id}")
            zone_ids.add(z.zone_id)
            unknown_e = set(z.entries) - node_ids
            unknown_x = set(z.exits) - node_ids
            if unknown_e:
                raise DomainError(f"zone {z.zone_id}: unknown entry nodes {sorted(unknown_e)}")
            if unknown_x:
                raise DomainError(f"zone {z.zone_id}: unknown exit nodes {sorted(unknown_x)}")
            if len(set(z.entries)) != len(z.entries):
                raise DomainError(f"zone {z.zone_id}: duplicate entries")
            if len(set(z.exits)) != len(z.exits):
                raise DomainError(f"zone {z.zone_id}: duplicate exits")

    # -- permits -----------------------------------------------------------

    def submit_permit(self, payload, expected_version: int | None) -> dict[str, Any]:
        snap = self.store.replay()
        self._require_network(snap)
        occupations = self._occupations_to_windows(payload.occupations, snap.network.edges)

        permit_id = "permit_" + uuid.uuid4().hex[:12]
        body = {
            "permit_id": permit_id,
            "applicant": payload.applicant,
            "reason": payload.reason,
            "occupations": {
                edge: [{"start": to_iso(w.start), "end": to_iso(w.end)} for w in windows]
                for edge, windows in occupations.items()
            },
        }
        version = self.store.append(PERMIT_SUBMITTED, body, expected_version)
        return {"version": version, "permit_id": permit_id, "status": "pending"}

    def evaluate_permit(self, payload) -> dict[str, Any]:
        snap = self.snapshot(payload.at_version)
        self._require_network(snap)
        occupations = self._occupations_to_windows(payload.occupations, snap.network.edges)
        ev = evaluate_application(snap, occupations)
        conflicts = reservation_conflicts(
            snap, occupations, payload.processed_at or utcnow()
        )
        return _evaluation_to_dict(ev, conflicts)

    def approve_permit(
        self,
        permit_id: str,
        expected_version: int,
        note: str,
        processed_at: datetime | None = None,
    ) -> dict[str, Any]:
        # The read, the policy check and the write happen against one single
        # head version; any concurrent commit invalidates expected_version.
        snap = self._head_snapshot_for_write(expected_version)
        self._require_network(snap)
        permit = self._get_permit(snap, permit_id)
        if permit.status != "pending":
            raise DomainError(f"permit {permit_id} is {permit.status}, only pending permits can be approved")
        processed_at = processed_at or utcnow()

        ev = evaluate_application(snap, permit.occupations)
        conflicts = reservation_conflicts(snap, permit.occupations, processed_at)
        if not ev.feasible or conflicts:
            return {
                "version": expected_version,
                "permit_id": permit_id,
                "approved": False,
                "evaluation": _evaluation_to_dict(ev, conflicts),
                "reservation_conflicts": _conflicts_to_dict(conflicts),
            }
        version = self.store.append(
            PERMIT_APPROVED,
            {"permit_id": permit_id, "note": note},
            expected_version,
        )
        return {
            "version": version,
            "permit_id": permit_id,
            "approved": True,
            "evaluation": _evaluation_to_dict(ev, conflicts),
            "reservation_conflicts": [],
        }

    def reject_permit(
        self,
        permit_id: str,
        expected_version: int,
        note: str,
        processed_at: datetime | None = None,
    ) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(expected_version)
        permit = self._get_permit(snap, permit_id)
        if permit.status != "pending":
            raise DomainError(f"permit {permit_id} is {permit.status}, only pending permits can be rejected")
        ev = evaluate_application(snap, permit.occupations)
        conflicts = reservation_conflicts(snap, permit.occupations, processed_at or utcnow())
        version = self.store.append(
            PERMIT_REJECTED,
            {"permit_id": permit_id, "note": note},
            expected_version,
        )
        return {
            "version": version,
            "permit_id": permit_id,
            "status": "rejected",
            "evaluation": _evaluation_to_dict(ev, conflicts),
            "reservation_conflicts": _conflicts_to_dict(conflicts),
        }

    def withdraw_permit(
        self,
        permit_id: str,
        expected_version: int,
        effective_at: datetime | None,
    ) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(expected_version)
        permit = self._get_permit(snap, permit_id)
        if permit.status != "approved":
            raise DomainError("only approved permits can be withdrawn")
        eff = effective_at or utcnow()
        # Withdrawal ends only occupations that have not happened yet; it is
        # still valid if the permit's un-ended portion is already empty.
        version = self.store.append(
            PERMIT_WITHDRAWN,
            {"permit_id": permit_id},
            expected_version,
            effective_at=eff,
        )
        return {
            "version": version,
            "permit_id": permit_id,
            "status": "withdrawn",
            "effective_at": to_iso(eff),
        }

    # -- emergency closures ------------------------------------------------

    def start_closure(self, payload) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(payload.expected_version)
        self._require_network(snap)
        if payload.edge_id not in snap.network.edges:
            raise DomainError(f"edge {payload.edge_id} is not part of the network")
        for c in snap.closures.values():
            if c.edge_id == payload.edge_id and c.end is None:
                raise DomainError(f"edge {payload.edge_id} already has an open emergency closure")
        eff = payload.effective_at or utcnow()
        closure_id = "closure_" + uuid.uuid4().hex[:12]

        # Every trip cut by this closure is recorded in the closure event. One
        # append => one version: the closure and the releases are atomic, so
        # no itinerary is ever left half-released.
        processed_at = payload.processed_at or utcnow()
        closure_window = Window(eff, OPEN_END)
        interruptions = []
        for reservation in sorted(snap.reservations.values(), key=lambda r: r.reservation_id):
            action = interruption_for_closure(
                reservation, payload.edge_id, closure_window, processed_at
            )
            if action is not None:
                interruptions.append(action)

        released = [leg for item in interruptions for leg in item["released_legs"]]
        persisted = [
            {
                "reservation_id": item["reservation_id"],
                "kept_legs": item["kept_legs"],
                "released_legs": item["released_legs"],
                "stop_node": item["stop_node"],
                "stop_arrival": to_iso(item["stop_arrival"]),
            }
            for item in interruptions
        ]
        version = self.store.append(
            CLOSURE_STARTED,
            {
                "closure_id": closure_id,
                "edge_id": payload.edge_id,
                "reason": payload.reason,
                "released_legs": released,
                "interruptions": persisted,
            },
            payload.expected_version,
            effective_at=eff,
        )
        return {
            "version": version,
            "closure_id": closure_id,
            "edge_id": payload.edge_id,
            "effective_at": to_iso(eff),
            "status": "open",
            "interrupted_reservations": [
                {
                    "reservation_id": item["reservation_id"],
                    "vehicle_id": item["vehicle_id"],
                    "stop_node": item["stop_node"],
                    "stop_arrival": to_iso(item["stop_arrival"]),
                    "released_legs": item["released_legs"],
                }
                for item in interruptions
            ],
        }

    def end_closure(self, closure_id: str, payload) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(payload.expected_version)
        if closure_id not in snap.closures:
            raise DomainError(f"closure {closure_id} not found")
        closure = snap.closures[closure_id]
        if closure.end is not None:
            raise DomainError(f"closure {closure_id} is already ended")
        eff = payload.effective_at or utcnow()
        if eff <= closure.start:
            raise DomainError("reopening effective time must be after the closure start")
        version = self.store.append(
            CLOSURE_ENDED,
            {"closure_id": closure_id},
            payload.expected_version,
            effective_at=eff,
        )
        return {
            "version": version,
            "closure_id": closure_id,
            "effective_at": to_iso(eff),
            "status": "ended",
        }

    # -- rescue-vehicle reservations --------------------------------------

    def _require_reservable(self, snap: Snapshot, action: str) -> Network:
        self._require_network(snap)
        network = snap.network
        assert network is not None
        if not network.reservable:
            raise DomainError(
                f"{action} requires reservation travel times configured on the network"
            )
        return network

    def _plan(
        self,
        snap: Snapshot,
        network: Network,
        origin: str,
        destination: str,
        earliest_departure: datetime,
        latest_arrival: datetime,
        requested_at: datetime,
        exclude_vehicle: str | None = None,
    ):
        not_before = max(earliest_departure, requested_at)
        return plan_itinerary(
            network,
            origin,
            destination,
            not_before,
            latest_arrival,
            travel_blockers(snap, exclude_vehicle=exclude_vehicle),
        )

    def plan_reservation(self, payload) -> dict[str, Any]:
        """Dry run: earliest itinerary, without creating a reservation."""
        snap = self.snapshot(payload.at_version)
        network = self._require_reservable(snap, "reservation planning")
        requested_at = payload.requested_at or utcnow()
        itinerary = self._plan(
            snap,
            network,
            payload.origin,
            payload.destination,
            payload.earliest_departure,
            payload.latest_arrival,
            requested_at,
            exclude_vehicle=payload.vehicle_id,
        )
        return _itinerary_to_dict(itinerary)

    def create_reservation(self, payload) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(payload.expected_version)
        network = self._require_reservable(snap, "a reservation")
        requested_at = payload.requested_at or utcnow()
        if payload.origin not in network.nodes:
            raise DomainError(f"origin {payload.origin} is not part of the network")
        if payload.destination not in network.nodes:
            raise DomainError(f"destination {payload.destination} is not part of the network")

        itinerary = self._plan(
            snap,
            network,
            payload.origin,
            payload.destination,
            payload.earliest_departure,
            payload.latest_arrival,
            requested_at,
            exclude_vehicle=payload.vehicle_id,
        )
        if not itinerary.feasible:
            # Nothing is reserved when no journey works: no event is written.
            return {
                "version": snap.version,
                "confirmed": False,
                "reservation": None,
                "reason": itinerary.reason,
                "itinerary": _itinerary_to_dict(itinerary),
            }

        reservation_id = "reservation_" + uuid.uuid4().hex[:12]
        body = {
            "reservation_id": reservation_id,
            "vehicle_id": payload.vehicle_id,
            "origin": payload.origin,
            "destination": payload.destination,
            "earliest_departure": to_iso(itinerary.not_before),
            "latest_arrival": to_iso(payload.latest_arrival),
            "effective_from": to_iso(itinerary.not_before),
            "legs": [_leg_to_payload(leg) for leg in itinerary.legs],
        }
        version = self.store.append(RESERVATION_CONFIRMED, body, payload.expected_version)
        reservation = self.store.replay().reservations[reservation_id]
        return {
            "version": version,
            "confirmed": True,
            "reason": None,
            "reservation": _reservation_to_dict(reservation),
            "itinerary": _itinerary_to_dict(itinerary),
        }

    def renew_reservation(self, reservation_id: str, payload) -> dict[str, Any]:
        """Re-book an interrupted trip from its stop node under the same id.

        The renewed trip may not depart before the vehicle is ready at the
        stop, nor before this processing instant, and must still reach the
        original destination by the original deadline. A failed renewal
        writes nothing, so the interruption remains exactly as it was.
        """
        snap = self._head_snapshot_for_write(payload.expected_version)
        network = self._require_reservable(snap, "a renewal")
        if reservation_id not in snap.reservations:
            raise DomainError(f"reservation {reservation_id} not found")
        reservation = snap.reservations[reservation_id]
        if reservation.status != "interrupted":
            raise DomainError(
                f"reservation {reservation_id} is {reservation.status}, only interrupted "
                "reservations can be renewed"
            )
        requested_at = payload.requested_at or utcnow()
        ready = reservation.stop_arrival
        assert ready is not None and reservation.stop_node is not None
        # Never earlier than the stop becoming ready, this processing instant,
        # or the original earliest departure the dispatcher asked for.
        not_before = max(ready, requested_at, reservation.earliest_departure)

        itinerary = self._plan(
            snap,
            network,
            reservation.stop_node,
            reservation.destination,
            not_before,
            reservation.latest_arrival,
            requested_at,
            exclude_vehicle=reservation.vehicle_id,
        )
        if not itinerary.feasible:
            return {
                "version": snap.version,
                "confirmed": False,
                "reservation": None,
                "reason": itinerary.reason,
                "itinerary": _itinerary_to_dict(itinerary),
            }

        body = {
            "reservation_id": reservation.reservation_id,
            "effective_from": to_iso(itinerary.not_before),
            "legs": [_leg_to_payload(leg) for leg in itinerary.legs],
        }
        version = self.store.append(RESERVATION_RENEWED, body, payload.expected_version)
        updated = self.store.replay().reservations[reservation_id]
        return {
            "version": version,
            "confirmed": True,
            "reason": None,
            "reservation": _reservation_to_dict(updated),
            "itinerary": _itinerary_to_dict(itinerary),
        }

    # -- reads -------------------------------------------------------------

    def coordination(
        self, at_version: int | None, as_of: datetime | None
    ) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        self._require_network(snap)
        anchor = as_of or _version_anchor(snap)
        report = coordination_report(snap, anchor)
        return _coordination_to_dict(report, snap)

    def blocked_now(
        self, at_version: int | None, as_of: datetime | None
    ) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        self._require_network(snap)
        anchor = as_of or _version_anchor(snap)
        closure_edges: set[str] = set()
        for c in snap.closures.values():
            if c.start <= anchor and (c.end is None or anchor < c.end):
                closure_edges.add(c.edge_id)
        permit_edges: set[str] = set()
        for p in snap.approved_permits():
            for edge_id, windows in p.active_windows().items():
                if any(w.start <= anchor < w.end for w in windows):
                    permit_edges.add(edge_id)
        bad = blocked_entries(snap.network, frozenset(closure_edges | permit_edges))
        return {
            "version": snap.version,
            "as_of": to_iso(anchor),
            "blocked_edges": sorted(closure_edges | permit_edges),
            "blocked_entries": [
                {
                    "zone_id": b.zone_id,
                    "entry": b.entry,
                    "accepted_exits": list(b.exits),
                }
                for b in bad
            ],
        }

    @staticmethod
    def _get_permit(snap: Snapshot, permit_id: str) -> Permit:
        if permit_id not in snap.permits:
            raise DomainError(f"permit {permit_id} not found")
        return snap.permits[permit_id]


# -- serializers ------------------------------------------------------------


def _version_anchor(snap: Snapshot) -> datetime:
    """The judgment anchor for a version: its last event's effective time.

    Only the empty log (version 0) has none, in which case the current clock
    is used.
    """
    return snap.anchor if snap.anchor is not None else utcnow()


def _evaluation_to_dict(
    ev: Evaluation, conflicts: list | None = None
) -> dict[str, Any]:
    return {
        "feasible": ev.feasible,
        "window": {"start": to_iso(ev.window_start), "end": to_iso(ev.window_end)},
        "violations": [
            {
                "start": to_iso(v.start),
                "end": to_iso(v.end),
                "blocked_entries": [
                    {
                        "zone_id": b.zone_id,
                        "entry": b.entry,
                        "accepted_exits": list(b.exits),
                    }
                    for b in v.blocked
                ],
            }
            for v in ev.violations
        ],
        "reservation_conflicts": _conflicts_to_dict(conflicts or []),
    }


def _conflicts_to_dict(conflicts: list) -> list[dict[str, Any]]:
    return [
        {
            "reservation_id": c.reservation_id,
            "vehicle_id": c.vehicle_id,
            "edge_id": c.edge_id,
            "start": to_iso(c.start),
            "end": to_iso(c.end),
        }
        for c in conflicts
    ]


def _leg_to_payload(leg) -> dict[str, Any]:
    return {
        "edge_id": leg.edge_id,
        "from_node": leg.from_node,
        "to_node": leg.to_node,
        "enter_at": to_iso(leg.enter_at),
        "exit_at": to_iso(leg.exit_at),
    }


def _itinerary_to_dict(itinerary) -> dict[str, Any]:
    return {
        "feasible": itinerary.feasible,
        "reason": itinerary.reason,
        "origin": itinerary.origin,
        "destination": itinerary.destination,
        "not_before": to_iso(itinerary.not_before),
        "latest_arrival": to_iso(itinerary.latest_arrival),
        "departure_at": None if itinerary.departure_at is None else to_iso(itinerary.departure_at),
        "arrival_at": None if itinerary.arrival_at is None else to_iso(itinerary.arrival_at),
        "legs": [_leg_to_payload(leg) for leg in itinerary.legs],
    }


def _reservation_to_dict(reservation: Reservation) -> dict[str, Any]:
    return {
        "reservation_id": reservation.reservation_id,
        "vehicle_id": reservation.vehicle_id,
        "origin": reservation.origin,
        "destination": reservation.destination,
        "earliest_departure": to_iso(reservation.earliest_departure),
        "latest_arrival": to_iso(reservation.latest_arrival),
        "status": reservation.status,
        "created_version": reservation.created_version,
        "confirmed_version": reservation.confirmed_version,
        "effective_from": to_iso(reservation.effective_from),
        "interrupted_version": reservation.interrupted_version,
        "interrupted_at": None
        if reservation.interrupted_at is None
        else to_iso(reservation.interrupted_at),
        "stop_node": reservation.stop_node,
        "stop_arrival": None
        if reservation.stop_arrival is None
        else to_iso(reservation.stop_arrival),
        "departure_at": None
        if not reservation.legs
        else to_iso(reservation.legs[0].enter_at),
        "arrival_at": None
        if not reservation.legs
        else to_iso(reservation.legs[-1].exit_at),
        "legs": [_leg_to_payload(leg) for leg in reservation.legs],
        "released_legs": [_leg_to_payload(leg) for leg in reservation.released_legs],
    }


def _coordination_to_dict(report: CoordinationReport, snap: Snapshot) -> dict[str, Any]:
    def rec(r):
        return {
            "start": to_iso(r.start),
            "end": None if r.end is None else to_iso(r.end),
            "zone_id": r.zone_id,
            "entry": r.entry,
            "accepted_exits": list(r.exits),
            "cause": r.cause,
            "blocking_closures": r.blocking_closures,
            "blocking_permits": r.blocking_permits,
            "restoring_permits": r.restoring_permits,
        }

    return {
        "version": snap.version,
        "anchor": to_iso(report.anchor),
        "horizon_end": None if report.horizon_end is None else to_iso(report.horizon_end),
        "permits": {
            pid: [rec(r) for r in records]
            for pid, records in sorted(report.permits.items())
        },
        "unavoidable": [rec(r) for r in report.unavoidable],
        "joint_action_required": [rec(r) for r in report.joint],
    }
