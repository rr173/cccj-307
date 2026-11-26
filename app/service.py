"""Service layer: orchestrates the event store and the policy engine.

All mutating operations go through exactly one ``IMMEDIATE`` transaction and
produce exactly one new version. Operations that must decide on a complete,
externally observable state (approval in particular) require an explicit
``expected_version``; a stale base raises :class:`ConflictError`.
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
)
from .errors import ConflictError, DomainError
from .models import Permit, Snapshot, Window
from .store import (
    CLOSURE_ENDED,
    CLOSURE_STARTED,
    NETWORK_SET,
    PERMIT_APPROVED,
    PERMIT_REJECTED,
    PERMIT_SUBMITTED,
    PERMIT_WITHDRAWN,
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
        if snap.closures or snap.permits:
            raise DomainError(
                "network cannot be replaced while permits or emergency closures exist"
            )
        self._validate_network_payload(payload)
        body = payload.model_dump()
        version = self.store.append(NETWORK_SET, body, expected_version)
        return {"version": version, "network": body}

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
        return _evaluation_to_dict(ev)

    def approve_permit(
        self, permit_id: str, expected_version: int, note: str
    ) -> dict[str, Any]:
        # The read, the policy check and the write happen against one single
        # head version; any concurrent commit invalidates expected_version.
        snap = self._head_snapshot_for_write(expected_version)
        self._require_network(snap)
        permit = self._get_permit(snap, permit_id)
        if permit.status != "pending":
            raise DomainError(f"permit {permit_id} is {permit.status}, only pending permits can be approved")

        ev = evaluate_application(snap, permit.occupations)
        if not ev.feasible:
            return {
                "version": expected_version,
                "permit_id": permit_id,
                "approved": False,
                "evaluation": _evaluation_to_dict(ev),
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
            "evaluation": _evaluation_to_dict(ev),
        }

    def reject_permit(
        self, permit_id: str, expected_version: int, note: str
    ) -> dict[str, Any]:
        snap = self._head_snapshot_for_write(expected_version)
        permit = self._get_permit(snap, permit_id)
        if permit.status != "pending":
            raise DomainError(f"permit {permit_id} is {permit.status}, only pending permits can be rejected")
        ev = evaluate_application(snap, permit.occupations)
        version = self.store.append(
            PERMIT_REJECTED,
            {"permit_id": permit_id, "note": note},
            expected_version,
        )
        return {
            "version": version,
            "permit_id": permit_id,
            "status": "rejected",
            "evaluation": _evaluation_to_dict(ev),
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
        snap = self.store.replay()
        self._require_network(snap)
        if payload.edge_id not in snap.network.edges:
            raise DomainError(f"edge {payload.edge_id} is not part of the network")
        for c in snap.closures.values():
            if c.edge_id == payload.edge_id and c.end is None:
                raise DomainError(f"edge {payload.edge_id} already has an open emergency closure")
        eff = payload.effective_at or utcnow()
        closure_id = "closure_" + uuid.uuid4().hex[:12]
        version = self.store.append(
            CLOSURE_STARTED,
            {"closure_id": closure_id, "edge_id": payload.edge_id, "reason": payload.reason},
            payload.expected_version,
            effective_at=eff,
        )
        return {
            "version": version,
            "closure_id": closure_id,
            "edge_id": payload.edge_id,
            "effective_at": to_iso(eff),
            "status": "open",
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


def _evaluation_to_dict(ev: Evaluation) -> dict[str, Any]:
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
