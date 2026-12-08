#!/usr/bin/env bash
# Post-deploy smoke test: health, a booking turn, a RAG question and, when ADMIN_TOKEN is
# set, the Stage 2 approval flow (booking -> administrator refuses -> user notified; MAILPIT_URL: e-mail sent).
# With MCP_URL and MCP_TOKEN (Stage 3): the MCP server is up, refuses calls without the token, lists its tools;
# with SMOKE_APPROVE=1 the booking is approved instead and must appear in the reservations file.
set -euo pipefail
API_URL="${1:-http://localhost:8000}"
ADMIN_TOKEN="${ADMIN_TOKEN:-}"
MAILPIT_URL="${MAILPIT_URL:-}"
MCP_URL="${MCP_URL:-}"          # Stage 3, e.g. http://localhost:8100 (with MCP_TOKEN)
MCP_TOKEN="${MCP_TOKEN:-}"
SMOKE_APPROVE="${SMOKE_APPROVE:-}"  # 1 = approve the test booking and check the reservations file (throwaway setups only)

echo "Waiting for ${API_URL}/health (status ok and knowledge base indexed) ..."
for i in $(seq 1 60); do
  if curl -fsS "${API_URL}/health" -o /tmp/parkwise-health.json \
     && grep -q '"status":"ok"' /tmp/parkwise-health.json \
     && ! grep -q '"knowledge_chunks":0' /tmp/parkwise-health.json; then
    break
  fi
  if [[ $i -eq 60 ]]; then
    echo "API not ready after 3 minutes:"; cat /tmp/parkwise-health.json 2>/dev/null; echo
    echo "Check the logs: docker logs parkwise-api 2>&1 | tail -40"
    exit 1
  fi
  sleep 3
done
cat /tmp/parkwise-health.json; echo

SESSION="smoke-$(date +%s)"
chat() {
  curl -fsS --max-time 300 -X POST "${API_URL}/chat" -H 'Content-Type: application/json' \
    -d "{\"session_id\":\"${SESSION}\",\"message\":\"$1\"}"
}

echo "Booking flow:"
chat "Book a day pass in 3 days" | tee /tmp/parkwise-chat1.json; echo
grep -q '"intent":"booking"' /tmp/parkwise-chat1.json

echo "Graphs page (Stage 4):"
curl -fsS "${API_URL}/graphs" | grep -q await_decision && echo "Both LangGraph graphs drawn."

echo "Guardrail:"
chat "Here is my card 4111 1111 1111 1111" | tee /tmp/parkwise-chat2.json; echo
grep -q '"blocked":true' /tmp/parkwise-chat2.json

echo "RAG question (first call may load the model):"
SESSION="${SESSION}-rag"
chat "What is the height limit on the upper floors?" | tee /tmp/parkwise-chat3.json; echo
grep -q 'floors_layout#height_limits' /tmp/parkwise-chat3.json

if [[ -n "${ADMIN_TOKEN}" ]]; then
  echo "Approval flow (Stage 2):"
  SESSION="smoke-hitl-$(date +%s)"
  # A Tuesday at least 4 days ahead (the demo data sells out Saturdays) and a fresh plate per run.
  DAY=$(python3 -c "import datetime as d; t=d.date.today()+d.timedelta(days=4); print(t+d.timedelta(days=(1-t.weekday())%7))")
  PLATE="34 SMK $((RANDOM % 900 + 100))"
  chat "Book a day pass for ${DAY}" >/dev/null
  chat "Smoke Test" >/dev/null
  chat "${PLATE}" >/dev/null
  chat "yes" | tee /tmp/parkwise-chat4.json; echo
  grep -q '"status":"pending_approval"' /tmp/parkwise-chat4.json
  REF=$(python3 -c "import json; print(json.load(open('/tmp/parkwise-chat4.json'))['booking_created']['reference'])")
  echo "Reservation workflow (Stage 4): the LangGraph thread waits at the approval node."
  curl -fsS "${API_URL}/admin/approvals/${REF}/workflow" -H "X-Admin-Token: ${ADMIN_TOKEN}" \
    | tee /tmp/parkwise-workflow.json; echo
  grep -q '"waiting_at":"await_decision"' /tmp/parkwise-workflow.json
  if [[ -n "${MAILPIT_URL}" ]]; then
    for i in $(seq 1 30); do  # the e-mail is sent in the background (LLM note first)
      if curl -fsS "${MAILPIT_URL}/api/v1/messages?limit=50" | REF="${REF}" python3 -c \
         "import json,os,sys; m=json.load(sys.stdin).get('messages') or []; sys.exit(0 if any(os.environ['REF'] in x.get('Subject','') for x in m) else 1)"; then
        echo "E-mail for ${REF} is in the admin mailbox."; break
      fi
      if [[ $i -eq 30 ]]; then echo "No e-mail for ${REF} in ${MAILPIT_URL} after 60 s"; exit 1; fi
      sleep 2
    done
  fi
  if [[ "${SMOKE_APPROVE}" == "1" ]]; then
    curl -fsS -X POST "${API_URL}/admin/approvals/${REF}/decision" -H "X-Admin-Token: ${ADMIN_TOKEN}" \
      -H 'Content-Type: application/json' -d '{"action":"approve"}' | tee /tmp/parkwise-decision.json; echo
    grep -q '"status":"approved"' /tmp/parkwise-decision.json
    curl -fsS "${API_URL}/chat/${SESSION}/notifications" | tee /tmp/parkwise-notes.json; echo
    grep -q "/pay/day_pass/" /tmp/parkwise-notes.json
  else
    # Refuse (not approve), so the smoke test keeps no day-pass place and writes nothing to the reservations file.
    curl -fsS -X POST "${API_URL}/admin/approvals/${REF}/decision" -H "X-Admin-Token: ${ADMIN_TOKEN}" \
      -H 'Content-Type: application/json' -d '{"action":"refuse","reason":"smoke test"}' | tee /tmp/parkwise-decision.json; echo
    grep -q '"status":"refused"' /tmp/parkwise-decision.json
    curl -fsS "${API_URL}/chat/${SESSION}/notifications" | tee /tmp/parkwise-notes.json; echo
    grep -q "could not approve" /tmp/parkwise-notes.json
  fi
fi

if [[ -n "${MCP_URL}" && -n "${MCP_TOKEN}" ]]; then
  echo "MCP server (Stage 3):"
  for i in $(seq 1 15); do  # the container may still be starting right after a deploy
    if curl -fsS "${MCP_URL}/health"; then echo; break; fi
    if [[ $i -eq 15 ]]; then echo "MCP server not reachable at ${MCP_URL} (docker logs parkwise-mcp)"; exit 1; fi
    sleep 2
  done
  CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${MCP_URL}/mcp" -H 'Content-Type: application/json' -d '{}')
  if [[ "${CODE}" != "401" ]]; then echo "MCP server accepted a call without a token (HTTP ${CODE})"; exit 1; fi
  echo "Call without a token refused (401)."
  mcp_call() {
    curl -fsS -X POST "${MCP_URL}/mcp" -H "Authorization: Bearer ${MCP_TOKEN}" -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' -d "$1"
  }
  mcp_call '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -q record_confirmed_reservation
  echo "Tools listed: record_confirmed_reservation, get_recorded_reservation."
  if [[ -n "${ADMIN_TOKEN}" && "${SMOKE_APPROVE}" == "1" ]]; then
    for i in $(seq 1 10); do
      if mcp_call "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"get_recorded_reservation\",\"arguments\":{\"reference\":\"${REF}\"}}}" \
         | python3 -c "import json,sys; r=json.load(sys.stdin)['result']; d=r.get('structuredContent') or json.loads(r['content'][0]['text']); print(d['line'] or ''); sys.exit(0 if d['found'] and 'Smoke Test |' in d['line'] else 1)"; then
        echo "${REF} is in the reservations file."; break
      fi
      if [[ $i -eq 10 ]]; then echo "${REF} not found in the reservations file"; exit 1; fi
      sleep 2
    done
  fi
fi

if [[ -n "${PHOENIX_URL:-}" ]]; then
  echo "Observability (Stage 4): Phoenix received the smoke test's traces."
  curl -fsS "${PHOENIX_URL}/healthz" > /dev/null
  pcurl() {
    if [[ -n "${PHOENIX_API_KEY:-}" ]]; then curl -H "Authorization: Bearer ${PHOENIX_API_KEY}" "$@"; else curl "$@"; fi
  }
  status=$(pcurl -sS -o /dev/null -w "%{http_code}" "${PHOENIX_URL}/v1/projects")
  if [[ "${status}" == "401" ]]; then
    echo "Phoenix requires authentication (401): set PHOENIX_ENABLE_AUTH=false (Terraform phoenix_enable_auth) or PHOENIX_API_KEY"
    exit 1
  fi
  for i in $(seq 1 15); do
    if pcurl -fsS "${PHOENIX_URL}/v1/projects" 2>/dev/null | python3 -c "import json,sys; names=[p['name'] for p in json.load(sys.stdin)['data']]; print(names); sys.exit(0 if '${PHOENIX_PROJECT:-parkwise}' in names else 1)" 2>/dev/null; then
      echo "Project ${PHOENIX_PROJECT:-parkwise} has traces (${PHOENIX_URL})."; break
    fi
    if [[ $i -eq 15 ]]; then echo "No traces in Phoenix (docker logs parkwise-api, OBSERVABILITY=phoenix?)"; exit 1; fi
    sleep 2
  done
fi

echo "Smoke test passed."
