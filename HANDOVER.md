# Handover — NGNT Geiger Counter

This document is a technical handover for anyone (human or AI assistant) continuing work on this project. It describes the current state of every component, the design decisions made, known issues, and concrete next steps.

Last updated: 2026-12-25 (v3.6.1: the MQTT broker's Alpine packages upgraded at build for four OpenSSL CVEs; v3.6: no device passwords in the database, user and admin guides in `docs/`, reset mail headers and the EHLO name as an admin setting, a DB error no longer logs everyone out, ruff in CI, containers without capabilities and the web app as uid 1000, a Content-Security-Policy with Chart.js served by the app, MariaDB and the app files under `data/`, the database settings as `DB_*`; 2026-11-28 owner decisions: a reading above a counter's alert threshold mails its owner once per crossing, and the login page says why a session ended)

---

## Project summary

A DIY Geiger counter (hardware + firmware) that ships radiation measurements over MQTT to a self-hosted server stack. The server stores measurements in MariaDB and serves a web dashboard with user accounts and per-user device management.

The project lives at: https://github.com/phoen-ix/ngnt-geiger-counter

---

## Current state at a glance

| Area | Status | Notes |
|------|--------|-------|
| Hardware design | Done | Published on Printables, no planned changes |
| Firmware v2.2 (`.ino`) | Done | WiFi, MQTT over TLS, auto-generated pepper, info screen on MQTT failure |
| MQTT broker (Mosquitto) | Done | Auth, ACL, TLS (self-signed, auto-generated), Docker, entrypoint with reload watcher |
| DB schema (`dbinit.sql`) | Done | `users`, `devices`, `password_resets`, `measurements`, `settings` |
| Python subscriber (`mqtt_bro_impulses.py`) | Done | UPDATE-only device status (devices must be pre-registered) |
| Flask dashboard (`app/app.py`) | Done | User accounts, device registration, visibility rules |
| Admin page | Done | Global settings, SMTP config, user management |
| Device provisioning | Done | Web UI → Mosquitto auto-reload (replaces add-device.sh) |
| Password reset | Done | Token-based, email via SMTP |
| Test suite | Done | pytest, mocked DB, no external deps, coverage held at 90 % (`--cov-fail-under`); ruff lint and format check (`ruff.toml`) in CI |
| E2E suite | Done | Playwright in `ngnt-geiger-dockerized/e2e/tests/` against the whole stack (+ Mailpit), `scripts/e2e.sh`; `e2e/COVERAGE.md`, the hand-overs in `tests/usecases/` (`e2e/COVERAGE.c.md`) |
| Docs screenshot tour | Done | Playwright in `ngnt-geiger-dockerized/e2e/docs/`, run by `ngnt-geiger-dockerized/scripts/docs-screenshots.sh` (README "Screenshots") |
| MQTT over TLS | Done | Self-signed certs, `setInsecure()` on ESP8266, ports 8883 (TLS) + 1883 (plain: the subscriber; on the host 127.0.0.1:2883 unless `.env` opens it) |
| Data export (CSV/JSON) | Not started | |
| Grafana integration | Not started | |

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    Physical device                      │
│                                                         │
│  RadiationD v1.1    Wemos D1 R2 (ESP8266)   LCD 20x4   │
│  Geiger-Muller  ──▶  GPIO 12 interrupt  ──▶  I2C       │
│  tube                                                   │
└───────────────────────┬─────────────────────────────────┘
                        │  WiFi → MQTT over TLS (port 8883)
                        │  topic: /<device_id>/impulses
                        │  payload: JSON (see Data contract)
                        ▼
┌─────────────────────────────────────────────────────────┐
│               Docker stack  (ngnt-geiger-dockerized/)   │
│                                                         │
│  ┌──────────────┐     ┌────────────────┐                │
│  │  Mosquitto   │────▶│  Python        │                │
│  │  10.188.1.30 │     │  subscriber    │                │
│  │  :8883 (TLS) │     │  10.188.1.40   │                │
│  │  :1883 (int) │                                       │
│  └──────────────┘     └───────┬────────┘                │
│         ▲                     │ INSERT                  │
│         │ .reload flag        ▼                         │
│         │              ┌────────────────┐               │
│  ┌──────┴───────┐      │    MariaDB     │               │
│  │  Flask       │      │  10.188.1.20   │               │
│  │  10.188.1.10 │◀─────┘                │               │
│  │  → host:1880 │ SELECT                │               │
│  └──────────────┘                                       │
└─────────────────────────────────────────────────────────┘
```

Flask writes `devices.conf` (one `device_id:$7$…` line per device: Mosquitto's PBKDF2-SHA512 password-file hash, never the password) and a `.reload` flag when provisioning devices. Both Flask and Mosquitto mount the same host directory (`./config/mosquitto`), so the flag is visible to both containers. Mosquitto's entrypoint polls for the flag every 5 seconds and regenerates `passwd.txt` (copies those lines in) + sends SIGHUP. On start Flask rewrites plaintext `device_id password` lines of older versions as hashes.

---

## Data contract

### MQTT topic
```
/<device_id>/impulses
```
The topic prefix is the device's MQTT username (e.g. `geiger_aabbcc`). The Python subscriber uses the wildcard `/+/impulses`.

### Message types

**Measurement** (every 60 seconds):
```json
{"id":"geiger_aabbcc","ts":"2026-02-24 14:30:00","cpm":42,"usvh":0.2394}
```

**Connection notice** (on successful (re)connect):
```json
{"id":"geiger_aabbcc","status":"connected"}
```

**Last will** (sent by broker if device disconnects ungracefully):
```json
{"id":"geiger_aabbcc","status":"offline"}
```

---

## Database schema

Database name: `ngnt-geigercounter`. `dbinit.sql` creates and fills it by that name, so `DB_NAME` in `.env` must stay `ngnt-geigercounter`.

### `users` table

```sql
CREATE TABLE users (
  id            INT AUTO_INCREMENT PRIMARY KEY,
  username      VARCHAR(50)  NOT NULL UNIQUE,
  email         VARCHAR(255) DEFAULT NULL,
  password_hash VARCHAR(255) NOT NULL,
  role          ENUM('admin','user') NOT NULL DEFAULT 'user',
  pepper        VARCHAR(64)  DEFAULT NULL,    -- for MQTT credential derivation
  public        BOOLEAN      NOT NULL DEFAULT FALSE,
  pw_version    INT          NOT NULL DEFAULT 0,  -- incremented on password change
  created_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
```

- `pepper`: shared secret for MAC-based MQTT credential derivation. Set per-user in account settings.
- `public`: if TRUE, anonymous visitors and other users can see this user's devices on the dashboard.
- `pw_version`: incremented on every password change. Stored in the session cookie; `before_request` compares it to the DB value and clears the session on mismatch (invalidates other sessions after password change).
- First admin user is auto-created on startup if table is empty.

### `devices` table

```sql
CREATE TABLE devices (
  id              INT AUTO_INCREMENT PRIMARY KEY,
  user_id         INT          NOT NULL,
  device_id       VARCHAR(50)  NOT NULL UNIQUE,   -- MQTT username (geiger_AABBCC)
  mac_address     VARCHAR(17)  NOT NULL,
  display_name    VARCHAR(100) DEFAULT NULL,
  status          ENUM('online','offline') NOT NULL DEFAULT 'offline',
  last_seen       DATETIME     DEFAULT NULL,
  cpm_factor      FLOAT        DEFAULT NULL,
  alert_threshold FLOAT        DEFAULT NULL,
  alerted         BOOLEAN      NOT NULL DEFAULT FALSE,
  provisioned     BOOLEAN      NOT NULL DEFAULT FALSE,
  created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
```

- `device_id` stays UNIQUE for subscriber compatibility (it uses `WHERE device_id = %s`).
- Devices are registered via the web UI, not auto-created by the subscriber.
- The subscriber only does `UPDATE` (no INSERT) — unregistered devices are ignored.
- `ON DELETE CASCADE` ensures user deletion cleans up devices.
- `alert_threshold`: set by the owner on `/devices` (a number ≥ 0; empty = NULL: the `default_alert_threshold` setting applies). The dashboard's dose-rate card turns orange above it, and the subscriber mails the owner (see `alerted`). `cpm_factor` has no UI (the firmware applies its own).
- `alerted`: whether the last reading was above the threshold. The subscriber sets it on each reading; a change to TRUE mails the owner, so there is one mail per crossing, and none again after a restart.
- No password column: the MQTT password is derived from MAC + pepper whenever it is needed. v3.0–3.5 stored it in plaintext in `mqtt_password` (never read); `migrate_schema()` drops that column on start.

### `password_resets` table

```sql
CREATE TABLE password_resets (
  id         INT AUTO_INCREMENT PRIMARY KEY,
  user_id    INT NOT NULL,
  token      VARCHAR(64) NOT NULL UNIQUE,
  expires_at DATETIME NOT NULL,
  used       BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);
```

### `measurements` table

Unchanged from v2.0. Partitioned by `RANGE COLUMNS(measured_at)` with quarterly partitions. No FK to devices — measurements persist even if devices/users are deleted.

### `settings` table

Key-value store for runtime settings. `site_name` is an env var (`SITE_NAME`), not stored here.

| Key | Default | Used by |
|-----|---------|---------|
| `display_timezone` | `Europe/Vienna` | Timestamp display (dashboard, devices, admin) |
| `offline_timeout_minutes` | `5` | Dashboard offline detection |
| `default_cpm_factor` | `0.0057` | Admin page placeholder |
| `default_alert_threshold` | `0.5` | Dashboard dose rate card, alert mail |
| `base_url` | *(empty)* | Password reset email links |
| `smtp_host` | *(empty)* | Reset and alert mail |
| `smtp_port` | `587` | Reset and alert mail |
| `smtp_user` | *(empty)* | Reset and alert mail |
| `smtp_password` | *(empty)* | Reset and alert mail |
| `smtp_from` | *(empty)* | Reset and alert mail |
| `smtp_tls` | `1` | Reset and alert mail |
| `smtp_ehlo_name` | *(empty)* | Reset and alert mail: EHLO name (empty: the From domain) |
| `registration_enabled` | `1` | Register route (open/disabled) |
| `session_timeout_minutes` | `1440` | Session cookie lifetime (admin-configurable) |

---

## File-by-file notes

### `geiger_counter_v2.2.ino`

Changed in v3.3: auto-generates pepper on first boot; reconnect portal replaced with LCD info screen.
Changed in v3.2: uses `WiFiClientSecure` + `setInsecure()` for MQTT over TLS; default port changed from 2883 to 8883.

Key points:
- **Auto-generated pepper** (v3.3) — On first boot (or after flash erase), if `cfgMqttPepper` is empty, the firmware generates 8 random hex chars using `ESP.random()` (hardware RNG) and saves to flash. The WiFiManager portal's pepper field is pre-filled with this value.
- **Info screen on MQTT failure** (v3.3) — After 12 failed MQTT connection attempts, instead of opening a WiFiManager config portal, the LCD displays the device's MAC address, MQTT user ID, and pepper for 2 minutes, then retries. The user can use these values to register the device in the web UI.
- `WiFiClientSecure::setInsecure()` — encrypts the wire but does not verify the server certificate. Prevents passive eavesdropping; does not prevent active MITM. Acceptable for home WiFi.
- If pepper is set and MQTT User/Password are at defaults, the firmware derives credentials from MAC + pepper using HMAC-SHA256.
- The derived `device_id` format is `geiger_<last 6 hex of MAC>`.
- The server's `helpers.py:derive_mqtt_credentials()` must produce identical results.

### `app/app.py`

Single-file Flask app with all routes. Key components:

**CSRF protection:** All POST forms include a `csrf_token` hidden field. Flask-WTF's `CSRFProtect` validates every POST request automatically.

**Rate limiting:** Flask-Limiter on the POSTs of the auth endpoints: login 10 failed sign-ins/min per client address and account (a sign-in that works doesn't count), forgot-password 5/min per address and account, register 5/min per address. The client address is the peer's, or with `TRUSTED_PROXY_HOPS=n` the one n reverse proxies back in `X-Forwarded-For` (werkzeug `ProxyFix`, nothing else from the proxy is trusted). In-memory storage (per worker). No default limits on other routes.

**Session security (`before_request`):** On every authenticated request, one query reads `pw_version`, `role` and the `session_timeout_minutes` setting. A DB error is logged and the session kept (an outage logs nobody out). If the user was deleted, or `pw_version` doesn't match (password was changed elsewhere), or the cookie is older than the session timeout, `end_session()` clears the session and redirects to `/login` with the reason as a flash (owner decision 2026-11-28). The role is always refreshed from the DB, so admin role changes take effect immediately without requiring re-login. The session timeout is checked against the cookie's signature age there (Flask's own check runs before the setting is read, against what the worker last set); `app.permanent_session_lifetime` is the timeout plus 31 days, for the renewed cookie and Flask's check, so the browser still sends a cookie past the timeout and the login page can say why.

**Input validation:** Usernames restricted to `[a-zA-Z0-9_-]` (3-50 chars). User-controlled strings in JS contexts use `|tojson` filter to prevent XSS. Invalid `display_timezone` values fall back to UTC instead of crashing.

**Schema migration:** On startup, `migrate_schema()` applies the schema changes an older `dbinit.sql` lacks (idempotent, every start): it drops `devices.mqtt_password`, adds `devices.alerted` and the `settings` rows added since (`INSERT IGNORE`: `smtp_ehlo_name`).

**Admin bootstrap:** On startup, checks if `users` table is empty. If so, creates `admin` user with random password and saves it to `/app/data/admin_initial_password.txt` (mode 0600); the log only says where it is. The file is deleted when the admin changes their password.

**Routes:**

| Route | Auth | Purpose |
|-------|------|---------|
| `GET /` | None | Dashboard with visibility rules |
| `GET/POST /login` | None | Login form |
| `GET/POST /register` | None | Registration form |
| `GET /logout` | User | Clear session |
| `GET/POST /forgot-password` | None | Request password reset email |
| `GET/POST /reset-password/<token>` | None | Set new password via token |
| `GET/POST /devices` | User | Device list + add/update/delete |
| `GET/POST /account` | User | Profile + change password |
| `GET/POST /admin` | Admin | Settings, SMTP, user management |

**Dashboard visibility:**
- Anonymous: devices where `users.public = TRUE`
- Logged-in user: own devices + public devices
- Admin: all devices

**Device registration flow:**
1. User must have pepper set (the page asks for it in the account settings if not)
2. Validate MAC format (AA:BB:CC:DD:EE:FF)
3. Derive MQTT credentials from MAC + pepper
4. Check for duplicate device_id
5. INSERT into devices table
6. Write `device_id:hash` to `devices.conf` + create `.reload` flag
7. Mosquitto reload watcher picks it up within 5 seconds

### `app/helpers.py`

- `get_db()`: returns a PyMySQL connection from a `DBUtils.PooledDB` pool (synchronous; `close()` hands it back)
- `get_settings()`: loads all settings from DB
- `login_required`, `admin_required`: decorators checking `session['user_id']` / `session['role']`
- `derive_mqtt_credentials(mac, pepper)`: HMAC-SHA256 credential derivation matching firmware
- `provision_device()` / `unprovision_device()`: manage `devices.conf` (Mosquitto `$7$` hashes from `mosquitto_password_hash()`) with file locking (`fcntl.flock`) and `.reload` flag; `hash_legacy_device_passwords()` hashes plaintext lines of older versions on start
- `send_password_reset_email()`: the reset link on `base_url` from DB settings (empty: nothing sent), sent with `mailer.send_mail()`

### `app/mailer.py`

`send_mail(to, subject, body, settings)`: SMTP using the settings from DB (465 = implicit TLS, certificate verified, 10 s timeout), From name `SITE_NAME`, EHLO = the `smtp_ehlo_name` setting or the From domain; Message-ID, Date, `Auto-Submitted`; refuses a placeholder From. Standard library only: the subscriber imports it too (compose mounts `app/` read-only at `/opt/app`, on `PYTHONPATH`).

### `app/templates/`

Jinja2 templates; every page extends `base.html`:
- `base.html` — skeleton with nav (conditional on auth state), flash messages
- `login.html`, `register.html`, `forgot_password.html`, `reset_password.html` — auth forms
- `dashboard.html` — range bar, device dropdown, cards, Chart.js chart, measurements table (the chart's code is `static/dashboard.js`, Chart.js itself `static/chart.umd.js`; no inline script anywhere, see the Content-Security-Policy in `app.py`)
- `devices.html` — device list + add form
- `account.html` — profile + change password
- `admin.html` — global settings (incl. base URL), SMTP settings, user management table

### `app/static/style.css`

Extracted from inline CSS in the former `index.php`/`admin.php`. Dark theme; one `@media (max-width: 640px)` block at the end makes every page fit a phone (the docs tour fails if a page scrolls sideways at 390 px).

### `scripts/pm2/mqtt_bro_impulses.py`

Changed from v2.0:
- `upsert_device()` renamed to `update_device_status()` — uses plain `UPDATE ... WHERE device_id = %s` instead of `INSERT ... ON DUPLICATE KEY UPDATE`
- Returns `bool` indicating if the device exists (rowcount > 0)
- Measurement branch checks the return value — unregistered devices are skipped with a warning log
- The device ID comes from the topic (`/<device_id>/impulses`), which the ACL limits to the device's own login; a payload whose `id` names another device is skipped (it would let any registered counter write readings and status for anyone's device)
- `check_threshold()` runs on each reading before it is queued: above the counter's `alert_threshold` (else `default_alert_threshold`; above as the dashboard's orange), with `devices.alerted` FALSE, it sets the flag and mails the owner's email through the admin's SMTP settings (`mailer.send_mail()` in a thread); at or below, it clears the flag. A failed check or mail is logged, the reading is stored either way
- `reading()` queues only what the `measurements` columns take (a `ts` in the firmware's format, an INT cpm, a finite FLOAT usvh): one refused value fails the whole batch. A failed batch write is retried with backoff, never ends the writer. `tests/test_subscriber.py` runs both tasks against fakes of the broker and the pool

### `scripts/mosquitto/docker-entrypoint.sh`

Enhanced from v2.0:
- Removed `MQTT_GEIGER_USER`/`MQTT_GEIGER_USERPW` provisioning (devices now come from `devices.conf` only)
- `rebuild_passwd()` function truncates `passwd.txt` and rebuilds from scratch
- **TLS cert generation** (v3.2): on first start, generates a self-signed CA + server certificate (RSA 2048, 10-year validity) in `/mosquitto/certs/`. Idempotent — skips if `server.crt` already exists. Certs persist via volume mount.
- Starts Mosquitto as a background process (can't use `exec "$@"` because the watcher needs to run)
- Background reload watcher: polls every 5 seconds for `.reload` flag, calls `rebuild_passwd()` + SIGHUP
- Signal forwarding: traps SIGTERM/SIGINT and forwards to Mosquitto PID
- **Volume mount** (v3.3): the entire `./config/mosquitto` directory is mounted at `/mosquitto/config` (previously individual file mounts, which prevented Flask's `.reload` flag from being visible inside the container)

### `Dockerfiles/DockerfileFlask`

`python:3.15.3-slim-trixie` + Flask, Flask-WTF, Flask-Limiter, PyMySQL, DBUtils, Gunicorn from the hashed `requirements.lock` (`pyproject.toml`, `scripts/lock.sh`). Runs as an unprivileged user (uid 1000, the owner of the checkout's `data/` and `config/mosquitto/`). Runs Gunicorn with 2 workers and `--preload` on port 8000. The `--preload` flag ensures the admin bootstrap runs once in the master process instead of once per worker. The image holds no app code: compose mounts `app/` read-only at `/src` (the working directory) and `data/` and `config/mosquitto/` at `/app/data` and `/app/mosquitto-config`.

### `Dockerfiles/DockerfileMosquitto`

Added in v3.2. Extends `eclipse-mosquitto:2.1.4-alpine` with `openssl` (needed by entrypoint for cert generation), its Alpine packages upgraded at build.

### `Dockerfiles/DockerfileSubscriber`

Uses `aiomqtt` + `aiomysql`, installed from `scripts/pm2/requirements.lock` (its own `pyproject.toml`).

### `tests/` — pytest test suite

The tests run on the host without Docker or external dependencies. All DB access is mocked via `MockCursor`/`MockDB` classes in `testutils.py`.

**Key design decisions:**

- **`MockCursor` position advances on `fetchone()`/`fetchall()`, NOT on `execute()`** — this means INSERT/UPDATE/DELETE queries that don't fetch don't consume a response slot. Responses are queued with `add_response(fetchone=...)` or `add_response(fetchall=...)`.
- **Bootstrap isolation** — `app.py` calls `bootstrap_with_retry()` (`migrate_schema()` + `bootstrap_admin()`) at import time. The session-scoped `app_instance` fixture patches `helpers.get_db` before importing `app` to prevent real DB connections.
- **`before_request` overhead** — every authenticated request makes 1 DB query (user + session timeout setting). The `queue_before_request(cursor)` helper queues it; every test with a logged-in session must call it.
- **`follow_redirects=True` quirk** — when a POST redirects to a GET, `before_request` fires twice (once per request). Tests using `follow_redirects=True` must queue responses for both the POST and the redirected GET.
- **CSRF/rate limiting** — disabled globally via `WTF_CSRF_ENABLED=False` and `RATELIMIT_ENABLED=False`. Dedicated tests in `test_middleware.py` re-enable them to verify they work.

**Files:**

| File | Purpose |
|------|---------|
| `conftest.py` | Fixtures: `app_instance` (session), `mock_cursor` (per-test), `client`, `auth_client`, `admin_client` |
| `testutils.py` | `MockCursor`, `MockDB`, `queue_before_request()`, `queue_settings()` |
| `test_helpers.py` | Unit tests for `helpers.py` functions (credential derivation, provisioning, decorators, email) |
| `test_auth.py` | Login, register, logout, forgot/reset password |
| `test_dashboard.py` | Visibility rules, range/device filtering, empty state |
| `test_devices.py` | Device CRUD, provisioning/unprovisioning |
| `test_account.py` | Profile update, password change validation |
| `test_admin.py` | Settings, SMTP, setting role/public, user management |
| `test_middleware.py` | `before_request` session handling, CSRF, rate limiting |
| `test_subscriber.py` | The MQTT subscriber against fakes: bad readings skipped, a failed write retried |
| `test_routes_access.py` | Walks `app.url_map`: who may open each route (`POLICY`), every guarded one called as each kind of session |
| `test_e2e_hygiene.py` | Scans every e2e and pytest file for steps a person would not take (allowlist with reasons); a use-case spec reaches the stack only through a browser or as a counter |
| `test_hand_kept_lists.py` | Copies kept by hand (mocked settings, form labels, e2e rate limits, the subscriber's locked versions) against their source |

---

## Credentials and secrets

| Secret | Location | Notes |
|--------|----------|-------|
| TLS certificates | `volumes/mosquitto/certs/` (gitignored) | Auto-generated on first start |
| Server-side credentials | `.env` (gitignored) | Template in `.env.example` |
| Flask secret key | `.env` (`FLASK_SECRET_KEY`) | Used for session signing |
| Site name | `.env` (`SITE_NAME`) | Page titles, nav bar, email subjects |
| Initial admin password | `data/app/admin_initial_password.txt` | Deleted on password change |
| MQTT pepper | Per-user in DB (`users.pepper`) + device portal | Same value on both sides |
| Device MQTT passwords | hashed in `config/mosquitto/devices.conf` (gitignored); not stored in the DB, derived from MAC + pepper | Managed by Flask provisioning |
| SMTP password | DB `settings` table | Configured in admin UI |

**Never commit `.env`.** It is in `.gitignore`.

---

## Docker image versions (tested)

| Image | Version |
|-------|---------|
| `mariadb` | 12.3.4 |
| `eclipse-mosquitto` | 2.1.4-alpine |
| `python` (Flask) | 3.15.3-slim-trixie |
| `python` (subscriber) | 3.15.3-slim-trixie |

---

## Known issues / limitations

1. **MQTT TLS uses `setInsecure()`** — The firmware encrypts the MQTT connection but does not verify the server certificate (no protection against active MITM). This is acceptable on a home WiFi network where the primary threat is passive eavesdropping. The plain listener (port 1883) serves the Python subscriber inside the stack; the host publishes it on 127.0.0.1:2883 only, unless `MOSQUITTO_PORTS` in `.env` opens it for a counter older than v3.2 (`tests/test_shipped_config.py` pins the default).

2. **Synchronous DB in Flask** — PyMySQL is synchronous; each request blocks a Gunicorn worker during DB queries. With 2 workers this is fine for small deployments. For higher load, increase workers or switch to an async framework.

3. **Pepper stored in plaintext** — The user's pepper is stored as plaintext in the DB because it needs to be used for credential derivation. Anyone who can read the DB can derive every device's MQTT password from its MAC and the owner's pepper. The DB stores no password itself; `devices.conf` holds only its hash.

4. **In-memory rate limiting** — Flask-Limiter uses in-memory storage, so limits are per Gunicorn worker and reset on restart. For stricter enforcement, configure a shared backend (Redis/Memcached) or use a reverse proxy.

---

## Suggested next steps

### 1. CSV/JSON data export
Add a `/export` route that streams measurements as CSV with appropriate `Content-Disposition` header.

### 2. Grafana integration
Add a `grafana` service to `docker-compose.yml` with MariaDB as a data source.

---

## Development tips

**Viewing MQTT traffic live:**
```bash
docker exec -it ngnt-geiger-mosquitto \
  mosquitto_sub -h localhost -p 1883 \
  -u pythonUSR -P <MQTT_PYTHON_USERPW> -t '#' -v
```

**Tailing the Flask logs:**
```bash
docker logs -f ngnt-geiger-flask
```

**Tailing the Python subscriber logs:**
```bash
docker logs -f ngnt-geiger-subscriber
```

**Inserting a test measurement manually:**
First register a device via the web UI. The DB holds no device password: derive it from the MAC and the owner's
pepper the way the firmware and `helpers.derive_mqtt_credentials()` do, then publish with it:
```bash
python3 -c 'import hashlib, hmac; print(hmac.new(b"<pepper>", b"<mac as aabbccddeeff>", hashlib.sha256).hexdigest()[:16])'
docker exec -it ngnt-geiger-mosquitto \
  mosquitto_pub -h localhost -p 1883 \
  -u <device_id> -P <password> \
  -t /<device_id>/impulses \
  -m '{"id":"<device_id>","ts":"2026-03-01 12:00:00","cpm":15,"usvh":0.0855}'
```

**Connecting to MariaDB directly:**
```bash
docker exec -it ngnt-geiger-mariadb \
  mariadb -u mariadb_usr -p ngnt-geigercounter
```

**Full reset:**
```bash
cd ngnt-geiger-dockerized
docker compose down
sudo rm -rf data/db volumes/mosquitto/data/* volumes/mosquitto/certs/* data/app/* config/mosquitto/devices.conf
docker compose up -d
```
