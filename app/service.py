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
    applicant_funds,
    billable_units,
    blocked_entries,
    coordination_report,
    coverage_feasible,
    due_units,
    evaluate_application,
    fund_remaining,
    interruption_for_closure,
    interruption_for_site_deadline,
    min_cash_needed,
    permit_units,
    plan_itinerary,
    reservation_conflicts,
    settle_allocations,
    settled_through,
    travel_blockers,
    unit_cost,
    utc_day,
)
from .errors import ConflictError, DomainError
from .models import (
    CASH,
    OPEN_END,
    SUBSIDY,
    Bill,
    Fund,
    Network,
    Permit,
    Reservation,
    Snapshot,
    TripLeg,
    Window,
)
from .store import (
    CLOSURE_ENDED,
    CLOSURE_STARTED,
    FINANCE_ENABLED,
    FIN_BILL_SETTLED,
    FIN_VOUCHER_POSTED,
    NETWORK_SET,
    NETWORK_RESERVE_CONFIGURED,
    PERMIT_APPROVED,
    PERMIT_REJECTED,
    PERMIT_SUBMITTED,
    PERMIT_WITHDRAWN,
    RESERVATION_CONFIRMED,
    RESERVATION_RENEWED,
    SITE_WORK_OVERDUE,
    SITE_WORK_RETURNED,
    SITE_WORK_STARTED,
    EventStore,
)
from . import timeutil
from .timeutil import ensure_aware, parse_iso, to_iso


def utcnow():
    """Indirection so tests/freezegun can patch either service or timeutil."""
    return timeutil.utcnow()


class Service:
    def __init__(self, store: EventStore):
        self.store = store

    # -- helpers -----------------------------------------------------------

    def catch_up_overdue(self, now: datetime | None = None) -> Snapshot:
        """Materialize all site deadlines reached by ``now``.

        Distinct deadlines become distinct events in chronological order. All
        registrations due at the same instant and all itinerary releases caused
        by that instant are carried by one complete event. The whole backlog is
        appended in one store transaction so concurrent readers never observe a
        half-processed timestamp.
        """
        current_time = ensure_aware(now or utcnow())
        for _attempt in range(20):
            snap = self.store.replay()
            events = self._apply_overdue_deadlines(snap, current_time)
            if not events:
                return snap

            try:
                self.store.append_many(events, snap.version)
            except ConflictError:
                # A concurrent writer changed head; rebuild the chronological
                # backlog from its committed state.
                continue
            return self.store.replay()

        return self.store.replay()

    def project_overdue(
        self, at_version: int | None = None, now: datetime | None = None
    ) -> Snapshot:
        """In-memory deadline projection for dry runs; appends no events."""
        if at_version is not None:
            return self.snapshot(at_version)
        snap = self.store.replay()
        self._apply_overdue_deadlines(snap, ensure_aware(now or utcnow()))
        return snap

    @staticmethod
    def _apply_overdue_deadlines(
        snap: Snapshot, current_time: datetime
    ) -> list[tuple[str, dict[str, Any], datetime]]:
        pending = [
            site
            for site in snap.site_works.values()
            if site.returned_at is None
            and site.overdue_at is None
            and site.due_at <= current_time
        ]
        if not pending:
            return []

        base_version = snap.version
        deadlines = sorted({site.due_at for site in pending})
        events: list[tuple[str, dict[str, Any], datetime]] = []

        for offset, deadline in enumerate(deadlines, start=1):
            due_sites = [
                site
                for site in snap.site_works.values()
                if site.returned_at is None
                and site.overdue_at is None
                and site.due_at == deadline
            ]
            if not due_sites:
                continue
            site_by_edge = {site.edge_id: site for site in due_sites}
            interruptions: list[dict[str, Any]] = []

            for reservation in sorted(
                snap.reservations.values(), key=lambda r: r.reservation_id
            ):
                action = interruption_for_site_deadline(
                    reservation, site_by_edge, deadline
                )
                if action is None:
                    continue
                interruptions.append(action)
                # Apply the same prefix truncation to the in-memory replay so a
                # later deadline checks the still-retained legs.
                reservation.status = "interrupted"
                reservation.interrupted_at = deadline
                reservation.interruption_reason = "site_overdue"
                reservation.interruption_source_type = "site_work"
                reservation.interruption_source_id = action.get("registration_id")
                reservation.stop_node = action["stop_node"]
                reservation.stop_arrival = action["stop_arrival"]
                reservation.legs = [
                    _domain_leg_from_payload(leg)
                    for leg in action["kept_legs"]
                ]

            persisted_interruptions = [
                {
                    **item,
                    "stop_arrival": to_iso(item["stop_arrival"]),
                }
                for item in interruptions
            ]
            events.append(
                (
                    SITE_WORK_OVERDUE,
                    {
                        "deadline": to_iso(deadline),
                        "processed_at": to_iso(current_time),
                        "overdues": [
                            {
                                "registration_id": site.registration_id,
                                "permit_id": site.permit_id,
                                "edge_id": site.edge_id,
                                "due_at": to_iso(site.due_at),
                            }
                            for site in due_sites
                        ],
                        "interruptions": persisted_interruptions,
                    },
                    deadline,
                )
            )
            overdue_version = base_version + offset
            for site in due_sites:
                site.status = "overdue"
                site.overdue_at = deadline
                site.overdue_version = overdue_version
        return events

    def current_head(self) -> int:
        # Keep the common no-site path O(1), matching the old head endpoint.
        if not self.store.has_event_type(SITE_WORK_STARTED):
            return self.store.head_version()
        return self.catch_up_overdue().version

    def snapshot(self, at_version: int | None = None) -> Snapshot:
        if at_version is None:
            return self.catch_up_overdue()
        snap = self.store.replay(at_version)
        if at_version is not None and at_version > snap.version:
            raise DomainError(f"version {at_version} does not exist (head={snap.version})")
        return snap

    def _head_snapshot_for_write(self, expected_version: int) -> Snapshot:
        """Load current head after deterministic time-based catch-up.

        The business rule is always evaluated against the head snapshot; the
        final append re-checks the version inside its own IMMEDIATE transaction.
        """
        snap = self.catch_up_overdue()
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
        if expected_version is None:
            snap = self.catch_up_overdue()
        else:
            snap = self._head_snapshot_for_write(expected_version)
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
        processed_at = payload.processed_at or utcnow()
        snap = self.project_overdue(payload.at_version, processed_at)
        self._require_network(snap)
        occupations = self._occupations_to_windows(payload.occupations, snap.network.edges)
        ev = evaluate_application(snap, occupations)
        conflicts = reservation_conflicts(snap, occupations, processed_at)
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

        # Once finance is enabled, approval must be fully backed: after adding
        # this permit's units, the applicant's remaining funds must cover every
        # unsettled unit (existing ones plus this application's).
        if snap.daily_rate is not None:
            new_units = due_units(snap, permit.applicant, extra=permit_units(permit))
            ok, _covered = coverage_feasible(snap, permit.applicant, extra_units=permit_units(permit))
            if not ok:
                return {
                    "version": expected_version,
                    "permit_id": permit_id,
                    "approved": False,
                    "reason": "insufficient_funds",
                    "unbilled_units": len(new_units),
                    "unbilled_amount": unit_cost(snap) * len(new_units),
                    "evaluation": _evaluation_to_dict(ev, conflicts),
                    "reservation_conflicts": [],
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

    # -- physical site handovers ------------------------------------------

    def start_site_work(
        self,
        payload,
        path_permit_id: str | None = None,
        expected_version_query: int | None = None,
    ) -> dict[str, Any]:
        body_expected = getattr(payload, "expected_version", None)
        expected_version = (
            body_expected if body_expected is not None else expected_version_query
        )
        if expected_version is None:
            snap = self.catch_up_overdue()
            expected_version = snap.version
        else:
            snap = self._head_snapshot_for_write(expected_version)

        self._require_network(snap)
        permit_id = path_permit_id or getattr(payload, "permit_id", None)
        if not permit_id:
            raise DomainError("permit_id is required")
        permit = self._get_permit(snap, permit_id)
        if permit.status != "approved":
            raise DomainError(
                f"permit {permit_id} is {permit.status}; only an approved permit can "
                "support a work-start registration"
            )

        edge_id = payload.edge_id
        if edge_id not in snap.network.edges:
            raise DomainError(f"edge {edge_id} is not part of the network")

        for site in snap.site_works.values():
            if site.edge_id == edge_id and site.returned_at is None:
                raise DomainError(
                    f"edge {edge_id} already has un-returned work registration "
                    f"{site.registration_id}"
                )

        # The acceptance instant is deliberately the server clock; clients may
        # not backfill the actual start time.
        started_at = utcnow()
        due_at = ensure_aware(payload.due_at)
        if due_at <= started_at:
            raise DomainError("latest return time must be after the server acceptance time")

        windows = permit.active_windows().get(edge_id, [])
        if not _continuous_coverage(windows, started_at, due_at):
            raise DomainError(
                "the approved permit must contain one continuous valid occupation of "
                f"edge {edge_id} covering [server start, latest return)"
            )

        registration_id = "site_" + uuid.uuid4().hex[:12]
        body = {
            "registration_id": registration_id,
            "permit_id": permit_id,
            "edge_id": edge_id,
            "due_at": to_iso(due_at),
        }
        version = self.store.append(
            SITE_WORK_STARTED,
            body,
            expected_version,
            effective_at=started_at,
        )
        site = self.store.replay().site_works[registration_id]
        return {
            "version": version,
            "created": True,
            "registration_id": registration_id,
            "site_id": registration_id,
            "site_registration_id": registration_id,
            "site_work_registration_id": registration_id,
            "work_registration_id": registration_id,
            "work_id": registration_id,
            "start_registration_id": registration_id,
            "status": site.status,
            "state": site.status,
            "active": site.returned_at is None,
            "overdue": site.status == "overdue",
            "returned": site.returned_at is not None,
            "started_at": to_iso(site.started_at),
            "actual_started_at": to_iso(site.started_at),
            "registered_at": to_iso(site.started_at),
            "due_at": to_iso(site.due_at),
            "latest_return_at": to_iso(site.due_at),
            "latest_handover_at": to_iso(site.due_at),
            "handover_deadline": to_iso(site.due_at),
            "return_deadline": to_iso(site.due_at),
            "deadline": to_iso(site.due_at),
            "site_work": _site_work_to_dict(site, snap.network),
            "work": _site_work_to_dict(site, snap.network),
            "work_registration": _site_work_to_dict(site, snap.network),
            "registration": _site_work_to_dict(site, snap.network),
        }

    def return_site_work(
        self,
        registration_id: str,
        payload: Any | None = None,
        expected_version_query: int | None = None,
    ) -> dict[str, Any]:
        body_expected = getattr(payload, "expected_version", None)
        expected_version = (
            body_expected if body_expected is not None else expected_version_query
        )
        if expected_version is None:
            snap = self.catch_up_overdue()
            expected_version = snap.version
        else:
            snap = self._head_snapshot_for_write(expected_version)

        site = snap.site_works.get(registration_id)
        if site is None:
            raise DomainError(f"work registration {registration_id} not found")
        if site.returned_at is not None:
            raise DomainError(
                f"work registration {registration_id} was already returned at "
                f"{to_iso(site.returned_at)}"
            )

        # Clearance confirmation is also recorded at server acceptance time.
        returned_at = utcnow()
        version = self.store.append(
            SITE_WORK_RETURNED,
            {"registration_id": registration_id},
            expected_version,
            effective_at=returned_at,
        )
        updated = self.store.replay().site_works[registration_id]
        data = _site_work_to_dict(updated, snap.network)
        return {
            "version": version,
            "registration_id": registration_id,
            "site_id": registration_id,
            "work_registration_id": registration_id,
            "status": "returned",
            "returned_at": to_iso(returned_at),
            "cleared_at": to_iso(returned_at),
            "site_work": data,
            "work": data,
            "work_registration": data,
            "registration": data,
        }

    def list_site_works(
        self,
        at_version: int | None = None,
        status: str | None = None,
        edge_id: str | None = None,
        permit_id: str | None = None,
    ) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        items = sorted(snap.site_works.values(), key=lambda s: s.created_version)
        if status:
            status_key = status.lower()
            if status_key in ("open", "unreturned", "current", "on_site", "occupied"):
                items = [s for s in items if s.returned_at is None]
            elif status_key in ("cleared", "handed_back", "handover", "completed"):
                items = [s for s in items if s.returned_at is not None]
            elif status_key == "started":
                items = [s for s in items if s.status in ("active", "overdue")]
            else:
                items = [s for s in items if s.status == status_key]
        if edge_id:
            items = [s for s in items if s.edge_id == edge_id]
        if permit_id:
            items = [s for s in items if s.permit_id == permit_id]
        data = [_site_work_to_dict(s, snap.network) for s in items]
        return {
            "version": snap.version,
            "site_works": data,
            "work_registrations": data,
            "work_records": data,
            "works": data,
            "registrations": data,
            "sites": data,
        }

    def get_site_work(
        self, registration_id: str, at_version: int | None = None
    ) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        site = snap.site_works.get(registration_id)
        if site is None:
            raise DomainError(f"work registration {registration_id} not found")
        data = _site_work_to_dict(site, snap.network)
        return {
            "version": snap.version,
            "site_work": data,
            "work_registration": data,
            "work_record": data,
            "work": data,
            "registration": data,
            "site": data,
        }

    def road_status(
        self, at_version: int | None = None, as_of: datetime | None = None
    ) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        self._require_network(snap)
        anchor = as_of or _version_anchor(snap)
        site_windows = snap.site_windows(overdue_as_of=anchor)
        site_edges = {
            edge_id
            for edge_id, windows in site_windows.items()
            if any(w.start <= anchor < w.end for w in windows)
        }
        closure_edges = {
            c.edge_id
            for c in snap.closures.values()
            if c.start <= anchor and (c.end is None or anchor < c.end)
        }
        permit_edges = set()
        for p in snap.approved_permits():
            for edge_id, windows in p.active_windows().items():
                if any(w.start <= anchor < w.end for w in windows):
                    permit_edges.add(edge_id)

        edge_rows = []
        for edge_id, (u, v) in sorted(snap.network.edges.items()):
            reasons = []
            if edge_id in closure_edges:
                reasons.append("emergency_closure")
            if edge_id in site_edges:
                reasons.append("site_occupation")
            if edge_id in permit_edges:
                reasons.append("permit_occupation")
            edge_rows.append(
                {
                    "edge_id": edge_id,
                    "from_node": u,
                    "to_node": v,
                    "blocked": bool(reasons),
                    "passable": not reasons,
                    "reasons": reasons,
                    "emergency_closure": edge_id in closure_edges,
                    "site_occupied": edge_id in site_edges,
                    "permit_occupied": edge_id in permit_edges,
                }
            )
        return {
            "version": snap.version,
            "as_of": to_iso(anchor),
            "roads": edge_rows,
            "edges": edge_rows,
            "blocked_edges": sorted(closure_edges | site_edges | permit_edges),
            "closed_edges": sorted(closure_edges | site_edges | permit_edges),
            "site_edges": sorted(site_edges),
            "closure_edges": sorted(closure_edges),
            "permit_edges": sorted(permit_edges),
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
            travel_blockers(
                snap,
                exclude_vehicle=exclude_vehicle,
                as_of=requested_at,
            ),
        )

    def plan_reservation(self, payload) -> dict[str, Any]:
        """Dry run: earliest itinerary, without creating events."""
        requested_at = payload.requested_at or utcnow()
        snap = self.project_overdue(payload.at_version, requested_at)
        network = self._require_reservable(snap, "reservation planning")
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

    # -- finance -----------------------------------------------------------

    def enable_finance(self, payload) -> dict[str, Any]:
        """One-time: set the per-road daily rate and open the books.

        Every road segment costs the same positive integer amount per UTC day.
        Permits approved before this version are never charged.
        """
        snap = self._head_snapshot_for_write(payload.expected_version)
        if snap.daily_rate is not None:
            raise DomainError(
                "finance is already enabled; the daily rate cannot be changed"
            )
        if payload.daily_rate <= 0:
            raise DomainError("daily_rate must be a positive integer")
        version = self.store.append(
            FINANCE_ENABLED,
            {"daily_rate": payload.daily_rate},
            payload.expected_version,
        )
        return {
            "version": version,
            "daily_rate": payload.daily_rate,
            "enabled_version": version,
        }

    def post_voucher(self, payload) -> dict[str, Any]:
        """Post a financial voucher: cash deposit, subsidy grant, or cash refund.

        The same voucher id retried with identical content is a no-op (the
        existing version is returned and nothing is posted twice). The same id
        with different content is rejected.
        """
        snap = self._head_snapshot_for_write(payload.expected_version)
        if snap.daily_rate is None:
            raise DomainError("finance has not been enabled yet")

        existing = snap.vouchers.get(payload.voucher_id)
        if existing is not None:
            if _voucher_matches(existing, payload):
                return {
                    "version": existing.created_version,
                    "voucher_id": payload.voucher_id,
                    "kind": existing.kind,
                    "amount": existing.amount,
                    "applicant": existing.applicant,
                    "fund_id": _fund_id_for_voucher(snap, existing),
                    "duplicate": True,
                }
            raise DomainError(
                f"voucher {payload.voucher_id} already exists with different content"
            )

        # Validate applicant first.
        total = self._applicant_totals(snap, payload.applicant)
        if payload.kind in ("deposit", "subsidy"):
            if payload.amount <= 0:
                raise DomainError("voucher amount must be a positive integer")
        elif payload.kind == "refund":
            if payload.amount <= 0:
                raise DomainError("refund amount must be a positive integer")
            if payload.amount > total["refundable_cash"]:
                raise DomainError(
                    f"refund {payload.amount} exceeds refundable cash "
                    f"{total['refundable_cash']}"
                )
        else:
            raise DomainError(f"unknown voucher kind {payload.kind}")

        body: dict[str, Any] = {
            "voucher_id": payload.voucher_id,
            "kind": payload.kind,
            "applicant": payload.applicant,
            "amount": payload.amount,
            "fund_id": None,
        }
        if payload.kind == "subsidy":
            self._require_network(snap)
            edges = sorted(set(payload.edges))
            for edge_id in edges:
                if edge_id not in snap.network.edges:
                    raise DomainError(f"subsidy edge {edge_id} is not part of the network")
            start = payload.coverage_start_day
            end = payload.coverage_end_day
            if start is None or end is None:
                raise DomainError(
                    "subsidy vouchers require coverage_start_day and coverage_end_day"
                )
            if end < start:
                raise DomainError("subsidy coverage_end_day must be on or after start")
            body.update(
                {
                    "fund_id": "fund_" + uuid.uuid4().hex[:12],
                    "edges": edges,
                    "coverage_start_day": start.isoformat(),
                    "coverage_end_day": end.isoformat(),
                }
            )
        elif payload.kind == "deposit":
            body["fund_id"] = "fund_" + uuid.uuid4().hex[:12]
        else:  # refund
            drawdown = self._plan_refund(snap, payload.applicant, payload.amount)
            body["drawdown"] = drawdown

        version = self.store.append(FIN_VOUCHER_POSTED, body, payload.expected_version)
        return {
            "version": version,
            "voucher_id": payload.voucher_id,
            "kind": payload.kind,
            "amount": payload.amount,
            "applicant": payload.applicant,
            "fund_id": body["fund_id"],
            "duplicate": False,
        }

    def settle(self, payload) -> dict[str, Any]:
        """Settle one applicant through ``through_day`` (inclusive).

        Only fully elapsed UTC days can be settled, and the cut-off never goes
        backwards. The bill records every billed unit and the exact source
        charge per fund; settled days are frozen.
        """
        snap = self._head_snapshot_for_write(payload.expected_version)
        if snap.daily_rate is None:
            raise DomainError("finance has not been enabled yet")
        day = payload.through_day
        today = utc_day(utcnow())
        if day >= today:
            raise DomainError(
                f"can only settle days that have already ended (through_day < {today.isoformat()})"
            )
        prior = self._latest_settled_day(snap, payload.applicant)
        if prior is not None and day < prior:
            raise DomainError(
                f"through_day {day.isoformat()} is before the last settlement {prior.isoformat()}"
            )

        bill_units = billable_units(snap, payload.applicant, day)
        if not bill_units:
            # Nothing to bill; do not create an empty version.
            return {
                "version": snap.version,
                "bill": None,
                "applicant": payload.applicant,
                "through_day": day.isoformat(),
                "created": False,
            }

        future_units = [
            u for u in due_units(snap, payload.applicant) if u[2] > day
        ]

        ok, alloc = settle_allocations(
            snap, payload.applicant, bill_units, future_units
        )
        if not ok:
            raise DomainError(
                "settling would leave unbilled charges without full coverage"
            )

        bill_id = "bill_" + uuid.uuid4().hex[:12]
        rate = unit_cost(snap)
        lines = []
        fund_charges: dict[str, int] = {}
        for unit in bill_units:
            permit_id, edge_id, day_of_unit = unit
            charges = [
                {"fund_id": fund_id, "amount": amount}
                for fund_id, amount in alloc[unit]
            ]
            lines.append(
                {
                    "permit_id": permit_id,
                    "edge_id": edge_id,
                    "day": day_of_unit.isoformat(),
                    "rate": rate,
                    "charges": charges,
                }
            )
            for fund_id, amount in alloc[unit]:
                fund_charges[fund_id] = fund_charges.get(fund_id, 0) + amount

        sources = []
        total_subsidy = 0
        total_cash = 0
        for fund_id, amount in sorted(fund_charges.items()):
            fund = snap.funds[fund_id]
            kind = fund.kind
            if kind == SUBSIDY:
                total_subsidy += amount
            else:
                total_cash += amount
            sources.append(
                {
                    "fund_id": fund_id,
                    "fund_kind": kind,
                    "amount": amount,
                    "registered_version": fund.registered_version,
                }
            )
        body = {
            "bill_id": bill_id,
            "applicant": payload.applicant,
            "through_day": day.isoformat(),
            "rate": rate,
            "lines": lines,
            "fund_charges": [
                {"fund_id": fund_id, "amount": amount}
                for fund_id, amount in sorted(fund_charges.items())
            ],
            "sources": sources,
            "total_charged": rate * len(bill_units),
            "total_subsidy": total_subsidy,
            "total_cash": total_cash,
        }
        version = self.store.append(FIN_BILL_SETTLED, body, payload.expected_version)
        bill = self.store.replay().bills[bill_id]
        return {
            "version": version,
            "bill": _bill_to_dict(bill, snap.funds),
            "applicant": payload.applicant,
            "through_day": day.isoformat(),
            "created": True,
        }

    # -- finance reads -----------------------------------------------------

    def finance_status(self, applicant: str, at_version: int | None = None) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        return self._finance_status(snap, applicant)

    def bills(self, applicant: str, at_version: int | None = None) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        items = sorted(
            (b for b in snap.bills.values() if b.applicant == applicant),
            key=lambda b: (b.through_day, b.created_version),
        )
        return {
            "version": snap.version,
            "applicant": applicant,
            "bills": [_bill_to_dict(b, snap.funds) for b in items],
        }

    def bill(self, applicant: str, bill_id: str, at_version: int | None = None) -> dict[str, Any]:
        snap = self.snapshot(at_version)
        b = snap.bills.get(bill_id)
        if b is None or b.applicant != applicant:
            raise DomainError(f"bill {bill_id} not found for applicant {applicant}")
        return {"version": snap.version, "bill": _bill_to_dict(b, snap.funds)}

    # -- finance internals -------------------------------------------------

    def _fund_charges(self, snap: Snapshot, applicant: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for b in snap.bills.values():
            if b.applicant != applicant:
                continue
            for s in b.sources:
                out[s["fund_id"]] = out.get(s["fund_id"], 0) + int(s["amount"])
        return out

    def _refunds(self, snap: Snapshot, applicant: str) -> int:
        total = 0
        for v in snap.vouchers.values():
            if v.applicant == applicant and v.kind == "refund":
                total += v.amount
        return total

    def _applicant_totals(self, snap: Snapshot, applicant: str) -> dict[str, Any]:
        funds = applicant_funds(snap, applicant)
        charges = self._fund_charges(snap, applicant)
        cash_total = sum(f.amount for f in funds if f.kind == CASH)
        subsidy_total = sum(f.amount for f in funds if f.kind == SUBSIDY)
        cash_charged = sum(
            charges.get(f.fund_id, 0) for f in funds if f.kind == CASH
        )
        refunded = self._refunds(snap, applicant)
        cash_remaining = cash_total - cash_charged - refunded
        due = due_units(snap, applicant)
        # Minimum cash the unbilled units genuinely need (subsidy cannot take
        # over more of them). Refundable cash is everything above that floor.
        # If the pool cannot cover the due units at all, nothing is refundable.
        ok, needed_cash = min_cash_needed(snap, applicant, due)
        refundable = 0 if not ok else max(0, cash_remaining - needed_cash)
        return {
            "cash_total": cash_total,
            "subsidy_total": subsidy_total,
            "cash_remaining": cash_remaining,
            "refunded": refunded,
            "refundable_cash": refundable,
            "due_units": due,
        }

    def _plan_refund(self, snap: Snapshot, applicant: str, amount: int) -> list[dict]:
        """Which cash funds a refund draws down, earliest registered first."""
        remaining = amount
        drawdown: list[dict] = []
        for f in applicant_funds(snap, applicant):
            if remaining == 0:
                break
            if f.kind != CASH:
                continue
            take = min(remaining, fund_remaining(f))
            if take > 0:
                drawdown.append({"fund_id": f.fund_id, "amount": take})
                remaining -= take
        return drawdown

    def _latest_settled_day(self, snap: Snapshot, applicant: str):
        return settled_through(snap, applicant)

    def _finance_status(self, snap: Snapshot, applicant: str) -> dict[str, Any]:
        totals = self._applicant_totals(snap, applicant)
        funds = applicant_funds(snap, applicant)
        charges = self._fund_charges(snap, applicant)
        return {
            "version": snap.version,
            "applicant": applicant,
            "finance_enabled": snap.daily_rate is not None,
            "daily_rate": snap.daily_rate,
            "funds": [
                {
                    "fund_id": f.fund_id,
                    "kind": f.kind,
                    "amount": f.amount,
                    "used": charges.get(f.fund_id, 0),
                    "remaining": fund_remaining(f),
                    "registered_version": f.registered_version,
                    "edges": sorted(f.edges),
                    "coverage_start_day": None
                    if f.coverage_start_day is None
                    else f.coverage_start_day.isoformat(),
                    "coverage_end_day": None
                    if f.coverage_end_day is None
                    else f.coverage_end_day.isoformat(),
                }
                for f in funds
            ],
            "cash_total": totals["cash_total"],
            "subsidy_total": totals["subsidy_total"],
            "cash_remaining": totals["cash_remaining"],
            "refunded": totals["refunded"],
            "refundable_cash": totals["refundable_cash"],
            "unbilled_units": len(totals["due_units"]),
            "unbilled_amount": unit_cost(snap) * len(totals["due_units"]),
            "last_settled_day": None
            if self._latest_settled_day(snap, applicant) is None
            else self._latest_settled_day(snap, applicant).isoformat(),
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
        site_edges: set[str] = set()
        for edge_id, windows in snap.site_windows(overdue_as_of=anchor).items():
            if any(w.start <= anchor < w.end for w in windows):
                site_edges.add(edge_id)
        permit_edges: set[str] = set()
        for p in snap.approved_permits():
            for edge_id, windows in p.active_windows().items():
                if any(w.start <= anchor < w.end for w in windows):
                    permit_edges.add(edge_id)
        bad = blocked_entries(
            snap.network, frozenset(closure_edges | site_edges | permit_edges)
        )
        active_sites = [
            _site_work_to_dict(s, snap.network)
            for s in sorted(snap.site_works.values(), key=lambda x: x.created_version)
            if s.edge_id in site_edges
        ]
        all_blocked = sorted(closure_edges | site_edges | permit_edges)
        return {
            "version": snap.version,
            "as_of": to_iso(anchor),
            "blocked_edges": all_blocked,
            "closed_edges": all_blocked,
            "impassable_edges": all_blocked,
            "closure_edges": sorted(closure_edges),
            "site_edges": sorted(site_edges),
            "site_work_edges": sorted(site_edges),
            "permit_edges": sorted(permit_edges),
            "active_site_registrations": active_sites,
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


def _continuous_coverage(
    windows: list[Window], start: datetime, end: datetime
) -> bool:
    """Whether merged/touching windows continuously cover ``[start, end]``."""
    if not windows or end <= start:
        return False
    ordered = sorted(windows, key=lambda w: (w.start, w.end))
    merged: list[Window] = []
    for window in ordered:
        if not merged or window.start > merged[-1].end:
            merged.append(window)
        elif window.end > merged[-1].end:
            merged[-1] = Window(merged[-1].start, window.end)
    return any(w.start <= start and end <= w.end for w in merged)


def _site_work_to_dict(site, network: Network | None = None) -> dict[str, Any]:
    from_node = to_node = None
    if network is not None and site.edge_id in network.edges:
        from_node, to_node = network.edges[site.edge_id]
    if site.returned_at is not None:
        block_end = to_iso(site.returned_at)
        closed_from = None
    elif site.overdue_at is not None:
        block_end = None
        closed_from = to_iso(site.overdue_at)
    else:
        block_end = to_iso(site.due_at)
        closed_from = None
    return {
        "registration_id": site.registration_id,
        "id": site.registration_id,
        "site_id": site.registration_id,
        "site_registration_id": site.registration_id,
        "site_work_registration_id": site.registration_id,
        "start_registration_id": site.registration_id,
        "work_start_registration_id": site.registration_id,
        "work_id": site.registration_id,
        "work_registration_id": site.registration_id,
        "work_record_id": site.registration_id,
        "work_start_id": site.registration_id,
        "start_id": site.registration_id,
        "record_id": site.registration_id,
        "handover_id": site.registration_id,
        "permit_id": site.permit_id,
        "edge_id": site.edge_id,
        "from_node": from_node,
        "to_node": to_node,
        # active means not yet returned; status narrows this to overdue.
        "status": site.status,
        "state": site.status,
        "registration_status": site.status,
        "active": site.returned_at is None,
        "on_site": site.returned_at is None,
        "blocked": site.returned_at is None,
        "road_blocked": site.returned_at is None,
        "closed": site.returned_at is None,
        "returned": site.returned_at is not None,
        "cleared": site.returned_at is not None,
        "overdue": site.status == "overdue",
        "started_at": to_iso(site.started_at),
        "actual_started_at": to_iso(site.started_at),
        "actual_start_at": to_iso(site.started_at),
        "registered_at": to_iso(site.started_at),
        "created_version": site.created_version,
        "due_at": to_iso(site.due_at),
        "latest_return_at": to_iso(site.due_at),
        "latest_return_time": to_iso(site.due_at),
        "latest_handover_at": to_iso(site.due_at),
        "latest_handover_time": to_iso(site.due_at),
        "handover_deadline": to_iso(site.due_at),
        "return_deadline_at": to_iso(site.due_at),
        "return_deadline": to_iso(site.due_at),
        "deadline": to_iso(site.due_at),
        "overdue_at": None if site.overdue_at is None else to_iso(site.overdue_at),
        "overdue_since": closed_from,
        "closed_from": closed_from,
        "overdue_version": site.overdue_version,
        "returned_at": None if site.returned_at is None else to_iso(site.returned_at),
        "actual_returned_at": None
        if site.returned_at is None
        else to_iso(site.returned_at),
        "actual_return_at": None
        if site.returned_at is None
        else to_iso(site.returned_at),
        "confirmed_return_at": None
        if site.returned_at is None
        else to_iso(site.returned_at),
        "handover_at": None if site.returned_at is None else to_iso(site.returned_at),
        "cleared_at": None if site.returned_at is None else to_iso(site.returned_at),
        "returned_version": site.returned_version,
        "block_window": {"start": to_iso(site.started_at), "end": block_end},
        "interruptions": list(site.interruptions),
    }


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


def _domain_leg_from_payload(leg: dict[str, Any]) -> TripLeg:
    return TripLeg(
        edge_id=leg["edge_id"],
        from_node=leg["from_node"],
        to_node=leg["to_node"],
        enter_at=parse_iso(leg["enter_at"]),
        exit_at=parse_iso(leg["exit_at"]),
    )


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
        "interruption_reason": reservation.interruption_reason,
        "interruption_type": reservation.interruption_reason,
        "interruption_source_type": reservation.interruption_source_type,
        "interruption_source_id": reservation.interruption_source_id,
        "site_registration_id": (
            reservation.interruption_source_id
            if reservation.interruption_source_type == "site_work"
            else None
        ),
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
            "blocking_sites": getattr(r, "blocking_sites", []),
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


# -- finance serializers ----------------------------------------------------


def _bill_to_dict(bill: Bill, funds: dict[str, Fund]) -> dict[str, Any]:
    return {
        "bill_id": bill.bill_id,
        "applicant": bill.applicant,
        "through_day": bill.through_day.isoformat(),
        "created_version": bill.created_version,
        "total_charged": bill.total_charged,
        "total_subsidy": bill.total_subsidy,
        "total_cash": bill.total_cash,
        "lines": [
            {
                "permit_id": line.permit_id,
                "edge_id": line.edge_id,
                "day": line.day.isoformat(),
                "rate": line.rate,
                "charges": list(line.charges),
            }
            for line in bill.lines
        ],
        "sources": list(bill.sources),
    }


def _voucher_matches(existing, payload) -> bool:
    if existing.kind != payload.kind:
        return False
    if existing.applicant != payload.applicant:
        return False
    if existing.amount != payload.amount:
        return False
    if existing.kind == "subsidy":
        want_edges = sorted(set(payload.edges))
        if list(existing.payload.get("edges", [])) != want_edges:
            return False
        if existing.payload.get("coverage_start_day") != (
            None if payload.coverage_start_day is None else payload.coverage_start_day.isoformat()
        ):
            return False
        if existing.payload.get("coverage_end_day") != (
            None if payload.coverage_end_day is None else payload.coverage_end_day.isoformat()
        ):
            return False
    return True


def _fund_id_for_voucher(snap: Snapshot, voucher) -> str | None:
    if voucher.kind == "refund":
        return None
    for f in snap.funds.values():
        if f.voucher_id == voucher.voucher_id:
            return f.fund_id
    return None
