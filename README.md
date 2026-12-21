# US H-1B Appointment Agent (Revised V2 — Compliance-Gated Architecture)

A deterministic, compliance-gated appointment monitoring, pairing optimization, evidence, alerting, and booking-orchestration framework built with Python, FastAPI, SQLAlchemy 2.0 (PostgreSQL / SQLite), Redis, Fernet encryption, APScheduler, and Telegram/email integrations.

> **Important Compliance Finding (Gates #1 & #2):**  
> As of this build, **`usvisascheduling.com` / USTravelDocs Terms of Use explicitly prohibit automated access, bots, crawlers, scripts, and unauthorized browser extensions**. Automated activity triggers `Access Limitation` blocks (24 hours to weeks) and risks appointment cancellation.  
> Accordingly, this repository **intentionally omits any live `usvisascheduling.com` browser automation, login scripting, scraping, stealth, CAPTCHA/MFA bypass, fingerprint spoofing, proxy/IP rotation, or rate-limit evasion**. The actual application runs in safe **`manual` snapshot mode** (human-in-the-loop). A separate **`mock` simulator** is retained only for isolated unit/integration tests; it is not the local deployment or source of appointment data.

## Architecture Overview

```mermaid
flowchart TD
    A[INITIALIZED] --> B[AUTHORIZED_SESSION]
    B --> C[AVAILABILITY_SCAN]
    C --> D[MATCH_FOUND]
    D --> E[REVALIDATE]
    E --> F[OFC_BOOKING]
    F --> G[OFC_CONFIRMED]
    G --> H[CONSULAR_BOOKING]
    H --> I[BOTH_CONFIRMED]

    C -.-> HC[HUMAN_CHECKPOINT]
    F -.-> BU[BOOKING_UNCERTAIN]
    H -.-> BU
    BU -.-> G
    BU -.-> I
    C -.-> RL[RATE_LIMITED]
    B -.-> REC[RECOVERY]
    A -.-> ES[EMERGENCY_STOP]
    A -.-> PA[PAUSED]
```

## Compliance Gates Status (Section 10)

| Gate | Requirement | Current Status |
|------|-------------|----------------|
| 1 | Verify official portal terms & automation restrictions | **BLOCKED for live automation** — `usvisascheduling.com` prohibits bots/scripts/extensions |
| 2 | Confirm permitted availability source & booking interface | **Manual mode only** (`ManualSnapshotAdapter`) + `MockPortalAdapter` for tests; `AuthorizedBrowserProvider` interface left unimplemented |
| 3 | Validate official appointment pairing & location rules | **Not yet verified** — pairing and cross-city rules remain configuration only; booking stays disabled until confirmed from official applicant guidance |
| 4 | Configure credentials securely | `EnvSecretsProvider` + `AwsSecretsManagerProvider` + automatic `structlog` redaction processor |
| 5 | Test read-only login and availability discovery | Covered via `ManualSnapshotAdapter` & `MockPortalAdapter` |
| 6 | Test slot change detection, session recovery, watchdog | Verified in `pytest` suite |
| 7 | Test idempotency, locking, emergency stop | Verified in `pytest` suite (including lock hold on `BOOKING_UNCERTAIN` and restart persistence) |
| 8 | Validate Telegram screenshot deduplication and retention | Verified in `pytest` suite (Fernet-encrypted, zlib-compressed, SHA-256 deduplicated, retention pruning) |
| 9 | Enable auto-booking only if expressly permitted | **Fail-closed (`false`)** — `ComplianceGate` rejects booking unless all flags, adapter capability, and `applicant_authorization_id` pass |

## Implemented Features (Sections 3–9)

- **A. Slot Change Detection** (`change_detector.py`): Timestamped observations and diffs (`ADDED`, `REMOVED`, `DATE_CHANGED`, `TIME_CHANGED`) persisted in SQL; meaningful-change gating suppresses repeat alerts.
- **B. Idempotency Protection** (`idempotency.py`): Deterministic SHA-256 keys per `(authorization_id, pair_key, step)`, duplicate prevention across retries/restarts, and `BOOKING_UNCERTAIN` reconciliation before retrying.
- **C. Session Health Monitor** (`session_monitor.py`): Tracks validity, expiry, navigation state, and failures using one-way SHA-256 session references (no plaintext tokens, passwords, OTPs, or security answers logged or stored).
- **D. Watchdog** (`watchdog.py`): Heartbeat monitoring, missed-window detection, safe component restart hooks with bounded attempts, and escalation logging.
- **E. Persistent Emergency Stop** (`emergency_stop.py`): DB-persisted `EMERGENCY_STOP` survives process restarts and requires an authorized operator plus explicit `CONFIRM_RESUME`.
- **F. Distributed Booking Lock** (`locking.py`): Redis `SET NX EX` + Lua-atomic release (with thread-safe local fallback), audit log table, and refusal to release while `BOOKING_UNCERTAIN` remains unresolved.
- **Deterministic Optimizer** (`optimizer.py`): Pure rule engine (no LLM): (1) earliest valid Consular slot, (2) earliest compatible OFC slot, (3) same-centre tie-breaker; configurable ordering, gap bounds, horizon (default 60 days), and location allow-lists.
- **Encrypted Evidence Store** (`evidence.py`): `zlib` compression + Fernet authenticated encryption + SHA-256 deduplication + retention pruning + policy gating (initial location snapshot, meaningful change, failures, and confirmation proof only).
- **Monitoring Scheduler** (`scheduler.py`): All-day randomized background checks (default 15–30 minutes) plus once-per-hour priority checks during `:26` and `:56`, **strictly gated** behind `polling_permitted`, hourly request budget, and hard rate-limit cooldowns. No special `:23`/`:53` login preparation is scheduled.
- **Notifications & Commands** (`notifications.py`): Telegram Bot API + SMTP email with deduplication and secret redaction, daily **23:59 `Asia/Kolkata`** report, and commands `/status`, `/slots`, `/best`, `/screenshots`, `/rate`, `/history`, `/report`, `/health`, `/pause`, `/resume`, `/stop`.
- **FastAPI Admin & Health API** (`api.py`): `/health`, `/status`, `/slots`, `/best`, `/screenshots`, `/rate`, `/history`, `/report`, `/manual/snapshots`, `/scan`, `/pause`, `/resume`, `/stop`.

## Cloud 24x7 Deployment

This service is designed to run continuously on a cloud host (e.g., AWS EC2/ECS, GCP Cloud Run/Compute Engine, DigitalOcean Droplet, Render, or Railway) rather than locally:

- **Lifespan-managed 24x7 scheduler (`main.py`):** `uvicorn h1b_agent.main:create_cloud_app --factory` starts APScheduler inside FastAPI's lifespan for:
  - `watchdog_check` (default every 60s) with notification escalation
  - `scheduled_scan_tick` (default 15-second scheduler tick; actual scans occur on randomized all-day intervals or priority `:26`/`:56` windows, and remain a safe no-op unless `ComplianceGate` permits polling)
  - `daily_report_ist` (23:59 `Asia/Kolkata`)
  - `evidence_retention_prune` (daily 03:15 `Asia/Kolkata`)
- **Telegram webhook (`POST /telegram/webhook`):** Handles all 11 commands over HTTPS on 24x7 servers without polling conflicts; verifies `X-Telegram-Bot-Api-Secret-Token` and restricts access to `H1B_AGENT_TELEGRAM_CHAT_ID`.
- **Container resilience (`Dockerfile` + `docker-compose.yml`):** Includes `psycopg[binary]` and `boto3`, container `HEALTHCHECK`, `$PORT` binding, `--proxy-headers`, `restart: unless-stopped`, JSON log rotation, and required secret env vars (`POSTGRES_PASSWORD`, `H1B_AGENT_ADMIN_API_TOKEN`, `H1B_AGENT_EVIDENCE_ENCRYPTION_KEY`).
- **CI (`.github/workflows/ci.yml`):** Runs `pytest -v` on every push/PR to `main`.

### Deploying on a Cloud VM with Docker Compose

```bash
cp .env.example .env
# Populate POSTGRES_PASSWORD, H1B_AGENT_ADMIN_API_TOKEN,
# H1B_AGENT_EVIDENCE_ENCRYPTION_KEY, and notification secrets.
docker compose up -d --build
curl http://127.0.0.1:8000/health
```

Register your Telegram webhook over HTTPS (behind TLS / reverse proxy or managed platform):

```bash
curl -X POST "https://api.telegram.org/bot<TOKEN>/setWebhook" \
  -d "url=https://<YOUR-DOMAIN>/telegram/webhook" \
  -d "secret_token=<H1B_AGENT_TELEGRAM_WEBHOOK_SECRET>"
```

### Local Development & Testing

```bash
# Run unit and integration tests (uses SQLite in tmp_path + MockPortalAdapter)
pytest -v
```

In production cloud deployments, set `H1B_AGENT_SECRETS_PROVIDER=aws` (recommended with AWS Secrets Manager), attach persistent storage or object backup for `/app/data/evidence`, terminate TLS in front of port `8000`, and keep `H1B_AGENT_PORTAL_TERMS_VERIFIED=false` and `H1B_AGENT_PORTAL_ADAPTER=manual` unless written confirmation of permitted automated access exists.


## Hardening update (December 2026)

The hardening branch adds fail-closed admin authentication, protects sensitive read endpoints, and requires a configured Telegram webhook secret, chat ID, and numeric sender-ID allowlist. Set `H1B_AGENT_AUTHORIZED_TELEGRAM_USER_IDS` to the Telegram numeric user IDs allowed to issue commands. In production, `H1B_AGENT_ADMIN_API_TOKEN` is mandatory. API control requests must also identify an operator listed in `H1B_AGENT_AUTHORIZED_OPERATOR_IDS`.

The hourly request budget is stored in the database and consumed atomically immediately before each availability request, so a multi-location scan cannot spend the full budget based on a single preflight check. The scheduler runs the configured priority minutes (defaults 26 and 56) in IST; these remain unverified community heuristics, not guaranteed portal release times. Randomized checks and the 23/53 session-preparation workflow are not enabled by this scheduler yet.

Screenshot evidence is fail-closed: it is neither stored nor sent to Telegram unless the supplied image is explicitly marked as redacted and verified. Manual snapshot clients may set `screenshot_redacted=true` only after removing applicant identifiers, account details, barcodes, tokens, and other sensitive data. Adapter-provided raw evidence remains skipped until a verified redaction pipeline is available.

Session idle timeout is enforced. Watchdog heartbeats, completed-window markers, and restart-attempt audit events are persisted. Automatic component restart handlers are still not wired, so watchdog alerts require operator intervention. Booking lock release always verifies the owner and cannot bypass unresolved transactions, including through the legacy `force` argument.

These changes do not introduce live portal access. The production runtime uses `ManualSnapshotAdapter`; `MockPortalAdapter` is restricted to tests and development-only demo routes. All compliance gates remain fail-closed.


## Local production-runtime deployment (manual portal interaction)

The local deployment is the **same production application runtime intended for the later 24×7 server**, not a mock-agent profile. It runs the real FastAPI app, PostgreSQL, Redis, persistent evidence storage, scheduler/watchdog, optimizer, history/analytics, and notification integrations. It binds to `127.0.0.1` only and uses the production `ManualSnapshotAdapter`.

The portal interaction remains human-in-the-loop: sign in and inspect appointment availability yourself in the official portal, then submit the observed OFC/consular slots to `POST /manual/snapshots`. The agent persists the observation, detects changes, and sends configured alerts. It withholds a best-pair recommendation until the official OFC/consular ordering, gap, and cross-city rules have been verified and configured. It does **not** automate portal login, scrape pages, or poll the portal. Automated booking is disabled. If an official permitted API or written authorization becomes available, a separate adapter can be added behind the existing compliance gates; do not flip the current flags merely to enable automation.

### Start locally on macOS

```bash
cp .env.local.example .env.local
# Generate a URL-safe PostgreSQL password:
openssl rand -hex 24
# Generate the evidence encryption key:
python3 -c "import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
# Generate the admin API token:
openssl rand -hex 32
# Put the generated values into .env.local, then:
bash scripts/local-smoke-test.sh
```

The script runs the full test suite in the same application image, builds and starts PostgreSQL + Redis + the production-configured manual adapter, verifies authenticated status and analytics endpoints, and leaves the stack running. It does not seed fake appointment slots or fabricate release history.

- API docs: `http://127.0.0.1:8000/docs`
- Health: `http://127.0.0.1:8000/health`
- Authenticated status: `GET /status` with `X-Admin-Token`
- Manual observation ingestion: `POST /manual/snapshots`
- Slot history: `GET /history`
- Timing analysis: `GET /analytics/release-patterns?days=30`

Example manual snapshot payload (replace with the actual values observed in the portal; timestamps must include a timezone):

```json
{
  "scan_id": "manual-2026-12-21-chennai-ofc-001",
  "location": "Chennai",
  "appointment_type": "OFC",
  "observed_at": "2026-12-21T14:26:00+05:30",
  "slots": [
    {
      "location": "Chennai",
      "appointment_type": "OFC",
      "start_time": "2027-01-15T09:00:00+05:30"
    }
  ]
}
```

Submit it with:

```bash
curl -X POST http://127.0.0.1:8000/manual/snapshots \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN" \
  --data @snapshot.json
```

Submit separate observations for each location and appointment type. Do not include passwords, OTPs, security answers, session cookies, barcodes, or unredacted screenshots. The first snapshot establishes a baseline; subsequent genuine observations provide the history used for slot-change analysis. The analytics report first-detection time, not the unknowable exact release time, and withholds predictions until there is sufficient repeated history.

### Operations

```bash
# Follow logs
docker compose --env-file .env.local -f docker-compose.local.yml logs -f agent

# Stop services (preserves PostgreSQL, Redis, and evidence volumes)
docker compose --env-file .env.local -f docker-compose.local.yml down

# Start again
docker compose --env-file .env.local -f docker-compose.local.yml up -d

# Destructive: also deletes all local database/history/evidence volumes
docker compose --env-file .env.local -f docker-compose.local.yml down -v
```

The future 24×7 server deployment uses the same application and adapter boundary. Moving from local to server means changing deployment secrets, host exposure/TLS, backups, monitoring, and operational ownership—not rewriting the appointment logic. Do not expose the local service publicly; the local Compose profile intentionally binds the API to loopback.


## Persistent local Chrome browser

The local Compose stack now includes an always-on Chrome service based on the official
`selenium/standalone-chrome:latest` image. It includes the current stable Google Chrome
build available when the image is pulled, a virtual display, VNC, and a browser viewer.
A small keeper process creates one idle `about:blank` session and checks it every 30
seconds, reconnecting if Chrome or the WebDriver session crashes.

This is browser infrastructure only. It does not sign in to the visa portal, enter
credentials/security answers, inspect appointment pages, scrape availability, or book
appointments. The existing portal compliance gates remain disabled.

### Start / access Chrome on macOS

Run the existing local stack command:

```bash
docker compose --env-file .env.local -f docker-compose.local.yml up -d --build
```

- **Visible browser:** open `http://127.0.0.1:7900` (noVNC; local machine only).
- **WebDriver endpoint:** `http://127.0.0.1:4444` (local machine only).
- **Chrome status:** `http://127.0.0.1:4444/status`.

The browser and keeper use `restart: unless-stopped`. Docker restarts them after a
container/daemon restart while Docker Desktop is running. To refresh to the newest
stable Chrome image published upstream:

```bash
docker compose --env-file .env.local -f docker-compose.local.yml pull chrome
docker compose --env-file .env.local -f docker-compose.local.yml up -d --force-recreate chrome browser-keeper
```

To inspect browser health and logs:

```bash
docker compose --env-file .env.local -f docker-compose.local.yml ps
docker compose --env-file .env.local -f docker-compose.local.yml logs -f chrome browser-keeper
```

To stop the browser only:

```bash
docker compose --env-file .env.local -f docker-compose.local.yml stop browser-keeper chrome
```

Both browser ports are deliberately bound to `127.0.0.1`; do not change this to
`0.0.0.0` or expose the noVNC/WebDriver endpoints publicly. The noVNC viewer has no
password because it is loopback-only. Keep Docker Desktop running and prevent the Mac
from sleeping if you need the browser to remain available continuously. A local Mac
cannot provide 24×7 uptime while powered off, asleep, or disconnected from power/network.
