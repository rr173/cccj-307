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


echo "== 7. configure reservable edges once (network becomes frozen) =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/network/reservations" -H 'Content-Type: application/json' -d "{
  \"expected_version\": $HEAD,
  \"reserve_edges\": [
    {\"edge_id\":\"e1\",\"minutes\":5},{\"edge_id\":\"e2\",\"minutes\":10},
    {\"edge_id\":\"e3\",\"minutes\":2},{\"edge_id\":\"e4\",\"minutes\":2}]}" \
  | get '"reservable edges:", [e["edge_id"] for e in d["reserve_edges"]]'

echo "== 8. dry-run the earliest rescue itinerary n1->n3 (shortcut e1+e3+e4) =="
curl -sS -X POST "$BASE/api/v1/reservations/plan" -H 'Content-Type: application/json' -d '{
  "origin":"n1","destination":"n3",
  "earliest_departure":"2026-12-01T13:00:00Z","latest_arrival":"2026-12-01T14:00:00Z",
  "requested_at":"2026-12-01T12:00:00Z"}' \
  | get '"legs:", [l["edge_id"] for l in d["legs"]], "| arrival:", d["arrival_at"]'

echo "== 9. book it; a construction approval overlapping it is refused =="
RID=$(curl -sS -X POST "$BASE/api/v1/reservations" -H 'Content-Type: application/json' -d '{
  "expected_version":'"$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')"',
  "vehicle_id":"medic-1","origin":"n1","destination":"n3",
  "earliest_departure":"2026-12-01T13:00:00Z","latest_arrival":"2026-12-01T14:00:00Z",
  "requested_at":"2026-12-01T12:00:00Z"}' | get 'd["reservation"]["reservation_id"]')
PID2=$(curl -sS -X POST "$BASE/api/v1/permits" -H 'Content-Type: application/json' -d '{
  "applicant":"acme","occupations":[{"edge_id":"e3","windows":[
  {"start":"2026-12-01T13:05:00Z","end":"2026-12-01T13:06:00Z"}]}]}' | get 'd["permit_id"]')
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/permits/$PID2/approve" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD,\"processed_at\":\"2026-12-01T12:30:00Z\"}" \
  | get '"approved:", d["approved"], "| conflict edge:", d["reservation_conflicts"][0]["edge_id"]'

echo "== 10. close e4 during the trip -> the last leg is released, stop node reported =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
CID=$(curl -sS -X POST "$BASE/api/v1/closures" -H 'Content-Type: application/json' -d "{
  \"edge_id\":\"e4\",\"expected_version\":$HEAD,
  \"effective_at\":\"2026-12-01T13:08:00Z\",\"processed_at\":\"2026-12-01T13:06:00Z\"}" \
  | get 'd["closure_id"]')
curl -sS "$BASE/api/v1/reservations/$RID" \
  | get '"status:", d["reservation"]["status"], "| stop:", d["reservation"]["stop_node"], "| at:", d["reservation"]["stop_arrival"]'

echo "== 11. reopen at 13:10 and renew from the stop node =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/closures/$CID/reopen" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD,\"effective_at\":\"2026-12-01T13:10:00Z\"}" >/dev/null
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/reservations/$RID/renew" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD,\"requested_at\":\"2026-12-01T13:10:00Z\"}" \
  | get '"confirmed:", d["confirmed"], "| legs:", [l["edge_id"] for l in d["reservation"]["legs"]]'

echo "== 12. enable finance: one flat per-road daily rate =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/finance/enable" -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$HEAD,\"daily_rate\":100}" \
  | get '"daily_rate:", d["daily_rate"], "| enabled_version:", d["enabled_version"]'

echo "== 13. deposit cash and grant a subsidy (e2, one past UTC day) =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/finance/vouchers" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$HEAD,\"voucher_id\":\"dep-1\",\"kind\":\"deposit\",
  \"applicant\":\"acme\",\"amount\":1000}" | get '"deposit:", d["voucher_id"], d["fund_id"]'
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/finance/vouchers" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$HEAD,\"voucher_id\":\"sub-1\",\"kind\":\"subsidy\",
  \"applicant\":\"acme\",\"amount\":500,\"edges\":[\"e2\"],
  \"coverage_start_day\":\"2026-11-01\",\"coverage_end_day\":\"2026-11-30\"}" \
  | get '"subsidy:", d["voucher_id"], d["fund_id"]'

echo "== 14. a retried identical voucher is a no-op (duplicate=true) =="
HEAD=$(curl -sS "$BASE/api/v1/versions/head" | get 'd["head_version"]')
curl -sS -X POST "$BASE/api/v1/finance/vouchers" -H 'Content-Type: application/json' -d "{
  \"expected_version\":$HEAD,\"voucher_id\":\"dep-1\",\"kind\":\"deposit\",
  \"applicant\":\"acme\",\"amount\":1000}" | get '"duplicate:", d["duplicate"]'

echo "== 15. balance: cash/subsidy remaining and refundable cash =="
curl -sS "$BASE/api/v1/finance/status?applicant=acme" \
  | get '"cash:", d["cash_remaining"], "| subsidy:", d["subsidy_total"], "| refundable:", d["refundable_cash"]'

echo "smoke OK"
