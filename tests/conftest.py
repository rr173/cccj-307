r"""Shared fixtures and a small two-zone diamond network.

Network (directed):

    Z1: n1 --e1--> n2 --e2------> n3 (exit)
                     \\--e3--> n4 --e4--> n3   (two independent parallel paths)
    Z2: n5 --e6--> n6 --e7--> n7 (exit)
                     |        ^
                     e8       e9
                     v        |
                     n8 --e10-+
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import create_app  # noqa: E402


def iso(h: int, m: int = 0) -> str:
    return f"2026-12-01T{h:02d}:{m:02d}:00Z"


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "test.db"
    app = create_app(str(db))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def network_payload():
    return {
        "nodes": ["n1", "n2", "n3", "n4", "n5", "n6", "n7", "n8"],
        "edges": [
            {"edge_id": "e1", "from_node": "n1", "to_node": "n2"},
            {"edge_id": "e2", "from_node": "n2", "to_node": "n3"},
            {"edge_id": "e3", "from_node": "n2", "to_node": "n4"},
            {"edge_id": "e4", "from_node": "n4", "to_node": "n3"},
            {"edge_id": "e6", "from_node": "n5", "to_node": "n6"},
            {"edge_id": "e7", "from_node": "n6", "to_node": "n7"},
            {"edge_id": "e8", "from_node": "n6", "to_node": "n8"},
            {"edge_id": "e9", "from_node": "n8", "to_node": "n7"},
            {"edge_id": "e10", "from_node": "n8", "to_node": "n6"},
        ],
        "zones": [
            {"zone_id": "Z1", "entries": ["n1"], "exits": ["n3"]},
            {"zone_id": "Z2", "entries": ["n5"], "exits": ["n7"]},
        ],
    }


@pytest.fixture()
def seeded_client(client, network_payload):
    r = client.post("/api/v1/network?expected_version=0", json=network_payload)
    assert r.status_code == 201, r.text
    assert r.json()["version"] == 1
    return client
