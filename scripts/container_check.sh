#!/usr/bin/env bash
# Pre-deploy check, run on every branch: start the freshly built API image next to a throwaway
# Weaviate (same server version as Terraform deploys) and the MCP server (same image), run the smoke test
# against it, including an approval that must reach the reservations file, clean up. The MCP container gets
# the same settings as in Terraform (read-only, own volume, MCP_ALLOWED_HOSTS), so start-up problems show here.
# Catches problems unit tests cannot see: missing packages in the image, a client/server version
# mismatch, a crash at start-up. Needs no Ollama or API key (offline embeddings, LLM fallback).
#
#   scripts/container_check.sh <image-tag> [host-port]
set -euo pipefail
TAG="${1:?usage: scripts/container_check.sh <image-tag> [host-port]}"
PORT="${2:-18000}"
WEAVIATE_VERSION="${WEAVIATE_VERSION:-$(sed -n '/variable "weaviate_version"/,/^}/s/.*default *= *"\([^"]*\)".*/\1/p' infra/terraform/variables.tf)}"
NAME="parkwise-check"
NET="${NAME}-net"

MCP_PORT="${MCP_PORT:-18100}"
MCP_TOKEN="container-check-mcp-token"

cleanup() {
  docker rm -f "${NAME}-api" "${NAME}-weaviate" "${NAME}-mcp" >/dev/null 2>&1 || true
  docker network rm "${NET}" >/dev/null 2>&1 || true
  docker volume rm "${NAME}-mcp-data" >/dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

echo "Container check: parkwise-api:${TAG} with Weaviate ${WEAVIATE_VERSION} on port ${PORT}"
docker network create "${NET}" >/dev/null
docker run -d --name "${NAME}-weaviate" --network "${NET}" --network-alias weaviate \
  -e AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED=true -e PERSISTENCE_DATA_PATH=/var/lib/weaviate \
  -e DEFAULT_VECTORIZER_MODULE=none -e ENABLE_MODULES= -e CLUSTER_HOSTNAME=node1 \
  "cr.weaviate.io/semitechnologies/weaviate:${WEAVIATE_VERSION}" \
  --host 0.0.0.0 --port 8080 --scheme http >/dev/null
docker run -d --name "${NAME}-mcp" --network "${NET}" --network-alias mcp -p "127.0.0.1:${MCP_PORT}:8100" \
  --read-only --tmpfs /tmp --no-healthcheck -v "${NAME}-mcp-data:/app/state" \
  -e MCP_TOKEN="${MCP_TOKEN}" -e MCP_LEDGER_PATH=/app/state/reservations.txt -e PYTHONDONTWRITEBYTECODE=1 \
  -e MCP_ALLOWED_HOSTS="mcp:8100,localhost:${MCP_PORT},127.0.0.1:${MCP_PORT}" \
  "parkwise-api:${TAG}" uvicorn parkwise.mcp_server.app:app --host 0.0.0.0 --port 8100 >/dev/null
docker run -d --name "${NAME}-api" --network "${NET}" -p "127.0.0.1:${PORT}:8000" \
  -e VECTOR_BACKEND=weaviate -e WEAVIATE_HOST=weaviate -e EMBEDDINGS_PROVIDER=hashing \
  -e LLM_PROVIDER=ollama -e OLLAMA_BASE_URL=http://127.0.0.1:9 -e AUTO_INGEST=true \
  -e ADMIN_TOKEN=container-check -e MCP_URL=http://mcp:8100/mcp -e MCP_TOKEN="${MCP_TOKEN}" \
  "parkwise-api:${TAG}" >/dev/null

if ! ADMIN_TOKEN=container-check MAILPIT_URL= MCP_URL="http://localhost:${MCP_PORT}" MCP_TOKEN="${MCP_TOKEN}" \
     SMOKE_APPROVE=1 scripts/smoke_test.sh "http://localhost:${PORT}"; then
  echo "--- API container logs ---"
  docker logs "${NAME}-api" 2>&1 | tail -40
  echo "--- MCP container logs ---"
  docker logs "${NAME}-mcp" 2>&1 | tail -20
  exit 1
fi
echo "Reservations file in the MCP container:"
docker exec "${NAME}-mcp" cat /app/state/reservations.txt
echo "Container check passed."
