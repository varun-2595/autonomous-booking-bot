#!/usr/bin/env bash
set -euo pipefail

if [[ ! -f .env.local ]]; then
  cp .env.local.example .env.local
  echo "Created .env.local. Edit LOCAL_ADMIN_TOKEN, then run this script again."
  exit 1
fi

set -a
# shellcheck disable=SC1091
source .env.local
set +a
: "${LOCAL_ADMIN_TOKEN:?Set LOCAL_ADMIN_TOKEN in .env.local}"

compose=(docker compose --env-file .env.local -f docker-compose.local.yml)

echo "1/5 Running the test suite inside the local image..."
# Clear service runtime variables so Settings() tests their true defaults.
"${compose[@]}" run --rm agent env -i PATH=/usr/local/bin:/usr/bin:/bin HOME=/root PYTHONPATH=/app/src pytest -q

echo "2/5 Building and starting the isolated mock service..."
"${compose[@]}" up -d --build

echo "3/5 Waiting for local health endpoint..."
for attempt in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/health >/dev/null; then
    break
  fi
  if [[ "$attempt" -eq 30 ]]; then
    "${compose[@]}" logs agent
    exit 1
  fi
  sleep 2
done

headers=(-H "X-Admin-Token: ${LOCAL_ADMIN_TOKEN}")
echo "4/5 Seeding and testing a synthetic slot release..."
curl -fsS -X POST http://127.0.0.1:8000/dev/demo/seed "${headers[@]}"
echo
curl -fsS -X POST http://127.0.0.1:8000/scan "${headers[@]}"
echo
curl -fsS -X POST http://127.0.0.1:8000/dev/demo/release "${headers[@]}"
echo
curl -fsS -X POST http://127.0.0.1:8000/scan "${headers[@]}"
echo

echo "5/5 Reading the release timing analytics..."
curl -fsS "http://127.0.0.1:8000/analytics/release-patterns?days=30" "${headers[@]}"
echo
echo "Local mock agent is running at http://127.0.0.1:8000"
echo "View logs: docker compose --env-file .env.local -f docker-compose.local.yml logs -f agent"
