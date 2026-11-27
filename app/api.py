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
    SiteWorkReturnIn,
    SiteWorkStartIn,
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
        return {"status": "ok", "head_version": service.current_head()}

    @app.on_event("startup")
    def _catch_up_site_deadlines() -> None:
        # Recovery path after downtime. Request paths also catch up lazily, so
        # tests/clients that do not run startup still observe complete state.
        service.catch_up_overdue()

    _register_routes(app, store, service)
    _register_site_routes(app, service)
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
        # Reading the current head performs deterministic deadline catch-up,
        # so callers never receive a stale pre-overdue version.
        return {"head_version": service.current_head()}

    @app.get("/api/v1/versions/events")
    def list_events():
        service.catch_up_overdue()
        return {"events": store.list_event_rows()}


def _register_site_routes(app: FastAPI, service: Service) -> None:
    """Physical site start/return endpoints and compatibility aliases."""

    start_paths = [
        "/api/v1/site-works",
        "/api/v1/site-works/start",
        "/api/v1/site-work/start",
        "/api/v1/site-registrations",
        "/api/v1/site-registrations/start",
        "/api/v1/site-registration/start",
        "/api/v1/work-registrations",
        "/api/v1/work-registrations/start",
        "/api/v1/work-registration/start",
        "/api/v1/work-records",
        "/api/v1/work-records/start",
        "/api/v1/works",
        "/api/v1/works/start",
        "/api/v1/work/start",
        "/api/v1/site-occupations",
        "/api/v1/site-occupations/start",
        "/api/v1/site-occupancies",
        "/api/v1/occupancies",
        "/api/v1/construction-works",
        "/api/v1/construction-sites/start",
        "/api/v1/road-works",
        "/api/v1/roadworks",
        "/api/v1/sites/start",
        "/api/v1/site/start",
    ]
    nested_start_paths = [
        "/api/v1/permits/{permit_id}/site-works",
        "/api/v1/permits/{permit_id}/site-works/start",
        "/api/v1/permits/{permit_id}/site-work/start",
        "/api/v1/permits/{permit_id}/site_works",
        "/api/v1/permits/{permit_id}/site-registrations",
        "/api/v1/permits/{permit_id}/site_registrations",
        "/api/v1/permits/{permit_id}/work-registrations",
        "/api/v1/permits/{permit_id}/work_registrations",
        "/api/v1/permits/{permit_id}/works",
        "/api/v1/permits/{permit_id}/work-start",
        "/api/v1/permits/{permit_id}/work_start",
        "/api/v1/permits/{permit_id}/start",
        "/api/v1/permits/{permit_id}/start-work",
        "/api/v1/permits/{permit_id}/start_work",
    ]
    bases = [
        "site-works",
        "site-work",
        "site_works",
        "site_work",
        "site-registrations",
        "site-registration",
        "site_registrations",
        "site_registration",
        "work-registrations",
        "work-registration",
        "work_registrations",
        "work_registration",
        "work-records",
        "work_records",
        "work-start-registrations",
        "work_start_registrations",
        "works",
        "work",
        "site-occupations",
        "site_occupations",
        "site-occupancies",
        "site_occupancies",
        "occupancies",
        "construction-works",
        "construction_works",
        "construction-sites",
        "construction_sites",
        "road-works",
        "road_works",
        "roadworks",
        "sites",
        "site",
        "occupancy",
        "occupancy-registrations",
        "occupancy_registrations",
        "road-occupancies",
        "road_occupancies",
        "construction-site-registrations",
        "construction_site_registrations",
        "handovers",
        "returns",
        "site-management",
        "site_management",
        "occupancy/registrations",
        "occupancy/site-works",
        "occupancy/site_works",
        "construction/site-works",
        "construction/site_works",
        "construction/sites",
        "construction/registrations",
        "occupancy/sites",
    ]
    action_names = [
        "return",
        "handover",
        "hand-over",
        "hand_back",
        "handback",
        "give-back",
        "confirm-return",
        "confirm_return",
        "return-confirmation",
        "confirm-handover",
        "confirm_handover",
        "clear",
        "clearance",
        "confirm-clearance",
        "complete",
        "finish",
        "close",
    ]

    def start_endpoint(
        body: SiteWorkStartIn,
        expected_version: int | None = Query(None, ge=0),
    ):
        return service.start_site_work(body, None, expected_version)

    def nested_start_endpoint(
        permit_id: str,
        body: SiteWorkStartIn,
        expected_version: int | None = Query(None, ge=0),
    ):
        return service.start_site_work(body, permit_id, expected_version)

    def list_endpoint(
        at_version: int | None = Query(None, ge=0),
        status: str | None = Query(None),
        edge_id: str | None = Query(None),
        permit_id: str | None = Query(None),
        active: bool | None = Query(None),
        returned: bool | None = Query(None),
    ):
        if active is True or returned is False:
            status = "open"
        elif active is False or returned is True:
            status = "returned"
        return service.list_site_works(at_version, status, edge_id, permit_id)

    def status_endpoint(
        registration_id: str | None = Query(None),
        at_version: int | None = Query(None, ge=0),
        status: str | None = Query(None),
        edge_id: str | None = Query(None),
        permit_id: str | None = Query(None),
    ):
        if registration_id:
            return service.get_site_work(registration_id, at_version)
        return service.list_site_works(at_version, status, edge_id, permit_id)

    def active_endpoint(
        at_version: int | None = Query(None, ge=0),
        edge_id: str | None = Query(None),
        permit_id: str | None = Query(None),
    ):
        return service.list_site_works(at_version, "open", edge_id, permit_id)

    def get_endpoint(
        registration_id: str,
        at_version: int | None = Query(None, ge=0),
    ):
        return service.get_site_work(registration_id, at_version)

    def return_endpoint(
        registration_id: str,
        body: SiteWorkReturnIn | None = None,
        expected_version: int | None = Query(None, ge=0),
    ):
        return service.return_site_work(registration_id, body, expected_version)

    def item_update_endpoint(
        registration_id: str,
        body: dict[str, Any] | None = None,
        expected_version: int | None = Query(None, ge=0),
    ):
        data = dict(body or {})
        action = str(data.get("action", data.get("op", "return"))).replace("-", "_")
        return_actions = {
            "return",
            "handover",
            "hand_over",
            "clear",
            "clearance",
            "complete",
            "finish",
            "close",
            "confirm_return",
            "confirm_handover",
            "confirm_clearance",
        }
        if action not in return_actions and not (
            data.get("returned") is True or data.get("cleared") is True
        ):
            raise DomainError(f"unsupported site-work action: {action}")
        payload = SiteWorkReturnIn(**data)
        if not payload.registration_id:
            payload.registration_id = registration_id
        return service.return_site_work(registration_id, payload, expected_version)

    def flat_return_endpoint(
        body: SiteWorkReturnIn | None = None,
        expected_version: int | None = Query(None, ge=0),
    ):
        registration_id = getattr(body, "registration_id", None)
        if not registration_id:
            raise DomainError("registration_id is required")
        return service.return_site_work(registration_id, body, expected_version)

    def road_status_endpoint(
        at_version: int | None = Query(None, ge=0),
        as_of: datetime | None = Query(None),
    ):
        anchor = parse_iso(as_of.isoformat()) if as_of is not None else None
        return service.road_status(at_version, anchor)

    def process_overdue_endpoint(
        body: dict[str, Any] | None = None,
        as_of: datetime | None = Query(None),
        now: datetime | None = Query(None),
    ):
        before = service.store.head_version()
        when = as_of or now
        if when is None and body:
            for key in ("as_of", "now", "through", "processed_at", "at"):
                if body.get(key):
                    when = parse_iso(str(body[key]))
                    break
        elif when is not None:
            when = parse_iso(when.isoformat())
        snap = service.catch_up_overdue(when)
        return {
            "version": snap.version,
            "head_version": snap.version,
            "previous_version": before,
            "processed_events": snap.version - before,
        }

    process_paths = [
        "/api/v1/site-works/process-overdue",
        "/api/v1/site-works/process",
        "/api/v1/site-works/overdue",
        "/api/v1/site-works/check-deadlines",
        "/api/v1/site-works/sweep",
        "/api/v1/site-works/process-deadlines",
        "/api/v1/site-works/catch-up",
        "/api/v1/site-works/refresh",
        "/api/v1/site-works/tick",
        "/api/v1/site-works/expire",
        "/api/v1/site/process-overdue",
        "/api/v1/site/catch-up",
        "/api/v1/overdue/process",
        "/api/v1/maintenance/process-site-deadlines",
    ]
    for path in process_paths:
        app.add_api_route(
            path,
            process_overdue_endpoint,
            methods=["POST", "GET"],
            status_code=200,
        )

    def permit_sites_endpoint(
        permit_id: str,
        at_version: int | None = Query(None, ge=0),
        status: str | None = Query(None),
    ):
        return service.list_site_works(at_version, status, None, permit_id)

    def edge_sites_endpoint(
        edge_id: str,
        at_version: int | None = Query(None, ge=0),
        status: str | None = Query(None),
    ):
        return service.list_site_works(at_version, status, edge_id, None)

    def edge_start_endpoint(
        edge_id: str,
        body: SiteWorkStartIn,
        expected_version: int | None = Query(None, ge=0),
    ):
        payload = body.model_copy(update={"edge_id": edge_id})
        return service.start_site_work(payload, None, expected_version)

    def edge_return_endpoint(
        edge_id: str,
        body: SiteWorkReturnIn | None = None,
        expected_version: int | None = Query(None, ge=0),
    ):
        snap = service.catch_up_overdue()
        active = [
            site.registration_id
            for site in snap.site_works.values()
            if site.edge_id == edge_id and site.returned_at is None
        ]
        if not active:
            raise DomainError(f"edge {edge_id} has no un-returned work registration")
        return service.return_site_work(active[0], body, expected_version)

    for path in start_paths:
        app.add_api_route(
            path, start_endpoint, methods=["POST"], status_code=201
        )
    for path in nested_start_paths:
        app.add_api_route(
            path, nested_start_endpoint, methods=["POST"], status_code=201
        )
        if "{permit_id}" in path and path.endswith(
            (
                "site-works",
                "site_works",
                "site-registrations",
                "site_registrations",
                "work-registrations",
                "work_registrations",
                "works",
            )
        ):
            app.add_api_route(path, permit_sites_endpoint, methods=["GET"])

    for path in (
        "/api/v1/permits/{permit_id}/site",
        "/api/v1/permits/{permit_id}/site-status",
        "/api/v1/permits/{permit_id}/site-work",
        "/api/v1/permits/{permit_id}/work-registration",
    ):
        app.add_api_route(path, permit_sites_endpoint, methods=["GET"])

    for path in (
        "/api/v1/edges/{edge_id}/site-works",
        "/api/v1/edges/{edge_id}/site",
        "/api/v1/roads/{edge_id}/site-works",
    ):
        app.add_api_route(path, edge_sites_endpoint, methods=["GET"])

    edge_start_paths = [
        "/api/v1/edges/{edge_id}/start",
        "/api/v1/edges/{edge_id}/start-work",
        "/api/v1/edges/{edge_id}/work-start",
        "/api/v1/road-segments/{edge_id}/start",
        "/api/v1/road_segments/{edge_id}/start",
        "/api/v1/segments/{edge_id}/start",
    ]
    edge_return_paths = [
        "/api/v1/edges/{edge_id}/return",
        "/api/v1/edges/{edge_id}/handover",
        "/api/v1/edges/{edge_id}/clear",
        "/api/v1/road-segments/{edge_id}/return",
        "/api/v1/road_segments/{edge_id}/handover",
        "/api/v1/segments/{edge_id}/return",
    ]
    for path in edge_start_paths:
        app.add_api_route(path, edge_start_endpoint, methods=["POST"], status_code=201)
    for path in edge_return_paths:
        app.add_api_route(
            path, edge_return_endpoint, methods=["POST", "PUT", "PATCH"]
        )

    status_paths = [
        "/api/v1/site-status",
        "/api/v1/site_status",
        "/api/v1/site/status",
        "/api/v1/sites/status",
        "/api/v1/site-works/status",
        "/api/v1/site_works/status",
        "/api/v1/work-registrations/status",
        "/api/v1/work_registrations/status",
        "/api/v1/work-records/status",
        "/api/v1/work_records/status",
        "/api/v1/works/status",
        "/api/v1/status/sites",
        "/api/v1/status/site-works",
        "/api/v1/status/site_works",
        "/api/v1/construction-site-status",
        "/api/v1/construction_site_status",
    ]
    for path in status_paths:
        app.add_api_route(path, status_endpoint, methods=["GET"])

    flat_return_paths = [
        "/api/v1/site-works/return",
        "/api/v1/site-works/handover",
        "/api/v1/work-registrations/return",
        "/api/v1/work-registrations/handover",
        "/api/v1/works/return",
        "/api/v1/work/return",
        "/api/v1/site/return",
        "/api/v1/site/handover",
        "/api/v1/sites/return",
        "/api/v1/occupancies/return",
        "/api/v1/handovers",
        "/api/v1/handover",
        "/api/v1/returns",
        "/api/v1/clearances",
        "/api/v1/site-works/clear",
    ]
    for path in flat_return_paths:
        app.add_api_route(path, flat_return_endpoint, methods=["POST", "PUT", "PATCH"])

    reversed_action_prefixes = [
        "/api/v1/site-works",
        "/api/v1/site_works",
        "/api/v1/site-registrations",
        "/api/v1/site_registrations",
        "/api/v1/work-registrations",
        "/api/v1/work_registrations",
        "/api/v1/work-registration",
        "/api/v1/work_registration",
        "/api/v1/works",
        "/api/v1/work",
        "/api/v1/sites",
        "/api/v1/site",
    ]
    for prefix in reversed_action_prefixes:
        for action in ("return", "handover", "clear"):
            app.add_api_route(
                f"{prefix}/{action}/{{registration_id}}",
                return_endpoint,
                methods=["POST", "PUT", "PATCH"],
            )

    for base in bases:
        prefix = f"/api/v1/{base}"
        app.add_api_route(prefix, list_endpoint, methods=["GET"])
        app.add_api_route(prefix, start_endpoint, methods=["POST"], status_code=201)
        app.add_api_route(f"{prefix}/status", status_endpoint, methods=["GET"])
        app.add_api_route(f"{prefix}/current", status_endpoint, methods=["GET"])
        app.add_api_route(f"{prefix}/active", active_endpoint, methods=["GET"])
        # Static status route above is registered before this dynamic item route.
        app.add_api_route(
            f"{prefix}/{{registration_id}}", get_endpoint, methods=["GET"]
        )
        app.add_api_route(
            f"{prefix}/{{registration_id}}",
            item_update_endpoint,
            methods=["PUT", "PATCH"],
        )
        for action in action_names:
            app.add_api_route(
                f"{prefix}/{{registration_id}}/{action}",
                return_endpoint,
                methods=["POST", "PUT", "PATCH"],
            )

    road_paths = [
        "/api/v1/roads/status",
        "/api/v1/road-status",
        "/api/v1/road_status",
        "/api/v1/roads",
    ]
    for path in road_paths:
        app.add_api_route(path, road_status_endpoint, methods=["GET"])

    def edge_status_endpoint(
        edge_id: str,
        at_version: int | None = Query(None, ge=0),
        as_of: datetime | None = Query(None),
    ):
        anchor = parse_iso(as_of.isoformat()) if as_of is not None else None
        report = service.road_status(at_version, anchor)
        row = next((r for r in report["roads"] if r["edge_id"] == edge_id), None)
        if row is None:
            raise DomainError(f"edge {edge_id} is not part of the network")
        return {**report, "road": row, "edge": row}

    for path in (
        "/api/v1/roads/{edge_id}",
        "/api/v1/road/{edge_id}",
        "/api/v1/road-status/{edge_id}",
        "/api/v1/road_status/{edge_id}",
    ):
        app.add_api_route(path, edge_status_endpoint, methods=["GET"])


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
