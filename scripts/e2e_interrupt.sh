#!/usr/bin/env bash
# End-to-end interruption drill with real gunicorn processes.
#
# The simulator (PDU side) runs once and is never restarted; the web
# (duty-desk) worker is hard-killed by os._exit at each of the two
# interruption points and gunicorn's master respawns it, reloading the round
# from POWERDRILL_STATE_FILE.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
GUN="$ROOT/.venv/bin/gunicorn"
WORK="$(mktemp -d)"
SIM_PORT=8101
WEB_PORT=8100
BASE_WEB="http://127.0.0.1:$WEB_PORT"
BASE_SIM="http://127.0.0.1:$SIM_PORT"
STATE="$WORK/data/drill.json"
mkdir -p "$WORK/data"

SIM_PID=""
WEB_PID=""
cleanup() {
  [ -n "$WEB_PID" ] && kill "$WEB_PID" 2>/dev/null || true
  [ -n "$SIM_PID" ] && kill "$SIM_PID" 2>/dev/null || true
}
trap cleanup EXIT

wait_http() {
  local url="$1"
  for _ in $(seq 1 50); do
    if curl -sf "$url" >/dev/null 2>&1; then return 0; fi
    sleep 0.2
  done
  echo "timeout waiting for $url" >&2
  return 1
}

jqget() { "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1]))' "$1"; }

echo "== starting services (workdir $WORK) =="
POWERDRILL_STATE_FILE="$STATE" "$GUN" --chdir "$ROOT" --bind "127.0.0.1:$SIM_PORT" \
  --workers 1 --threads 4 --timeout 30 "powerdrill.simulator:app" >"$WORK/sim.log" 2>&1 &
SIM_PID=$!
PDU_SIM_URL="$BASE_SIM" POWERDRILL_STATE_FILE="$STATE" "$GUN" --chdir "$ROOT" \
  --bind "127.0.0.1:$WEB_PORT" --workers 1 --threads 4 --timeout 30 \
  "powerdrill.app:app" >"$WORK/web.log" 2>&1 &
WEB_PID=$!
wait_http "$BASE_SIM/healthz"
wait_http "$BASE_WEB/healthz"
echo "services up: sim=$SIM_PID web=$WEB_PID"

post() { curl -s -X POST -H 'Content-Type: application/json' "$@"; }

CFG='{
  "hosts": [
    {"name":"a","start_w":600,"start_s":5,"steady_w":100},
    {"name":"b","start_w":600,"start_s":5,"steady_w":100},
    {"name":"c","start_w":600,"start_s":5,"steady_w":100}
  ],
  "cap_w": 1100, "deadline": 30
}'

echo; echo "== scenario A: crash BEFORE the next breaker request =="
post "$BASE_WEB/api/reset" -d '{}' >/dev/null
post "$BASE_WEB/api/config" -d "$CFG" | jqget 'd["ok"]'
post "$BASE_WEB/api/start" -d '{}' | jqget 'd["closed"]'
# plan: a@0 b@5 c@10. walk to t=9, then +5 with interruption point A.
for _ in $(seq 1 9); do post "$BASE_WEB/api/tick" -d '{"seconds":1}' >/dev/null; done
before_now=$(curl -s "$BASE_WEB/api/state" | jqget 'd["now"]')
echo "clock before crash: $before_now (expect 9)"
# the request will be cut by os._exit; curl returns non-zero, that is expected.
post "$BASE_WEB/api/tick" -d '{"seconds":5,"interrupt":"before_close"}' >/dev/null || true
wait_http "$BASE_WEB/healthz"
sleep 0.5
snap=$(curl -s "$BASE_WEB/api/state")
echo "$snap" | jqget '"restored now=%s round=%s pending=%s" % (d["now"], d["round_status"], d["pending_tick"] is not None)'
c_before=$(curl -s "$BASE_SIM/api/state" | jqget 'next(h for h in d["hosts"] if h["name"]=="c")["on"]')
echo "PDU host c on after point-A crash (expect False): $c_before"
resumed=$(post "$BASE_WEB/api/tick/resume" -d '{}')
echo "$resumed" | jqget '"resumed now=%s pending=%s" % (d["now"], d["pending_tick"])'
c_after=$(curl -s "$BASE_SIM/api/state" | jqget 'next(h for h in d["hosts"] if h["name"]=="c")["on_at"]')
echo "PDU host c on_at after resume (expect 10): $c_after"
refused_a=$(curl -s "$BASE_SIM/api/state" | jqget 'd["refused"]')
echo "PDU refusals so far (expect 0): $refused_a"

echo; echo "== scenario B: crash AFTER PDU closed, BEFORE local booking =="
post "$BASE_WEB/api/reset" -d '{}' >/dev/null
post "$BASE_WEB/api/config" -d "$CFG" >/dev/null
post "$BASE_WEB/api/start" -d '{}' >/dev/null
for _ in $(seq 1 9); do post "$BASE_WEB/api/tick" -d '{"seconds":1}' >/dev/null; done
post "$BASE_WEB/api/tick" -d '{"seconds":5,"interrupt":"after_close"}' >/dev/null || true
wait_http "$BASE_WEB/healthz"
sleep 0.5
snap=$(curl -s "$BASE_WEB/api/state")
echo "$snap" | jqget '"restored now=%s round=%s" % (d["now"], d["round_status"])'
c_local=$(echo "$snap" | jqget 'next(h for h in d["hosts"] if h["name"]=="c")["on_at"]')
c_note=$(echo "$snap" | jqget 'next(h for h in d["hosts"] if h["name"]=="c")["note"]')
c_pdu=$(curl -s "$BASE_SIM/api/state" | jqget 'next(h for h in d["hosts"] if h["name"]=="c")["on_at"]')
echo "local c on_at (expect 10): $c_local | PDU c on_at (expect 10): $c_pdu"
echo "local note: $c_note"
resumed=$(post "$BASE_WEB/api/tick/resume" -d '{}')
echo "$resumed" | jqget '"resumed now=%s pending=%s" % (d["now"], d["pending_tick"])'
refused_b=$(curl -s "$BASE_SIM/api/state" | jqget 'd["refused"]')
echo "PDU refusals (expect 0 -> proves no re-sent close): $refused_b"

echo; echo "== scenario C: PDU reset makes the old round view-only =="
for _ in $(seq 1 5); do post "$BASE_WEB/api/tick" -d '{"seconds":1}' >/dev/null; done
old_round=$(curl -s "$BASE_WEB/api/state" | jqget 'd["sim_round_id"]')
post "$BASE_SIM/api/reset" -d '{"cap_w":1100,"hosts":[]}' >/dev/null
# restart only the web process to force a fresh reconciliation
kill "$WEB_PID"; wait "$WEB_PID" 2>/dev/null || true
PDU_SIM_URL="$BASE_SIM" POWERDRILL_STATE_FILE="$STATE" "$GUN" --chdir "$ROOT" \
  --bind "127.0.0.1:$WEB_PORT" --workers 1 --threads 4 --timeout 30 \
  "powerdrill.app:app" >"$WORK/web2.log" 2>&1 &
WEB_PID=$!
wait_http "$BASE_WEB/healthz"
snap=$(curl -s "$BASE_WEB/api/state")
echo "$snap" | jqget '"old round=%s status=%s view_only=%s now=%s" % (d["sim_round_id"], d["round_status"], d["view_only"], d["now"])'
tick_code=$(post "$BASE_WEB/api/tick" -d '{"seconds":1}' -o /dev/null -w '%{http_code}')
echo "tick on detached round HTTP status (expect 400): $tick_code"
post "$BASE_WEB/api/config" -d "$CFG" >/dev/null
new_round=$(curl -s "$BASE_WEB/api/state" | jqget 'd["round_status"]')
echo "after re-config round_status (expect live): $new_round"

echo; echo "ALL E2E CHECKS DONE; logs in $WORK"
