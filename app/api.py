"""FastAPI application: HTTP boundary around the service layer."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Query, Response
from fastapi.responses import JSONResponse

from .errors import ConflictError, DomainError
from .schemas import (
    ClosureIn,
    DecisionIn,
    EvaluateIn,
    FinanceEnableIn,
    NetworkIn,
    PermitIn,
    ReopenIn,
    ReservationConfigIn,
    ReservationIn,
    ReservationPlanIn,
    RenewalIn,
    SettlementIn,
    VoucherIn,
    WithdrawIn,
)
from .service import Service, _reservation_to_dict as _reservation_dict
from .store import EventStore
from .timeutil import parse_iso, to_iso

DB_PATH = os.environ.get("ROAD_DB_PATH", os.path.join("data", "roadworks.db"))


def create_app(db_path: str = DB_PATH) -> FastAPI:
    app = FastAPI(
        title="Municipal Road-Occupancy Approval API",
        version="1.0.0",
        description="Event-sourced approval and emergency-closure service.",
    )
    store = EventStore(db_path)
    service = Service(store)

    @app.exception_handler(DomainError)
    async def _domain_handler(_request, exc: DomainError):
        return JSONResponse(status_code=400, content={"error": "domain_rule", "detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict_handler(_request, exc: ConflictError):
        return JSONResponse(
            status_code=409,
            content={
                "error": "version_conflict",
                "detail": str(exc),
                "expected_version": exc.expected,
                "head_version": exc.actual,
            },
        )

    @app.exception_handler(ValueError)
    async def _value_handler(_request, exc: ValueError):
        return JSONResponse(status_code=400, content={"error": "invalid_input", "detail": str(exc)})

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "head_version": store.head_version()}

    _register_routes(app, store, service)
    _register_finance_routes(app, service)
    return app


def _register_routes(app: FastAPI, store: EventStore, service: Service) -> None:
    # -- network ------------------------------------------------------------

    @app.post("/api/v1/network", status_code=201)
    def define_network(
        body: NetworkIn,
        expected_version: int = Query(..., ge=0, description="Head version this write is based on"),
    ):
        return service.set_network(body, expected_version)

    @app.post("/api/v1/network/reservations", status_code=201)
    def configure_reservations(body: ReservationConfigIn):
        """One-time: mark reservable directed edges and their travel minutes."""
        return service.configure_reservations(body)

    @app.get("/api/v1/network")
    def get_network(at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        if snap.network is None:
            return {"version": snap.version, "network": None}
        net = snap.network
        return {
            "version": snap.version,
            "network": {
                "nodes": sorted(net.nodes),
                "edges": [
                    {"edge_id": eid, "from_node": u, "to_node": v}
                    for eid, (u, v) in sorted(net.edges.items())
                ],
                "zones": [
                    {
                        "zone_id": z.zone_id,
                        "entries": sorted(z.entries),
                        "exits": sorted(z.exits),
                    }
                    for z in sorted(net.zones.values(), key=lambda z: z.zone_id)
                ],
                "reserve_edges": [
                    {"edge_id": eid, "minutes": net.transit_minutes[eid]}
                    for eid in sorted(net.reserve_edges)
                ],
                "reservable": net.reservable,
            },
        }

    # -- permits ------------------------------------------------------------

    @app.post("/api/v1/permits", status_code=201)
    def submit_permit(
        body: PermitIn,
        expected_version: int | None = Query(None, ge=0, description="Optional concurrency guard"),
    ):
        return service.submit_permit(body, expected_version)

    @app.post("/api/v1/permits/evaluate")
    def evaluate_permit(body: EvaluateIn):
        """Dry-run the approval rule without creating an event."""
        return service.evaluate_permit(body)

    @app.get("/api/v1/permits")
    def list_permits(at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        return {
            "version": snap.version,
            "permits": [
                _permit_dict(p)
                for p in sorted(snap.permits.values(), key=lambda p: p.permit_id)
            ],
        }

    @app.get("/api/v1/permits/{permit_id}")
    def get_permit(permit_id: str, at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        permit = service._get_permit(snap, permit_id)
        return {"version": snap.version, "permit": _permit_dict(permit)}

    @app.post("/api/v1/permits/{permit_id}/approve")
    def approve_permit(permit_id: str, body: DecisionIn):
        return service.approve_permit(
            permit_id, body.expected_version, body.note, body.processed_at
        )

    @app.post("/api/v1/permits/{permit_id}/reject")
    def reject_permit(permit_id: str, body: DecisionIn):
        return service.reject_permit(
            permit_id, body.expected_version, body.note, body.processed_at
        )

    @app.post("/api/v1/permits/{permit_id}/withdraw")
    def withdraw_permit(permit_id: str, body: WithdrawIn):
        return service.withdraw_permit(permit_id, body.expected_version, body.effective_at)

    # -- emergency closures -------------------------------------------------

    @app.post("/api/v1/closures", status_code=201)
    def start_closure(body: ClosureIn):
        # Emergency action bypasses approval rules but is still serialized as a
        # versioned event; expected_version guards against lost updates.
        return service.start_closure(body)

    @app.post("/api/v1/closures/{closure_id}/reopen")
    def reopen_closure(closure_id: str, body: ReopenIn):
        return service.end_closure(closure_id, body)

    @app.get("/api/v1/closures")
    def list_closures(at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        return {
            "version": snap.version,
            "closures": [
                {
                    "closure_id": c.closure_id,
                    "edge_id": c.edge_id,
                    "reason": c.reason,
                    "start": to_iso(c.start),
                    "end": None if c.end is None else to_iso(c.end),
                    "status": "open" if c.end is None else "ended",
                    "created_version": c.created_version,
                    "ended_version": c.ended_version,
                    "interrupted_reservations": [
                        {
                            "reservation_id": item["reservation_id"],
                            "stop_node": item["stop_node"],
                            "stop_arrival": item["stop_arrival"],
                        }
                        for item in c.interruptions
                    ],
                }
                for c in sorted(snap.closures.values(), key=lambda c: c.created_version)
            ],
        }

    # -- rescue-vehicle reservations ----------------------------------------

    @app.post("/api/v1/reservations/plan")
    def plan_reservation(body: ReservationPlanIn):
        """Dry run: earliest feasible itinerary, nothing is reserved."""
        return service.plan_reservation(body)

    @app.post("/api/v1/reservations")
    def create_reservation(body: ReservationIn, response: Response):
        """Book the earliest feasible itinerary. No feasible trip => no occupancy.

        201 when a reservation is recorded; 200 when no journey works (nothing
        is written and the head version is returned unchanged).
        """
        result = service.create_reservation(body)
        response.status_code = 201 if result["confirmed"] else 200
        return result

    @app.get("/api/v1/reservations")
    def list_reservations(at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        return {
            "version": snap.version,
            "reservations": [
                _reservation_dict(r)
                for r in sorted(snap.reservations.values(), key=lambda r: r.created_version)
            ],
        }

    @app.get("/api/v1/reservations/{reservation_id}")
    def get_reservation(reservation_id: str, at_version: int | None = Query(None, ge=0)):
        snap = service.snapshot(at_version)
        if reservation_id not in snap.reservations:
            raise DomainError(f"reservation {reservation_id} not found")
        return {"version": snap.version, "reservation": _reservation_dict(snap.reservations[reservation_id])}

    @app.post("/api/v1/reservations/{reservation_id}/renew")
    def renew_reservation(reservation_id: str, body: RenewalIn, response: Response):
        """Re-book an interrupted itinerary from its stop node.

        201 on success; 200 when no journey works (the interruption is kept).
        """
        result = service.renew_reservation(reservation_id, body)
        response.status_code = 201 if result["confirmed"] else 200
        return result

    # -- coordination and status --------------------------------------------

    @app.get("/api/v1/coordination")
    def coordination(
        at_version: int | None = Query(None, ge=0, description="Recorded version to judge against"),
        as_of: datetime | None = Query(None, description="Judgment anchor (defaults to version time)"),
    ):
        anchor = parse_iso(as_of.isoformat()) if as_of is not None else None
        return service.coordination(at_version, anchor)

    @app.get("/api/v1/status/blocked")
    def blocked_now(
        at_version: int | None = Query(None, ge=0),
        as_of: datetime | None = Query(None),
    ):
        anchor = parse_iso(as_of.isoformat()) if as_of is not None else None
        return service.blocked_now(at_version, anchor)

    # -- event log / versions ------------------------------------------------

    @app.get("/api/v1/versions/head")
    def head_version():
        return {"head_version": store.head_version()}

    @app.get("/api/v1/versions/events")
    def list_events():
        return {"events": store.list_event_rows()}


def _register_finance_routes(app: FastAPI, service: Service) -> None:
    """Finance endpoints: enable, vouchers, settlement, and read models."""

    @app.post("/api/v1/finance/enable", status_code=201)
    def enable_finance(body: FinanceEnableIn):
        """One-time: set the per-road daily rate. Earlier permits are not billed."""
        return service.enable_finance(body)

    @app.post("/api/v1/finance/vouchers", status_code=201)
    def post_voucher(body: VoucherIn, response: Response):
        """Post a deposit, subsidy grant, or cash refund voucher.

        201 for a new voucher; 200 when an identical voucher is retried.
        """
        result = service.post_voucher(body)
        response.status_code = 200 if result.get("duplicate") else 201
        return result

    @app.get("/api/v1/finance/vouchers")
    def list_vouchers(
        applicant: str | None = Query(None),
        at_version: int | None = Query(None, ge=0),
    ):
        snap = service.snapshot(at_version)
        return {
            "version": snap.version,
            "vouchers": [
                {
                    "voucher_id": v.voucher_id,
                    "kind": v.kind,
                    "applicant": v.applicant,
                    "amount": v.amount,
                    "created_version": v.created_version,
                    "edges": v.payload.get("edges", []),
                    "coverage_start_day": v.payload.get("coverage_start_day"),
                    "coverage_end_day": v.payload.get("coverage_end_day"),
                    "fund_id": _fund_id_for_voucher(snap, v),
                }
                for v in sorted(
                    snap.vouchers.values(), key=lambda v: v.created_version
                )
                if applicant is None or v.applicant == applicant
            ],
        }

    @app.post("/api/v1/finance/settlements")
    def settle(body: SettlementIn, response: Response):
        """Settle one applicant through an ended UTC day (inclusive)."""
        result = service.settle(body)
        response.status_code = 201 if result.get("created") else 200
        return result

    @app.get("/api/v1/finance/bills")
    def list_bills(
        applicant: str = Query(..., min_length=1),
        at_version: int | None = Query(None, ge=0),
    ):
        return service.bills(applicant, at_version)

    @app.get("/api/v1/finance/bills/{bill_id}")
    def get_bill(
        bill_id: str,
        applicant: str = Query(..., min_length=1),
        at_version: int | None = Query(None, ge=0),
    ):
        return service.bill(applicant, bill_id, at_version)

    @app.get("/api/v1/finance/status")
    def finance_status(
        applicant: str = Query(..., min_length=1),
        at_version: int | None = Query(None, ge=0),
    ):
        """Balances: funds, remaining cash/subsidy, refundable cash, unbilled."""
        return service.finance_status(applicant, at_version)


def _fund_id_for_voucher(snap, voucher):
    if voucher.kind == "refund":
        return None
    for fund in snap.funds.values():
        if fund.voucher_id == voucher.voucher_id:
            return fund.fund_id
    return None
# -- serializers ------------------------------------------------------------


def _permit_dict(p) -> dict[str, Any]:
    return {
        "permit_id": p.permit_id,
        "applicant": p.applicant,
        "reason": p.reason,
        "status": p.status,
        "created_version": p.created_version,
        "decided_version": p.decided_version,
        "withdrawn_version": p.withdrawn_version,
        "withdrawn_at": None if p.withdrawn_at is None else to_iso(p.withdrawn_at),
        "occupations": {
            edge: [{"start": to_iso(w.start), "end": to_iso(w.end)} for w in windows]
            for edge, windows in sorted(p.occupations.items())
        },
        "active_occupations": {
            edge: [{"start": to_iso(w.start), "end": to_iso(w.end)} for w in windows]
            for edge, windows in sorted(p.active_windows().items())
        },
    }


# Module-level ASGI application (uses ROAD_DB_PATH or the default data dir).
app = create_app()
