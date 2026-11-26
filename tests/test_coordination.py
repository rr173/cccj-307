"""Coordination classification, historical views and real concurrency."""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from app.api import create_app
from app.errors import ConflictError
from app.store import EventStore, PERMIT_SUBMITTED
from tests.conftest import iso


def _occ(edge: str, start: str, end: str):
    return {"edge_id": edge, "windows": [{"start": start, "end": end}]}


def _submit_and_approve(client, edge, start, end):
    r = client.post(
        "/api/v1/permits",
        json={"applicant": "b", "occupations": [_occ(edge, start, end)]},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["permit_id"]
    head = client.get("/api/v1/versions/head").json()["head_version"]
    decision = client.post(
        f"/api/v1/permits/{pid}/approve", json={"expected_version": head}
    ).json()
    assert decision["approved"] is True, decision
    return pid


def _two_path_client(tmp_path):
    """Two n2->n3 paths: a single-edge upper path and a two-edge lower path."""
    app = create_app(str(tmp_path / "joint.db"))
    client = TestClient(app)
    payload = {
        "nodes": ["n1", "n2", "n3", "m1"],
        "edges": [
            {"edge_id": "e0", "from_node": "n1", "to_node": "n2"},
            # upper path: one edge
            {"edge_id": "up", "from_node": "n2", "to_node": "n3"},
            # lower path: two edges in series
            {"edge_id": "pa", "from_node": "n2", "to_node": "m1"},
            {"edge_id": "pb", "from_node": "m1", "to_node": "n3"},
        ],
        "zones": [{"zone_id": "Z", "entries": ["n1"], "exits": ["n3"]}],
    }
    r = client.post("/api/v1/network?expected_version=0", json=payload)
    assert r.status_code == 201, r.text
    return client


def test_joint_action_requires_both_permits(tmp_path):
    client = _two_path_client(tmp_path)

    # P1 and P2 occupy the TWO SERIAL EDGES of the lower path over the same
    # window. Each is approvable because the single-edge upper path stays open;
    # the windows may even be identical since they touch different edges.
    p1 = _submit_and_approve(client, "pa", iso(9), iso(11))
    p2 = _submit_and_approve(client, "pb", iso(9), iso(11))

    # Emergency closure takes out the upper path at 09:30.
    head = client.get("/api/v1/versions/head").json()["head_version"]
    client.post(
        "/api/v1/closures",
        json={"edge_id": "up", "expected_version": head, "effective_at": "2026-12-01T09:30:00Z"},
    )
    head = client.get("/api/v1/versions/head").json()["head_version"]
    report = client.get(
        f"/api/v1/coordination?at_version={head}&as_of={iso(9)}"
    ).json()

    # Over [09:30,11) the upper path is closed while the lower path is blocked
    # jointly by both permits. Removing either permit alone still leaves the
    # other serial edge blocked, so only joint removal restores the entry.
    joint = report["joint_action_required"]
    assert len(joint) == 1
    rec = joint[0]
    assert rec["zone_id"] == "Z" and rec["entry"] == "n1"
    assert rec["cause"] == "joint_action_required"
    assert (rec["start"], rec["end"]) == ("2026-12-01T09:30:00Z", iso(11))
    assert sorted(rec["restoring_permits"]) == sorted([p1, p2])

    # Neither permit is individually sufficient -> no needs_coordination.
    assert report["permits"] == {}
    # With the lower path fully open once construction is removed, nothing is
    # unavoidable either.
    assert report["unavoidable"] == []


def test_historical_coordination_view_is_immutable(seeded_client):
    p1 = _submit_and_approve(seeded_client, "e2", iso(8), iso(12))

    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    closure = seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e3", "expected_version": head, "effective_at": iso(9)},
    ).json()
    closure_version = closure["version"]
    closure_id = closure["closure_id"]

    # At the closure version the record is open-ended (closure still open).
    then = seeded_client.get(
        f"/api/v1/coordination?at_version={closure_version}&as_of={iso(9)}"
    ).json()
    rec = then["permits"][p1][0]
    assert rec["end"] is None and rec["cause"] == "needs_coordination"

    # Later the closure is reopened at 11:00 and another event lands.
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        f"/api/v1/closures/{closure_id}/reopen",
        json={"expected_version": head, "effective_at": iso(11)},
    )

    # The historical view at the old version still shows the open-ended record;
    # the current view shows it bounded to 11:00.
    again_old = seeded_client.get(
        f"/api/v1/coordination?at_version={closure_version}&as_of={iso(9)}"
    ).json()
    assert again_old["permits"][p1][0]["end"] is None

    new_head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    now_view = seeded_client.get(
        f"/api/v1/coordination?at_version={new_head}&as_of={iso(9)}"
    ).json()
    assert now_view["permits"][p1][0]["end"] == iso(11)


def test_concurrent_appends_serialize_with_one_winner(tmp_path):
    store = EventStore(tmp_path / "conc.db")
    outcomes: list[Exception | int] = []
    barrier = threading.Barrier(2)

    def writer():
        barrier.wait()
        try:
            v = store.append(
                PERMIT_SUBMITTED,
                {"permit_id": threading.current_thread().name},
                expected_version=0,
            )
            outcomes.append(v)
        except ConflictError as exc:
            outcomes.append(exc)

    t1 = threading.Thread(target=writer, name="t1")
    t2 = threading.Thread(target=writer, name="t2")
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(outcomes) == 2
    versions = [o for o in outcomes if isinstance(o, int)]
    conflicts = [o for o in outcomes if isinstance(o, ConflictError)]
    assert versions == [1]
    assert len(conflicts) == 1
    assert store.head_version() == 1


def test_stale_version_conflict_takes_precedence_over_object_lookup(seeded_client):
    # A stale base must surface as 409 even when the object is missing at the
    # (older) expected version, so clients always know to re-fetch the head.
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e7", "expected_version": head, "effective_at": iso(9)},
    )
    r = seeded_client.post(
        "/api/v1/permits/permit_does_not_exist/withdraw",
        json={"expected_version": 0},
    )
    assert r.status_code == 409
    assert r.json()["error"] == "version_conflict"


def test_closure_double_open_rejected(seeded_client):
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e7", "expected_version": head, "effective_at": iso(9)},
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e7", "expected_version": head, "effective_at": iso(10)},
    )
    assert r.status_code == 400
    assert "already has an open emergency closure" in r.json()["detail"]


def test_reopen_before_start_rejected(seeded_client):
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e7", "expected_version": head, "effective_at": iso(10)},
    )
    closure_id = r.json()["closure_id"]
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    bad = seeded_client.post(
        f"/api/v1/closures/{closure_id}/reopen",
        json={"expected_version": head, "effective_at": iso(9)},
    )
    assert bad.status_code == 400
