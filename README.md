# US H-1B Appointment Agent (Revised V2 — Compliance-Gated Architecture)

A deterministic, compliance-gated appointment monitoring, pairing optimization, evidence, alerting, and booking-orchestration framework built with Python, FastAPI, SQLAlchemy 2.0 (PostgreSQL / SQLite), Redis, Fernet encryption, APScheduler, and Telegram/email integrations.

> **Important Compliance Finding (Gates #1 & #2):**  
> As of this build, **`usvisascheduling.com` / USTravelDocs Terms of Use explicitly prohibit automated access, bots, crawlers, scripts, and unauthorized browser extensions**. Automated activity triggers `Access Limitation` blocks (24 hours to weeks) and risks appointment cancellation.  
> Accordingly, this repository **intentionally omits any live `usvisascheduling.com` browser automation, login scripting, scraping, stealth, CAPTCHA/MFA bypass, fingerprint spoofing, proxy/IP rotation, or rate-limit evasion**. By default it runs in safe **`manual` snapshot mode** (human-in-the-loop), plus a **`mock` simulator** for end-to-end verification of all orchestration, safety, and recovery flows.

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
| 3 | Validate official appointment pairing & location rules | Verified as configurable defaults: OFC precedes Consular, tied pair, cross-city allowed where portal permits (hub concentration varies live) |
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
- **Monitoring Scheduler** (`scheduler.py`): Minute `23/26` and `53/56` heuristic windows + bounded randomized intervals, **strictly gated** behind `polling_permitted`, hourly request budget, and hard rate-limit cooldowns.
- **Notifications & Commands** (`notifications.py`): Telegram Bot API + SMTP email with deduplication and secret redaction, daily **23:59 `Asia/Kolkata`** report, and commands `/status`, `/slots`, `/best`, `/screenshots`, `/rate`, `/history`, `/report`, `/health`, `/pause`, `/resume`, `/stop`.
- **FastAPI Admin & Health API** (`api.py`): `/health`, `/status`, `/slots`, `/best`, `/screenshots`, `/rate`, `/history`, `/report`, `/manual/snapshots`, `/scan`, `/pause`, `/resume`, `/stop`.

## Cloud 24x7 Deployment

This service is designed to run continuously on a cloud host (e.g., AWS EC2/ECS, GCP Cloud Run/Compute Engine, DigitalOcean Droplet, Render, or Railway) rather than locally:

- **Lifespan-managed 24x7 scheduler (`main.py`):** `uvicorn h1b_agent.main:create_cloud_app --factory` starts APScheduler inside FastAPI's lifespan for:
  - `watchdog_check` (default every 60s) with notification escalation
  - `scheduled_scan_tick` (default every 60s; safe no-op unless `ComplianceGate` permits polling)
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

These changes do not introduce live portal access. The manual/mock adapter boundary and all existing compliance gates remain in place.


## Local simulation deployment (no visa portal access)

Use the local-only Compose stack to exercise the scheduler, slot change detection, history analytics, and API. It uses SQLite and `MockPortalAdapter`; it does not log into or contact a visa portal. Automated booking is hard-disabled in this local profile.

```bash
cp .env.local.example .env.local
# Optional: set LOCAL_ADMIN_TOKEN in .env.local, then export it in your shell.
export LOCAL_ADMIN_TOKEN="replace-with-a-long-local-test-token"
docker compose --env-file .env.local -f docker-compose.local.yml build
docker compose --env-file .env.local -f docker-compose.local.yml run --rm agent pytest -q
docker compose --env-file .env.local -f docker-compose.local.yml up -d
curl http://127.0.0.1:8000/health
```

Authenticate admin requests with `X-Admin-Token: $LOCAL_ADMIN_TOKEN`. Seed synthetic slots and test one simulated release:

```bash
curl -X POST http://127.0.0.1:8000/dev/demo/seed -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN"
curl -X POST http://127.0.0.1:8000/scan -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN"
curl -X POST http://127.0.0.1:8000/dev/demo/release -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN"
curl -X POST http://127.0.0.1:8000/scan -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN"
curl "http://127.0.0.1:8000/analytics/release-patterns?days=30" -H "X-Admin-Token: $LOCAL_ADMIN_TOKEN"
```

The scheduler ticks every 15 seconds, runs randomized background checks every 15–30 minutes, and gives additional priority to once-per-hour :26 and :56 windows. It does not perform a special :23/:53 login. These timings are only a testable heuristic; real portal login automation remains disabled. The local profile uses a higher request budget because it talks only to the in-process simulator; do not copy that budget to any real service.

Slot timing analytics use the timestamp at which a new slot was first observed, not the unknown true release time. They compare detections against the number of checks in each five-minute bucket to reduce sampling-cadence bias. Forecasts remain disabled until at least 100 post-baseline observations and 10 addition-detection scans exist. No historical data is fabricated; the local database starts empty.
