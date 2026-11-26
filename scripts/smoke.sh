#!/usr/bin/env bash
# End-to-end smoke test against a running server.
# Usage: scripts/smoke.sh [base_url]
set -euo pipefail
BASE="${1:-http://127.0.0.1:8077}"

get() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }

echo "== 1. define network (one zone, two parallel n2->n3 paths) =="
curl -sS -X POST "$BASE/api/v1/network?expected_version=0" -H 'Content-Type: application/json' -d '{
  "nodes": ["n1","n2","n3","n4"],
  "edges": [
    {"edge_id":"e1","from_node":"n1","to_node":"n2"},
    {"edge_id":"e2","from_node":"n2","to_node":"n3"},
    {"edge_id":"e3","from_node":"n2","to_node":"n4"},
    {"edge_id":"e4","from_node":"n4","to_node":"n3"}
  ],
  "zones": [{"zone_id":"Z1","entries":["n1"],"exits":["n3"]}]
}' | get '"network version:", d["version"]'

echo "== 2. dry-run an infeasible application (e1 is the only edge out of the entry) =="
curl -sS -X POST "$BASE/api/v1/permits/evaluate" -H 'Content-Type: application/json' -d '{
  "occupations": [{"edge_id":"e1","windows":[{"start":"2026-12-01T08:00:00Z","end":"2026-12-01T10:00:00Z"}]}]
}' | get '"feasible:", d["feasible"], "| stranded entry:", d["violations"][0]["blocked_entries"][0]["entry"]'

echo "== 3. submit + approve a feasible application occupying e2 =="
PID=$(curl -sS -X POST "$BASE/api/v1/permits" -H 'Content-Type: application/json' -d '{
  "applicant":"acme","reason":"pipes",
  "occupations":[{"edge_id":"e2","windows":[{"start":"2026-12-01T08:00:00Z","end":"2026-12-01T12:00:00Z"}]}]
}' | get 'd["permit_id"]')
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/permits/$PID/approve" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD}" | get '"approved:", d["approved"]'

echo "== 4. emergency closure of the lower path (e3) -> coordination needed =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
CID=$(curl -sS -X POST "$BASE/api/v1/closures" -H 'Content-Type: application/json' -d "{
  \"edge_id\":\"e3\",\"reason\":\"burst main\",\"expected_version\":$HEAD,
  \"effective_at\":\"2026-12-01T09:00:00Z\"}" | get 'd["closure_id"]')
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS "$BASE/api/v1/coordination?at_version=$HEAD&as_of=2026-12-01T09:00:00Z" \
  | get '"cause:", list(d["permits"].values())[0][0]["cause"], "| entry:", list(d["permits"].values())[0][0]["entry"], "| end open:", list(d["permits"].values())[0][0]["end"] is None'

echo "== 5. reopen the closure at 11:00 -> the coordination window becomes [09:00,11:00) =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/closures/$CID/reopen" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD,\"effective_at\":\"2026-12-01T11:00:00Z\"}" >/dev/null
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS "$BASE/api/v1/coordination?at_version=$HEAD&as_of=2026-12-01T09:00:00Z" \
  | get '"window:", list(d["permits"].values())[0][0]["start"], "->", list(d["permits"].values())[0][0]["end"]'

echo "== 6. a write based on a stale version is rejected with HTTP 409 =="
curl -sS -o /dev/null -w 'stale withdraw status: %{http_code}\n' -X POST "$BASE/api/v1/permits/$PID/withdraw" \
  -H 'Content-Type: application/json' -d '{"expected_version":0}'

echo "smoke OK"
