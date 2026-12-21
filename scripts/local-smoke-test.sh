#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f .env.local ]]; then
  cp .env.local.example .env.local
  echo "Created .env.local. Generate and set POSTGRES_PASSWORD, H1B_AGENT_EVIDENCE_ENCRYPTION_KEY, and LOCAL_ADMIN_TOKEN, then rerun."
  exit 1
fi

set -a
# shellcheck disable=SC1091
source .env.local
set +a
: "${POSTGRES_PASSWORD:?Set POSTGRES_PASSWORD in .env.local}"
: "${H1B_AGENT_EVIDENCE_ENCRYPTION_KEY:?Set H1B_AGENT_EVIDENCE_ENCRYPTION_KEY in .env.local}"
: "${LOCAL_ADMIN_TOKEN:?Set LOCAL_ADMIN_TOKEN in .env.local}"

compose=(docker compose --env-file .env.local -f docker-compose.local.yml)

echo "1/4 Running the full test suite in the same application image..."
"${compose[@]}" run --rm --no-deps agent env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root PYTHONPATH=/app/src pytest -q

echo "2/4 Building and starting the production-configured local stack..."
"${compose[@]}" up -d --build

echo "3/4 Waiting for local health endpoint..."
for attempt in $(seq 1 40); do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null; then
    break
  fi
  if [[ "$attempt" -eq 40 ]]; then
    "${compose[@]}" logs agent postgres redis
    exit 1
  fi
  sleep 2
done

headers=(-H "X-Admin-Token: ${LOCAL_ADMIN_TOKEN}")
status="$(curl -fsS http://127.0.0.1:8000/status "${headers[@]}")"
python -c 'import json,sys; d=json.loads(sys.argv[1]); assert d["adapter"] == "manual-snapshot", d; assert d["compliance"]["polling_permitted"] is False, d; assert d["compliance"]["booking_permitted"] is False, d; print("Verified real application adapter:", d["adapter"]); print("Automated polling:", d["compliance"]["polling_permitted"]); print("Automated booking:", d["compliance"]["booking_permitted"])' "$status"

curl -fsS "http://127.0.0.1:8000/analytics/release-patterns?days=30" "${headers[@]}" >/dev/null
curl -fsS http://127.0.0.1:8000/docs >/dev/null

echo "4/5 Waiting for the persistent Chrome session..."
for attempt in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:4444/status >/dev/null \
    && curl -fsS http://127.0.0.1:7900/ >/dev/null \
    && "${compose[@]}" logs browser-keeper 2>&1 | grep -q "Chrome session is running"; then
    break
  fi
  if [[ "$attempt" -eq 60 ]]; then
    "${compose[@]}" logs chrome browser-keeper
    exit 1
  fi
  sleep 2
done

echo "Verified Chrome WebDriver, noVNC viewer, and persistent blank browser session."
echo "5/5 Local production-runtime stack is healthy."
echo "API docs: http://127.0.0.1:8000/docs"
echo "Health:   http://127.0.0.1:8000/health"
echo 'Status:   curl -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN" http://127.0.0.1:8000/status'
echo "Browser:  http://127.0.0.1:7900 (noVNC viewer)"
echo "WebDriver: http://127.0.0.1:4444"
echo "Logs:     docker compose --env-file .env.local -f docker-compose.local.yml logs -f agent chrome browser-keeper"
echo "Stop:     docker compose --env-file .env.local -f docker-compose.local.yml down"
echo "Manual observations are ingested at POST /manual/snapshots; the agent does not log into or poll the visa portal."
