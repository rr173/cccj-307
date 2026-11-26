"""SQLite-backed event store.

All state changes are append-only events. Replaying the log up to version N
reconstructs exactly the externally observable state of version N, which is
the basis for both current decisions and historical queries.

Writers take an ``IMMEDIATE`` transaction, so every commit is serialized and
each commit produces one complete, externally visible version.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import ConflictError
from .models import (
    Closure,
    Network,
    Permit,
    Reservation,
    Snapshot,
    TripLeg,
    Window,
    Zone,
)
from .timeutil import parse_iso, to_iso, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    version     INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    effective_at TEXT NOT NULL
);
"""

# Event types ---------------------------------------------------------------
NETWORK_SET = "network_set"
NETWORK_RESERVE_CONFIGURED = "network_reserve_configured"
PERMIT_SUBMITTED = "permit_submitted"
PERMIT_APPROVED = "permit_approved"
PERMIT_REJECTED = "permit_rejected"
PERMIT_WITHDRAWN = "permit_withdrawn"
CLOSURE_STARTED = "closure_started"
CLOSURE_ENDED = "closure_ended"
RESERVATION_CONFIRMED = "reservation_confirmed"
RESERVATION_RENEWED = "reservation_renewed"


class EventStore:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    # -- connection --------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def head_version(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM events").fetchone()
            return int(row["v"])

    # -- writes ------------------------------------------------------------

    def append(
        self,
        event_type: str,
        payload: dict[str, Any],
        expected_version: int | None,
        effective_at: datetime | None = None,
    ) -> int:
        """Append one event atomically.

        When ``expected_version`` is given it must equal the current head;
        otherwise :class:`ConflictError` is raised and nothing is written.
        """
        now = utcnow()
        eff = effective_at or now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM events").fetchone()
            head = int(row["v"])
            if expected_version is not None and expected_version != head:
                conn.rollback()
                raise ConflictError(expected_version, head)
            cur = conn.execute(
                "INSERT INTO events (event_type, payload, created_at, effective_at) "
                "VALUES (?, ?, ?, ?)",
                (event_type, json.dumps(payload, separators=(",", ":")), to_iso(now), to_iso(eff)),
            )
            conn.commit()
            return int(cur.lastrowid)

    def load_events(self, at_version: int | None = None) -> list[sqlite3.Row]:
        with self._connect() as conn:
            if at_version is None:
                rows = conn.execute(
                    "SELECT * FROM events ORDER BY version"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE version <= ? ORDER BY version",
                    (at_version,),
                ).fetchall()
            return list(rows)

    # -- replay ------------------------------------------------------------

    def replay(self, at_version: int | None = None) -> Snapshot:
        rows = self.load_events(at_version)
        version = int(rows[-1]["version"]) if rows else 0
        anchor = parse_iso(rows[-1]["effective_at"]) if rows else None

        network: Network | None = None
        permits: dict[str, Permit] = {}
        closures: dict[str, Closure] = {}
        reservations: dict[str, Reservation] = {}

        for row in rows:
            etype = row["event_type"]
            payload = json.loads(row["payload"])
            effective_at = parse_iso(row["effective_at"])

            if etype == NETWORK_SET:
                network = _build_network(payload)

            elif etype == NETWORK_RESERVE_CONFIGURED:
                assert network is not None
                transit = {item["edge_id"]: int(item["minutes"]) for item in payload["reserve_edges"]}
                network = Network(
                    nodes=network.nodes,
                    edges=network.edges,
                    zones=network.zones,
                    reserve_edges=frozenset(transit),
                    transit_minutes=transit,
                )

            elif etype == PERMIT_SUBMITTED:
                permits[payload["permit_id"]] = Permit(
                    permit_id=payload["permit_id"],
                    applicant=payload["applicant"],
                    reason=payload.get("reason", ""),
                    status="pending",
                    occupations={
                        edge: [Window(parse_iso(w["start"]), parse_iso(w["end"])) for w in windows]
                        for edge, windows in payload["occupations"].items()
                    },
                    created_version=row["version"],
                )

            elif etype == PERMIT_APPROVED:
                permits[payload["permit_id"]].status = "approved"
                permits[payload["permit_id"]].decided_version = row["version"]

            elif etype == PERMIT_REJECTED:
                p = permits[payload["permit_id"]]
                p.status = "rejected"
                p.decided_version = row["version"]

            elif etype == PERMIT_WITHDRAWN:
                p = permits[payload["permit_id"]]
                p.status = "withdrawn"
                p.withdrawn_version = row["version"]
                p.withdrawn_at = effective_at

            elif etype == CLOSURE_STARTED:
                closure = Closure(
                    closure_id=payload["closure_id"],
                    edge_id=payload["edge_id"],
                    reason=payload.get("reason", ""),
                    start=effective_at,
                    end=None,
                    created_version=row["version"],
                    released_legs=payload.get("released_legs", []),
                    interruptions=payload.get("interruptions", []),
                )
                closures[closure.closure_id] = closure
                # The closure event atomically carries every itinerary it cut:
                # kept legs stay, released legs vanish, the vehicle is pinned
                # at the stop node with its ready time.
                for item in payload.get("interruptions", []):
                    r = reservations[item["reservation_id"]]
                    r.status = "interrupted"
                    r.interrupted_version = row["version"]
                    r.interrupted_at = effective_at
                    r.stop_node = item["stop_node"]
                    r.stop_arrival = parse_iso(item["stop_arrival"])
                    r.legs = [_build_leg(leg) for leg in item["kept_legs"]]
                    r.released_legs = [_build_leg(leg) for leg in item.get("released_legs", [])]

            elif etype == CLOSURE_ENDED:
                c = closures[payload["closure_id"]]
                c.end = effective_at
                c.ended_version = row["version"]

            elif etype == RESERVATION_CONFIRMED:
                reservations[payload["reservation_id"]] = _build_reservation(payload, row["version"])

            elif etype == RESERVATION_RENEWED:
                r = reservations[payload["reservation_id"]]
                r.legs = [_build_leg(leg) for leg in payload["legs"]]
                r.effective_from = parse_iso(payload["effective_from"])
                r.status = "confirmed"
                r.confirmed_version = row["version"]
                r.interrupted_version = None
                r.interrupted_at = None
                r.stop_node = None
                r.stop_arrival = None

        return Snapshot(
            version=version,
            network=network,
            permits=permits,
            closures=closures,
            reservations=reservations,
            anchor=anchor,
        )

    def list_event_rows(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT version, event_type, payload, created_at, effective_at "
                "FROM events ORDER BY version"
            ).fetchall()
            return [dict(r) for r in rows]


def _build_network(payload: dict[str, Any]) -> Network:
    edges: dict[str, tuple[str, str]] = {}
    nodes: set[str] = set()
    for e in payload["edges"]:
        eid = e["edge_id"]
        if eid in edges:
            raise ValueError(f"duplicate edge id: {eid}")
        edges[eid] = (e["from_node"], e["to_node"])
        nodes.add(e["from_node"])
        nodes.add(e["to_node"])
    for n in payload.get("nodes", []):
        nodes.add(n)

    zones: dict[str, Zone] = {}
    for z in payload["zones"]:
        zones[z["zone_id"]] = Zone(
            zone_id=z["zone_id"],
            entries=frozenset(z["entries"]),
            exits=frozenset(z["exits"]),
        )

    transit: dict[str, int] = {}
    for item in payload.get("reserve_edges", []):
        transit[item["edge_id"]] = int(item["minutes"])

    return Network(
        nodes=frozenset(nodes),
        edges=edges,
        zones=zones,
        reserve_edges=frozenset(transit),
        transit_minutes=transit,
    )


def _build_leg(leg: dict[str, Any]) -> TripLeg:
    return TripLeg(
        edge_id=leg["edge_id"],
        from_node=leg["from_node"],
        to_node=leg["to_node"],
        enter_at=parse_iso(leg["enter_at"]),
        exit_at=parse_iso(leg["exit_at"]),
    )


def _build_reservation(payload: dict[str, Any], version: int) -> Reservation:
    return Reservation(
        reservation_id=payload["reservation_id"],
        vehicle_id=payload["vehicle_id"],
        origin=payload["origin"],
        destination=payload["destination"],
        earliest_departure=parse_iso(payload["earliest_departure"]),
        latest_arrival=parse_iso(payload["latest_arrival"]),
        created_version=version,
        confirmed_version=version,
        status="confirmed",
        legs=[_build_leg(leg) for leg in payload["legs"]],
        effective_from=parse_iso(payload["effective_from"]),
    )
