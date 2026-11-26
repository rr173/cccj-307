"""End-to-end policy tests through the HTTP API."""

from __future__ import annotations

from tests.conftest import iso


def _occ(edge: str, start: str, end: str):
    return {"edge_id": edge, "windows": [{"start": start, "end": end}]}


def _submit(client, occupations, **extra):
    body = {"applicant": "builder-a", "reason": "pipe works", "occupations": occupations}
    body.update(extra)
    r = client.post("/api/v1/permits", json=body)
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Network setup
# ---------------------------------------------------------------------------


def test_network_validation_unknown_exit(client, network_payload):
    network_payload["zones"][0]["exits"] = ["ghost"]
    r = client.post("/api/v1/network?expected_version=0", json=network_payload)
    assert r.status_code == 400
    assert "unknown exit" in r.json()["detail"]


def test_naive_datetime_rejected(seeded_client):
    r = seeded_client.post(
        "/api/v1/permits",
        json={
            "applicant": "x",
            "occupations": [
                {"edge_id": "e1", "windows": [{"start": "2026-12-01T08:00:00", "end": "2026-12-01T10:00:00"}]}
            ],
        },
    )
    assert r.status_code == 422


def test_unknown_edge_rejected(seeded_client):
    r = seeded_client.post(
        "/api/v1/permits",
        json={"applicant": "x", "occupations": [_occ("nope", iso(8), iso(10))]},
    )
    assert r.status_code == 400
    assert "not part of the network" in r.json()["detail"]


# ---------------------------------------------------------------------------
# Approval: redundancy keeps the network connected
# ---------------------------------------------------------------------------


def test_approve_redundant_single_edge(seeded_client):
    sub = _submit(seeded_client, [_occ("e2", iso(8), iso(10))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        f"/api/v1/permits/{sub['permit_id']}/approve",
        json={"expected_version": head},
    )
    assert r.status_code == 200, r.text
    assert r.json()["approved"] is True
    assert r.json()["evaluation"]["feasible"] is True


def test_evaluate_dry_run_does_not_emit_event(seeded_client):
    before = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        "/api/v1/permits/evaluate",
        json={"occupations": [_occ("e1", iso(8), iso(10))]},
    )
    assert r.status_code == 200
    assert r.json()["feasible"] is False
    after = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    assert before == after


# ---------------------------------------------------------------------------
# Rejection must name entries and unreachable intervals, not edges
# ---------------------------------------------------------------------------


def test_reject_cut_through_zone1(seeded_client):
    # e1 is the only edge out of entry n1: blocking it makes n3 unreachable.
    sub = _submit(seeded_client, [_occ("e1", iso(8), iso(12))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        f"/api/v1/permits/{sub['permit_id']}/approve",
        json={"expected_version": head},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["approved"] is False
    ev = data["evaluation"]
    assert ev["feasible"] is False
    assert len(ev["violations"]) == 1
    v = ev["violations"][0]
    assert v["start"] == iso(8) and v["end"] == iso(12)
    blocked = v["blocked_entries"]
    assert len(blocked) == 1
    assert blocked[0]["zone_id"] == "Z1"
    assert blocked[0]["entry"] == "n1"
    assert blocked[0]["accepted_exits"] == ["n3"]

    # Explicit reject records the decision with the same evidence.
    r2 = seeded_client.post(
        f"/api/v1/permits/{sub['permit_id']}/reject",
        json={"expected_version": head, "note": "entry n1 stranded"},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "rejected"
    assert r2.json()["evaluation"]["violations"][0]["blocked_entries"][0]["entry"] == "n1"


def test_partial_window_violation_uses_atomic_intervals(seeded_client):
    # Approved permit blocks e1 08:00-10:00 (alone this already strands n1,
    # so use e2 which only strands in combination).
    # First permit: e2 08:00-10:00 (e3 path still works -> feasible).
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(10))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    assert seeded_client.post(
        f"/api/v1/permits/{p1['permit_id']}/approve",
        json={"expected_version": head},
    ).json()["approved"] is True

    # Second permit blocks e3 only 09:00-11:00: overlap 09:00-10:00 kills both
    # paths out of n2, while 10:00-11:00 is fine.
    p2 = _submit(seeded_client, [_occ("e3", iso(9), iso(11))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        f"/api/v1/permits/{p2['permit_id']}/approve",
        json={"expected_version": head},
    )
    assert r.json()["approved"] is False
    violations = r.json()["evaluation"]["violations"]
    assert [(v["start"], v["end"]) for v in violations] == [(iso(9), iso(10))]
    assert violations[0]["blocked_entries"][0]["entry"] == "n1"


def test_multi_edge_application(seeded_client):
    # One application occupying both parallel paths of Z2 at once must fail,
    # naming entry n5.
    sub = _submit(
        seeded_client,
        [_occ("e7", iso(8), iso(10)), _occ("e9", iso(8), iso(10))],
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        f"/api/v1/permits/{sub['permit_id']}/approve",
        json={"expected_version": head},
    )
    assert r.json()["approved"] is False
    entries = {
        (b["zone_id"], b["entry"])
        for v in r.json()["evaluation"]["violations"]
        for b in v["blocked_entries"]
    }
    assert entries == {("Z2", "n5")}


# ---------------------------------------------------------------------------
# Emergency closures and coordination
# ---------------------------------------------------------------------------


def _approve(client, permit_id, head):
    r = client.post(f"/api/v1/permits/{permit_id}/approve", json={"expected_version": head})
    assert r.status_code == 200, r.text
    return r.json()


def test_closure_bypasses_rules_and_creates_coordination(seeded_client):
    # Approved permit on e2 (redundant by itself via e3).
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(12))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    assert _approve(seeded_client, p1["permit_id"], head)["approved"] is True

    # Emergency closure of e3 at 09:00: combined with e2 occupation, entry n1
    # is stranded 09:00-12:00; removing the whole permit restores it.
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        "/api/v1/closures",
        json={
            "edge_id": "e3",
            "reason": "burst water main",
            "expected_version": head,
            "effective_at": iso(9),
        },
    )
    assert r.status_code == 201, r.text
    closure_id = r.json()["closure_id"]
    closure_version = r.json()["version"]

    report = seeded_client.get(
        f"/api/v1/coordination?at_version={closure_version}&as_of={iso(9)}"
    ).json()
    assert report["version"] == closure_version
    records = report["permits"][p1["permit_id"]]
    assert len(records) == 1
    rec = records[0]
    assert rec["cause"] == "needs_coordination"
    assert rec["entry"] == "n1" and rec["zone_id"] == "Z1"
    assert rec["start"] == iso(9)
    assert rec["end"] is None  # closure still open -> open-ended
    assert rec["restoring_permits"] == [p1["permit_id"]]
    assert closure_id in rec["blocking_closures"]
    assert report["unavoidable"] == []

    # Reopen the closure at 10:00: coordination shrinks to 09:00-10:00.
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        f"/api/v1/closures/{closure_id}/reopen",
        json={"expected_version": head, "effective_at": iso(10)},
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    report2 = seeded_client.get(
        f"/api/v1/coordination?at_version={head}&as_of={iso(9)}"
    ).json()
    rec2 = report2["permits"][p1["permit_id"]][0]
    assert (rec2["start"], rec2["end"]) == (iso(9), iso(10))
    assert rec2["cause"] == "needs_coordination"

    # Permit remains approved: coordination is not an automatic withdrawal.
    permit = seeded_client.get(f"/api/v1/permits/{p1['permit_id']}").json()["permit"]
    assert permit["status"] == "approved"


def test_unavoidable_when_closure_alone_blocks_entry(seeded_client):
    # Permit occupies e2 (redundant). Closure of e1 alone strands n1 no matter
    # whether construction occupations are removed.
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(12))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    _approve(seeded_client, p1["permit_id"], head)
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e1", "expected_version": head, "effective_at": iso(9)},
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    report = seeded_client.get(f"/api/v1/coordination?at_version={head}&as_of={iso(9)}").json()

    assert p1["permit_id"] not in report["permits"]
    unavoidable = report["unavoidable"]
    assert len(unavoidable) == 1
    assert unavoidable[0]["entry"] == "n1"
    assert unavoidable[0]["cause"] == "unavoidable"
    assert unavoidable[0]["end"] is None


def test_coordination_removal_must_be_full_permit(tmp_path):
    # Two n2->n3 paths: upper edge "up"; lower path with TWO serial edges
    # pa, pb. A single permit occupies BOTH serial edges of the lower path.
    from fastapi.testclient import TestClient

    from app.api import create_app

    app = create_app(str(tmp_path / "full.db"))
    client = TestClient(app)
    client.post(
        "/api/v1/network?expected_version=0",
        json={
            "nodes": ["n1", "n2", "n3", "m1"],
            "edges": [
                {"edge_id": "e0", "from_node": "n1", "to_node": "n2"},
                {"edge_id": "up", "from_node": "n2", "to_node": "n3"},
                {"edge_id": "pa", "from_node": "n2", "to_node": "m1"},
                {"edge_id": "pb", "from_node": "m1", "to_node": "n3"},
            ],
            "zones": [{"zone_id": "Z", "entries": ["n1"], "exits": ["n3"]}],
        },
    )
    # One permit covering both edges of the lower path.
    sub = client.post(
        "/api/v1/permits",
        json={
            "applicant": "b",
            "occupations": [_occ("pa", iso(8), iso(12)), _occ("pb", iso(8), iso(12))],
        },
    ).json()
    head = client.get("/api/v1/versions/head").json()["head_version"]
    decision = client.post(
        f"/api/v1/permits/{sub['permit_id']}/approve",
        json={"expected_version": head},
    ).json()
    assert decision["approved"] is True  # upper path keeps the entry connected

    # Closure of the upper path: the entry survives only if the WHOLE permit
    # (both serial occupations) is removed. Dropping just one occupation is not
    # a recognized action and would not reopen the lower path.
    head = client.get("/api/v1/versions/head").json()["head_version"]
    client.post(
        "/api/v1/closures",
        json={"edge_id": "up", "expected_version": head, "effective_at": iso(9)},
    )
    head = client.get("/api/v1/versions/head").json()["head_version"]
    report = client.get(
        f"/api/v1/coordination?at_version={head}&as_of={iso(9)}"
    ).json()

    recs = report["permits"][sub["permit_id"]]
    assert len(recs) == 1
    rec = recs[0]
    assert rec["cause"] == "needs_coordination"
    assert rec["entry"] == "n1"
    assert rec["start"] == iso(9) and rec["end"] is None
    assert rec["restoring_permits"] == [sub["permit_id"]]
    assert report["joint_action_required"] == []
    assert report["unavoidable"] == []


# ---------------------------------------------------------------------------
# Withdrawal only ends not-yet-started occupations
# ---------------------------------------------------------------------------


def test_withdrawal_clips_future_only(seeded_client):
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(12))])
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    _approve(seeded_client, p1["permit_id"], head)

    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        f"/api/v1/permits/{p1['permit_id']}/withdraw",
        json={"expected_version": head, "effective_at": iso(10)},
    )
    assert r.status_code == 200
    permit = seeded_client.get(f"/api/v1/permits/{p1['permit_id']}").json()["permit"]
    assert permit["status"] == "withdrawn"
    # Raw occupations are preserved; active (un-ended) portion is clipped at 10.
    assert permit["occupations"]["e2"][0] == {"start": iso(8), "end": iso(12)}
    assert permit["active_occupations"]["e2"][0] == {"start": iso(8), "end": iso(10)}


def test_withdrawal_ends_only_not_yet_happened_portions(seeded_client):
    # One permit with a window that ends before the withdrawal takes effect
    # and another that starts afterwards.
    p1 = _submit(
        seeded_client,
        [_occ("e2", iso(8), iso(9)), _occ("e3", iso(13), iso(14))],
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    _approve(seeded_client, p1["permit_id"], head)
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    seeded_client.post(
        f"/api/v1/permits/{p1['permit_id']}/withdraw",
        json={"expected_version": head, "effective_at": iso(12)},
    )
    permit = seeded_client.get(f"/api/v1/permits/{p1['permit_id']}").json()["permit"]
    # The earlier window stands as promised; the later one never starts.
    assert permit["active_occupations"] == {
        "e2": [{"start": iso(8), "end": iso(9)}],
    }
    # Raw occupations are always preserved verbatim.
    assert set(permit["occupations"]) == {"e2", "e3"}


# ---------------------------------------------------------------------------
# Half-open semantics and point-in-time status
# ---------------------------------------------------------------------------


def test_half_open_window_boundary(seeded_client):
    # Closure [08:00, 10:00) on e1: at exactly 10:00 the edge is free again.
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    r = seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e1", "expected_version": head, "effective_at": iso(8)},
    )
    closure_id = r.json()["closure_id"]
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]

    blocked_during = seeded_client.get(
        f"/api/v1/status/blocked?at_version={head}&as_of=2026-12-01T09:59:59Z"
    ).json()
    assert [b["entry"] for b in blocked_during["blocked_entries"]] == ["n1"]

    seeded_client.post(
        f"/api/v1/closures/{closure_id}/reopen",
        json={"expected_version": head, "effective_at": iso(10)},
    )
    head = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    free_at_end = seeded_client.get(
        f"/api/v1/status/blocked?at_version={head}&as_of={iso(10)}"
    ).json()
    assert free_at_end["blocked_entries"] == []
    assert free_at_end["blocked_edges"] == []


# ---------------------------------------------------------------------------
# Concurrency: approval must rest on one observable complete version
# ---------------------------------------------------------------------------


def test_stale_expected_version_conflict(seeded_client):
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(10))])
    stale_head = seeded_client.get("/api/v1/versions/head").json()["head_version"]

    # A concurrent, committed change advances the head.
    seeded_client.post(
        "/api/v1/closures",
        json={"edge_id": "e10", "expected_version": stale_head, "effective_at": iso(7)},
    )
    r = seeded_client.post(
        f"/api/v1/permits/{p1['permit_id']}/approve",
        json={"expected_version": stale_head},
    )
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "version_conflict"
    assert body["expected_version"] == stale_head
    assert body["head_version"] == stale_head + 1

    # Retrying on the new head succeeds and includes the closure in evaluation.
    r2 = seeded_client.post(
        f"/api/v1/permits/{p1['permit_id']}/approve",
        json={"expected_version": stale_head + 1},
    )
    assert r2.status_code == 200
    assert r2.json()["approved"] is True


# ---------------------------------------------------------------------------
# Historical queries replay recorded versions
# ---------------------------------------------------------------------------


def test_historical_version_queries(seeded_client):
    p1 = _submit(seeded_client, [_occ("e2", iso(8), iso(12))])
    submit_version = seeded_client.get("/api/v1/versions/head").json()["head_version"]
    _approve(
        seeded_client,
        p1["permit_id"],
        seeded_client.get("/api/v1/versions/head").json()["head_version"],
    )
    approved_version = seeded_client.get("/api/v1/versions/head").json()["head_version"]

    # At the submission version the permit is still pending...
    old = seeded_client.get(
        f"/api/v1/permits/{p1['permit_id']}?at_version={submit_version}"
    ).json()
    assert old["permit"]["status"] == "pending"
    # ...and at the approval version it is approved.
    new = seeded_client.get(
        f"/api/v1/permits/{p1['permit_id']}?at_version={approved_version}"
    ).json()
    assert new["permit"]["status"] == "approved"

    # Coordination at the pre-closure version shows nothing to coordinate.
    report = seeded_client.get(
        f"/api/v1/coordination?at_version={approved_version}&as_of={iso(9)}"
    ).json()
    assert report["permits"] == {} and report["unavoidable"] == []

    # Unknown versions are rejected rather than silently clamped.
    bad = seeded_client.get(f"/api/v1/permits?at_version={approved_version + 99}")
    assert bad.status_code == 400
