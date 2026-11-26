"""Rescue-vehicle travel reservations: booking, conflicts, interruption, renewal."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.api import create_app

from tests.conftest import iso


def _reservations(client):
    return client.get("/api/v1/reservations").json()["reservations"]


def _by_id(client, rid):
    return client.get(f"/api/v1/reservations/{rid}").json()["reservation"]


def _head(client):
    return client.get("/api/v1/versions/head").json()["head_version"]


def _occ(edge: str, start: str, end: str):
    return {"edge_id": edge, "windows": [{"start": start, "end": end}]}


# ---------------------------------------------------------------------------
# Configuration lifecycle
# ---------------------------------------------------------------------------


def test_existing_network_endpoints_work_before_config(client, network_payload):
    assert client.post("/api/v1/network?expected_version=0", json=network_payload).status_code == 201
    assert client.get("/api/v1/network").json()["network"]["reservable"] is False
    # Reservations require the configuration.
    r = client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(client),
            "vehicle_id": "v1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": iso(8),
            "latest_arrival": iso(12),
        },
    )
    assert r.status_code == 400
    assert "reservation travel times" in r.json()["detail"]


def test_configure_then_frozen(client, network_payload):
    assert client.post("/api/v1/network?expected_version=0", json=network_payload).status_code == 201
    r = client.post(
        "/api/v1/network/reservations",
        json={
            "expected_version": _head(client),
            "reserve_edges": [
                {"edge_id": "e1", "minutes": 5},
                {"edge_id": "e2", "minutes": 7},
            ],
        },
    )
    assert r.status_code == 201, r.text
    net = client.get("/api/v1/network").json()["network"]
    assert net["reservable"] is True
    assert {e["edge_id"]: e["minutes"] for e in net["reserve_edges"]} == {"e1": 5, "e2": 7}

    # Replacing the network is refused, and so is re-configuring the durations.
    r = client.post(f"/api/v1/network?expected_version={_head(client)}", json=network_payload)
    assert r.status_code == 400
    again = client.post(
        "/api/v1/network/reservations",
        json={"expected_version": _head(client), "reserve_edges": [{"edge_id": "e1", "minutes": 9}]},
    )
    assert again.status_code == 400
    assert "cannot be changed" in again.json()["detail"]


def test_reserve_edge_validation(client, network_payload):
    client.post("/api/v1/network?expected_version=0", json=network_payload)
    bad = client.post(
        "/api/v1/network/reservations",
        json={"expected_version": _head(client), "reserve_edges": [{"edge_id": "nope", "minutes": 3}]},
    )
    assert bad.status_code == 400
    zero = client.post(
        "/api/v1/network/reservations",
        json={"expected_version": _head(client), "reserve_edges": [{"edge_id": "e1", "minutes": 0}]},
    )
    assert zero.status_code == 422


def _config(client):
    client.post(
        "/api/v1/network/reservations",
        json={
            "expected_version": _head(client),
            "reserve_edges": [
                {"edge_id": "e1", "minutes": 5},
                {"edge_id": "e2", "minutes": 10},
                {"edge_id": "e3", "minutes": 2},
                {"edge_id": "e4", "minutes": 2},
            ],
        },
    )


# ---------------------------------------------------------------------------
# Booking and time-respecting earliest arrival
# ---------------------------------------------------------------------------


def test_book_earliest_itinerary(seeded_client):
    _config(seeded_client)
    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(seeded_client),
            "vehicle_id": "medic-1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": iso(8),
            "latest_arrival": iso(10),
            "requested_at": iso(7),
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["confirmed"] is True
    legs = body["reservation"]["legs"]
    # Two paths: e1+e2 = 15 min; e1+e3+e4 = 9 min -> choose the latter.
    assert [leg["edge_id"] for leg in legs] == ["e1", "e3", "e4"]
    assert legs[0]["enter_at"] == iso(8) and legs[0]["exit_at"] == "2026-12-01T08:05:00Z"
    assert legs[1]["enter_at"] == "2026-12-01T08:05:00Z"
    assert body["reservation"]["arrival_at"] == "2026-12-01T08:09:00Z"


def test_travel_blocked_by_approved_construction(seeded_client):
    _config(seeded_client)
    # Approve an e2 occupation; the shortcut is e3+e4 so this does not matter.
    p = seeded_client.post(
        "/api/v1/permits",
        json={"applicant": "b", "occupations": [_occ("e3", iso(8), iso(12))]},
    ).json()
    assert seeded_client.post(
        f"/api/v1/permits/{p['permit_id']}/approve", json={"expected_version": _head(seeded_client)}
    ).json()["approved"] is True

    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(seeded_client),
            "vehicle_id": "medic-1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": iso(8),
            "latest_arrival": iso(12),
            "requested_at": iso(7),
        },
    )
    body = r.json()
    assert body["confirmed"] is True
    assert [leg["edge_id"] for leg in body["reservation"]["legs"]] == ["e1", "e2"]


def test_no_feasible_itinerary_reserves_nothing(seeded_client):
    _config(seeded_client)
    head_before = _head(seeded_client)
    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": head_before,
            "vehicle_id": "medic-1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": "2026-12-01T08:00:00Z",
            "latest_arrival": "2026-12-01T08:05:00Z",
            "requested_at": iso(7),
        },
    )
    assert r.status_code == 200
    assert r.json()["confirmed"] is False
    assert r.json()["reservation"] is None
    assert _head(seeded_client) == head_before
    assert _reservations(seeded_client) == []


def test_no_waiting_inside_a_leg_and_whole_minute_entry(seeded_client):
    _config(seeded_client)
    # earliest_departure with seconds is rounded up to the next whole minute.
    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(seeded_client),
            "vehicle_id": "medic-1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": "2026-12-01T08:00:30Z",
            "latest_arrival": iso(10),
            "requested_at": iso(7),
        },
    )
    legs = r.json()["reservation"]["legs"]
    assert legs[0]["enter_at"] == "2026-12-01T08:01:00Z"


def test_cannot_depart_before_requested_at(seeded_client):
    _config(seeded_client)
    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(seeded_client),
            "vehicle_id": "medic-1",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": iso(8),
            "latest_arrival": iso(10),
            "requested_at": iso(9),
        },
    )
    assert r.json()["reservation"]["departure_at"] == iso(9)


def test_naive_datetime_rejected(seeded_client):
    _config(seeded_client)
    r = seeded_client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(seeded_client),
            "vehicle_id": "v",
            "origin": "n1",
            "destination": "n3",
            "earliest_departure": "2026-12-01T08:00:00",
            "latest_arrival": iso(10),
        },
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Linear corridor used by the conflict / interruption scenarios
#
#   L1: p --a(5)--> q --b(5)--> r --c(5)--> s      (destination s)
#   L2: p --x(2)--> y --done                    (short branch, unused)
# ---------------------------------------------------------------------------

LINE = {
    "nodes": ["p", "q", "r", "s", "y"],
    "edges": [
        {"edge_id": "a", "from_node": "p", "to_node": "q"},
        {"edge_id": "b", "from_node": "q", "to_node": "r"},
        {"edge_id": "c", "from_node": "r", "to_node": "s"},
        # long redundant branch, keeps permit approvals feasible
        {"edge_id": "x", "from_node": "p", "to_node": "y"},
        {"edge_id": "w", "from_node": "y", "to_node": "s"},
    ],
    "zones": [{"zone_id": "Z", "entries": ["p"], "exits": ["s"]}],
}


def _line_client(tmp_path):
    app = create_app(str(tmp_path / "line.db"))
    client = TestClient(app)
    assert client.post("/api/v1/network?expected_version=0", json=LINE).status_code == 201
    r = client.post(
        "/api/v1/network/reservations",
        json={
            "expected_version": _head(client),
            "reserve_edges": [
                {"edge_id": "a", "minutes": 5},
                {"edge_id": "b", "minutes": 5},
                {"edge_id": "c", "minutes": 5},
                {"edge_id": "x", "minutes": 2},
                {"edge_id": "w", "minutes": 40},
            ],
        },
    )
    assert r.status_code == 201, r.text
    return client


def _book(client, vehicle="v1", origin="p", destination="s", depart=iso(8), arrive=iso(12)):
    r = client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(client),
            "vehicle_id": vehicle,
            "origin": origin,
            "destination": destination,
            "earliest_departure": depart,
            "latest_arrival": arrive,
            "requested_at": iso(7),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_reservation_blocks_other_vehicles(tmp_path):
    client = _line_client(tmp_path)
    first = _book(client, vehicle="v1")
    assert first["confirmed"] is True
    # Same corridor, overlapping request: the second trip must wait for the
    # first to clear every leg, or route around it.
    second = client.post(
        "/api/v1/reservations",
        json={
            "expected_version": _head(client),
            "vehicle_id": "v2",
            "origin": "p",
            "destination": "s",
            "earliest_departure": iso(8),
            "latest_arrival": iso(12),
            "requested_at": iso(7),
        },
    ).json()
    assert second["confirmed"] is True
    legs = second["reservation"]["legs"]
    first_legs = first["reservation"]["legs"]
    for a in first_legs:
        for b in legs:
            if a["edge_id"] == b["edge_id"]:
                assert a["exit_at"] <= b["enter_at"] or b["exit_at"] <= a["enter_at"]


def test_construction_overlapping_live_reservation_rejected(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    # The trip occupies a [08:00,08:05), b [08:05,08:10), c [08:10,08:15).
    p = client.post(
        "/api/v1/permits",
        json={"applicant": "builder", "occupations": [_occ("b", "2026-12-01T08:06:00Z", iso(9))]},
    ).json()
    processed = "2026-12-01T08:00:00Z"
    r = client.post(
        f"/api/v1/permits/{p['permit_id']}/approve",
        json={"expected_version": _head(client), "processed_at": processed},
    )
    body = r.json()
    assert body["approved"] is False
    conflicts = body["reservation_conflicts"]
    assert len(conflicts) == 1
    c = conflicts[0]
    assert c["reservation_id"] == rid
    assert c["edge_id"] == "b"
    assert (c["start"], c["end"]) == ("2026-12-01T08:06:00Z", "2026-12-01T08:10:00Z")
    # Nothing was approved.
    assert _by_id(client, rid)["status"] == "confirmed"


def test_construction_after_reservation_finished_is_fine(tmp_path):
    client = _line_client(tmp_path)
    _book(client)
    p = client.post(
        "/api/v1/permits",
        json={"applicant": "builder", "occupations": [_occ("b", iso(9), iso(10))]},
    ).json()
    r = client.post(
        f"/api/v1/permits/{p['permit_id']}/approve",
        json={"expected_version": _head(client), "processed_at": iso(8)},
    ).json()
    assert r["approved"] is True


def test_closure_interrupts_trip_and_keeps_entered_legs(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]

    # Closure of b filed at 08:04: only leg a has been entered; b has not
    # started and intersects the closure, so b is cut together with c.
    r = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:08:00Z",
            "processed_at": "2026-12-01T08:04:00Z",
        },
    )
    assert r.status_code == 201, r.text
    interruption = r.json()["interrupted_reservations"]
    assert len(interruption) == 1
    assert interruption[0]["reservation_id"] == rid
    assert interruption[0]["stop_node"] == "q"
    assert interruption[0]["stop_arrival"] == "2026-12-01T08:05:00Z"
    assert [leg["edge_id"] for leg in interruption[0]["released_legs"]] == ["b", "c"]

    after = _by_id(client, rid)
    assert after["status"] == "interrupted"
    assert [leg["edge_id"] for leg in after["legs"]] == ["a"]
    assert after["stop_node"] == "q"

    # History: at the version just before the closure the trip is intact.
    events = client.get("/api/v1/versions/events").json()["events"]
    closure_version = next(e["version"] for e in events if e["event_type"] == "closure_started")
    before = client.get(f"/api/v1/reservations/{rid}?at_version={closure_version - 1}").json()
    assert before["reservation"]["status"] == "confirmed"
    assert [leg["edge_id"] for leg in before["reservation"]["legs"]] == ["a", "b", "c"]


def test_first_leg_interruption_stops_at_origin(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    # Closure of a filed before departure (processing at 07:59, departure 08:00).
    r = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "a",
            "expected_version": _head(client),
            "effective_at": iso(8),
            "processed_at": "2026-12-01T07:59:00Z",
        },
    )
    item = r.json()["interrupted_reservations"][0]
    assert item["stop_node"] == "p"
    after = _by_id(client, rid)
    assert after["status"] == "interrupted"
    assert after["legs"] == []
    assert after["stop_node"] == "p"


def test_renewal_from_stop_after_closure_cleared(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    cl = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:08:00Z",
            "processed_at": "2026-12-01T08:04:00Z",
        },
    ).json()

    # Renew while b is still closed -> fails, state unchanged.
    head_before = _head(client)
    failed = client.post(
        f"/api/v1/reservations/{rid}/renew",
        json={"expected_version": head_before, "requested_at": "2026-12-01T08:06:00Z"},
    ).json()
    assert failed["confirmed"] is False
    assert _by_id(client, rid)["status"] == "interrupted"
    assert _head(client) == head_before

    # Reopen at 08:12 then renew from q: b [08:12,08:17), c [08:17,08:22).
    client.post(
        f"/api/v1/closures/{cl['closure_id']}/reopen",
        json={"expected_version": _head(client), "effective_at": "2026-12-01T08:12:00Z"},
    )
    ok = client.post(
        f"/api/v1/reservations/{rid}/renew",
        json={"expected_version": _head(client), "requested_at": "2026-12-01T08:06:00Z"},
    ).json()
    assert ok["confirmed"] is True
    renewed = ok["reservation"]
    # Same reservation id continues from the stop node.
    assert renewed["reservation_id"] == rid
    assert renewed["status"] == "confirmed"
    # The record keeps its original origin; the legs resume at the stop node.
    assert renewed["origin"] == "p" and renewed["destination"] == "s"
    assert [leg["edge_id"] for leg in renewed["legs"]] == ["b", "c"]
    assert renewed["legs"][0]["from_node"] == "q"
    assert renewed["legs"][0]["enter_at"] == "2026-12-01T08:12:00Z"
    assert _by_id(client, rid)["status"] == "confirmed"


def test_renewal_respects_original_deadline(tmp_path):
    client = _line_client(tmp_path)
    # Deadline 08:16: after the stop at 08:10 the remaining c needs 5 minutes,
    # so it only fits if renewal processing is at or before 08:11.
    booked = _book(client, arrive="2026-12-01T08:16:00Z")
    rid = booked["reservation"]["reservation_id"]
    client.post(
        "/api/v1/closures",
        json={
            "edge_id": "c",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:11:00Z",
            "processed_at": "2026-12-01T08:07:00Z",
        },
    )
    # Stop is at r (08:10). c [08:10,08:15) overlaps the closure [08:11,..) so c
    # is released. Renewal at 08:12 cannot finish by 08:16.
    late = client.post(
        f"/api/v1/reservations/{rid}/renew",
        json={"expected_version": _head(client), "requested_at": "2026-12-01T08:12:00Z"},
    ).json()
    assert late["confirmed"] is False


def test_closure_does_not_restore_released_segments_on_reopen(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    cl = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "c",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:11:00Z",
            "processed_at": "2026-12-01T08:07:00Z",
        },
    ).json()
    # c [08:10,08:15) intersects [08:11,..), it has not been entered at 08:07
    # -> released; stop node is r.
    assert _by_id(client, rid)["stop_node"] == "r"
    client.post(
        f"/api/v1/closures/{cl['closure_id']}/reopen",
        json={"expected_version": _head(client), "effective_at": "2026-12-01T08:12:00Z"},
    )
    after = _by_id(client, rid)
    assert after["status"] == "interrupted"
    assert [leg["edge_id"] for leg in after["legs"]] == ["a", "b"]


def test_interruption_is_one_atomic_version(tmp_path):
    client = _line_client(tmp_path)
    first = _book(client, vehicle="v1", depart=iso(8))
    second = _book(client, vehicle="v2", depart="2026-12-01T09:00:00Z")
    assert first["confirmed"] and second["confirmed"]
    head_before = _head(client)
    r = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": head_before,
            "effective_at": "2026-12-01T09:04:00Z",
            "processed_at": "2026-12-01T09:03:00Z",
        },
    ).json()
    assert r["version"] == head_before + 1
    assert _head(client) == head_before + 1
    # Only the second trip is affected (the first finished at 08:15).
    assert [i["reservation_id"] for i in r["interrupted_reservations"]] == [
        second["reservation"]["reservation_id"]
    ]


def test_restart_preserves_dispatch_state(tmp_path):
    from app.store import EventStore

    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:08:00Z",
            "processed_at": "2026-12-01T08:04:00Z",
        },
    )
    # A brand new app over the same file sees the same interrupted trip.
    reopened = create_app(str(tmp_path / "line.db"))
    with TestClient(reopened) as fresh:
        again = fresh.get(f"/api/v1/reservations/{rid}").json()["reservation"]
        assert again["status"] == "interrupted"
        assert again["stop_node"] == "q"
        assert [leg["edge_id"] for leg in again["legs"]] == ["a"]


# ---------------------------------------------------------------------------
# Auxiliary endpoints and cross-cutting consistency
# ---------------------------------------------------------------------------


def test_plan_is_a_dry_run(tmp_path):
    client = _line_client(tmp_path)
    head = _head(client)
    r = client.post(
        "/api/v1/reservations/plan",
        json={
            "origin": "p",
            "destination": "s",
            "earliest_departure": iso(8),
            "latest_arrival": iso(12),
            "requested_at": iso(7),
        },
    )
    assert r.status_code == 200
    assert [leg["edge_id"] for leg in r.json()["legs"]] == ["a", "b", "c"]
    assert _head(client) == head
    assert _reservations(client) == []


def test_reservation_list_and_point_in_time_history(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    booking_version = booked["version"]
    client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:08:00Z",
            "processed_at": "2026-12-01T08:04:00Z",
        },
    )
    listed = _reservations(client)
    assert [r["reservation_id"] for r in listed] == [rid]
    assert listed[0]["status"] == "interrupted"
    # The recorded version still shows the originally confirmed itinerary.
    then = client.get(f"/api/v1/reservations/{rid}?at_version={booking_version}").json()
    assert then["reservation"]["status"] == "confirmed"
    assert [leg["edge_id"] for leg in then["reservation"]["legs"]] == ["a", "b", "c"]
    assert then["reservation"]["interrupted_version"] is None


def test_renewal_of_confirmed_reservation_rejected(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    rid = booked["reservation"]["reservation_id"]
    r = client.post(
        f"/api/v1/reservations/{rid}/renew",
        json={"expected_version": _head(client)},
    )
    assert r.status_code == 400
    assert "only interrupted reservations" in r.json()["detail"]


def test_closure_without_affected_trips_lists_none(tmp_path):
    client = _line_client(tmp_path)
    _book(client)  # a,b,c run 08:00-08:15
    # Filed at 08:20 on b: the trip has already finished, nothing to cut. The
    # closure still lies on b's already-driven segment, so it is not counted
    # as an un-entered leg and no itinerary is released.
    r = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "b",
            "expected_version": _head(client),
            "effective_at": iso(8),
            "processed_at": "2026-12-01T08:20:00Z",
        },
    ).json()
    assert r["interrupted_reservations"] == []
    closures = client.get("/api/v1/closures").json()["closures"]
    assert closures[0]["interrupted_reservations"] == []


def test_reservation_conflicts_shown_on_evaluate(tmp_path):
    client = _line_client(tmp_path)
    _book(client)
    r = client.post(
        "/api/v1/permits/evaluate",
        json={"occupations": [_occ("a", "2026-12-01T08:00:00Z", "2026-12-01T08:02:00Z")]},
    ).json()
    assert r["reservation_conflicts"]
    assert r["reservation_conflicts"][0]["edge_id"] == "a"


def test_stale_version_conflicts_with_reservations(tmp_path):
    client = _line_client(tmp_path)
    stale = _head(client)
    _book(client)
    r = client.post(
        "/api/v1/reservations",
        json={
            "expected_version": stale,
            "vehicle_id": "v2",
            "origin": "p",
            "destination": "s",
            "earliest_departure": iso(8),
            "latest_arrival": iso(12),
            "requested_at": iso(7),
        },
    )
    assert r.status_code == 409


def test_closure_can_interrupt_two_trips_in_one_version(tmp_path):
    client = _line_client(tmp_path)
    a = _book(client, vehicle="v1")
    b = _book(client, vehicle="v2")
    rid_a = a["reservation"]["reservation_id"]
    rid_b = b["reservation"]["reservation_id"]
    head_before = _head(client)
    r = client.post(
        "/api/v1/closures",
        json={
            "edge_id": "c",
            "expected_version": head_before,
            "effective_at": "2026-12-01T08:11:00Z",
            "processed_at": "2026-12-01T08:00:00Z",
        },
    ).json()
    assert r["version"] == head_before + 1
    ids = sorted(i["reservation_id"] for i in r["interrupted_reservations"])
    assert ids == sorted([rid_a, rid_b])
    for rid in (rid_a, rid_b):
        state = _by_id(client, rid)
        assert state["status"] == "interrupted"
        assert state["stop_node"] == "r"
        assert [leg["edge_id"] for leg in state["legs"]] == ["a", "b"]
        assert [leg["edge_id"] for leg in state["released_legs"]] == ["c"]


def test_interrupted_trip_no_longer_blocks_construction_on_released_edge(tmp_path):
    client = _line_client(tmp_path)
    booked = _book(client)
    client.post(
        "/api/v1/closures",
        json={
            "edge_id": "c",
            "expected_version": _head(client),
            "effective_at": "2026-12-01T08:11:00Z",
            "processed_at": "2026-12-01T08:00:00Z",
        },
    )
    # c was released, so construction on c inside the old window is no longer
    # a reservation conflict (the closure itself still affects reachability,
    # but the zone has the redundant p->y->s branch, so approval passes).
    p = client.post(
        "/api/v1/permits",
        json={"applicant": "b", "occupations": [_occ("c", iso(9), iso(10))]},
    ).json()
    r = client.post(
        f"/api/v1/permits/{p['permit_id']}/approve",
        json={"expected_version": _head(client), "processed_at": iso(8)},
    ).json()
    assert r["approved"] is True
    assert r["reservation_conflicts"] == []
