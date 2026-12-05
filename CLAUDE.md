# NGNT Geiger Counter

@HANDOVER.md

## Commands

All web-app work happens in `ngnt-geiger-dockerized/`.

- Tests (mocked DB, no Docker): `pip install --require-hashes --no-deps -r requirements-dev.lock && ruff check . && ruff format --check . && python -m pytest`
  (coverage of `app/` and `scripts/pm2/` held at 90 %; a subset runs with `--no-cov`)
- Lock (after changing `pyproject.toml` or `scripts/pm2/pyproject.toml`): `mise x uv@0.13.13 -- bash scripts/lock.sh . scripts/pm2`
  (the web app + tests, and the subscriber; `tests/test_hand_kept_lists.py` checks the dev lock pins the subscriber's versions)
- Docs screenshots (Docker + Node 26): `cd e2e && npm ci && npx playwright install chromium && cd .. && scripts/docs-screenshots.sh`
  (`PORT_BASE=24800 …` on the fleet VM, wrapped in `slot heavy ngnt-geiger-counter -- …`)
- E2E checks (Node 26, no Docker): `cd e2e && npm ci && npm run typecheck && npm run lint && npm run format:check`
  (`npm run format` rewrites)
- E2E (Docker + Node 26, whole stack incl. Mosquitto, subscriber, Mailpit): `scripts/e2e.sh [playwright args]`
  (`PORT_BASE=24800 …` via `slot heavy` on the fleet VM). `e2e/COVERAGE.md` maps features to tests; keep it current.
- Fleet: `fleet check ngnt-geiger-counter` (ruff + pytest + pip-audit; `--e2e` adds the e2e suite, `--with docs` the tour)
- Firmware: Arduino IDE only, no build in CI.

## Invariants

- `helpers.derive_mqtt_credentials()` and the firmware (`geiger_counter_v2.2.ino`) must derive the same
  username/password from MAC + pepper. Change both or neither.
- `dbinit.sql` creates and `USE`s the database `ngnt-geigercounter` by name; `DB_NAME` must stay that.
- The app's database settings are `DB_HOST`/`DB_PORT`/`DB_USER`/`DB_PASSWORD`/`DB_NAME` (web app and subscriber);
  `.env` holds `DB_*` and `DB_ROOT_PASSWORD`, and compose hands them to the mariadb image as its own `MARIADB_*`.
- The subscriber reaches MariaDB and Mosquitto by IP (`DB_HOST: ${IPV4_NETWORK}.20` / `.30`), not by alias: keep the static
  `ipv4_address` entries. `IPV4_NETWORK` must be a /24 no other Docker network on the host uses.
- `docker-compose.yml` is the production stack: fixed `container_name`s, bridge name `br-ngnt-geiger`, bind mounts
  into the checkout (`data/`, `volumes/`, `config/mosquitto/`, `app/`). Throwaway stacks only via
  `docker-compose.e2e.yml` with an explicit project name (`ngnt-geiger-counter_docs` / `ngnt-geiger-counter_e2e`) and
  `--env-file .env.example`; never project `ngnt-geiger-dockerized` (what a bare `docker compose` here calls itself).
- Fleet VM: port block 24800–24809, 127.0.0.1 only. Never touch the live stacks (`phytotron-*`, `vib-*`).
- The Flask image holds only the dependencies; the app is `app/`, mounted read-only at `/src`. Keep it outside
  `/app`, where `data/app/` and the Mosquitto config dir are mounted: mounts nested in a bind-mounted `app/` leave
  root-owned dirs in the checkout. Gunicorn runs with `--preload` so the admin bootstrap happens once.
- Every service has `no-new-privileges`, `cap_drop: [ALL]` and pid and memory limits. Flask runs as uid 1000
  (`DockerfileFlask`) on a read-only root filesystem: `data/app/` and `config/mosquitto/` must belong to uid 1000
  (`data/app/.gitkeep` keeps the directory in the checkout so Docker never creates it as root). MariaDB's
  datadir is `data/db/`, outside the web app's mount. MariaDB and
  Mosquitto add back only what their entrypoints need; each `cap_add` line in `docker-compose.yml` says what
  for. A new step in `scripts/mosquitto/docker-entrypoint.sh` may need a capability: run the e2e suite.
- Every new form needs the hidden `csrf_token` field (Flask-WTF `CSRFProtect` checks every POST).
- Tests: `MockCursor` advances on `fetchone()`/`fetchall()`, not on `execute()`; every logged-in request needs
  `queue_before_request(cursor)` (twice with `follow_redirects=True`). Details in HANDOVER.md.
- Every response carries a Content-Security-Policy (`app.py`, `after_request`): scripts and styles from the
  app only, no inline script. Page behaviour lives in `app/static/` (`app.js`: `data-confirm` forms and
  `data-autosubmit` selects; `dashboard.js`: the chart, fed by the `#chart-data` JSON block), and Chart.js 4.6.2 is
  vendored there as `chart.umd.js` (`npm pack chart.js@<version>`, its `package/dist/chart.umd.js`, header kept). Never add an inline `<script>`, an
  `on…=` attribute or a third-party URL to a template: `tests/test_csp.py` and the e2e guard fail on it.
- E2E: every test owns its users/devices (`uid()`, SQL in `e2e/tests/support.ts`; the dashboard's device filter
  only renders with two visible counters, so a test that reads it creates both); sign-ins go through
  `signIn()`/`submitForm()`, except in the use cases. Failed sign-ins and reset requests are limited per address
  and account, so a test's own accounts never meet them; only registering (5/min per address, one address for the
  whole suite) waits out a 429 (`auth.spec.ts`). Specs that change site-wide settings belong in `global.spec.ts` (runs alone, restores
  the defaults); `limits.spec.ts` runs last; every other spec runs in `main` without being listed. `repeat.spec.ts`
  does each repeatable action twice in a row. `scripts/e2e.sh` first type-checks and lints `e2e/` (`npm run typecheck`:
  TypeScript 7 on the fleet's strict `tsconfig.base.json`; `npm run lint`: ESLint, typescript-eslint
  strict + stylistic, older findings parked in `e2e/eslint-suppressions.json`, never added to by hand).
- Use cases (`e2e/tests/usecases/`, `e2e/COVERAGE.c.md`): one hand-over per test, followed to the last person.
  Everyone logs in through the form in their own browser (`browserOf`, the admin too), what is handed over is what
  is used (the password file, the mail, the counter's MAC and pepper), and a spec imports only `./lib`: no SQL,
  HTTP, saved session or `mqttPublish` (`given` in `lib.ts` makes the background facts; pinned by
  `tests/test_e2e_hygiene.py`). `first-run.spec.ts` sets the bootstrap admin's password and the reset mail in
  its own `firstrun` project before `setup.ts`, so it needs the fresh stack `scripts/e2e.sh` starts;
  `usecases/global.spec.ts` runs in `global` beside `global.spec.ts` (`workers: 1`).
- Test hygiene: `tests/test_e2e_hygiene.py` scans every e2e and pytest file for steps a person would not take
  (sleeps, forced or synthetic events, actions inside `expect.poll`/loops, page scripts that change the page);
  a kept use goes on its allowlist with a count and a reason. A failing test is a product finding: never bend it.
- Access: `tests/test_routes_access.py` walks `app.url_map`; a new route fails until `POLICY` says who may open it.
- `devices.conf` holds `device_id:$7$…` hashes (Mosquitto password-file format), never a password; the Mosquitto
  entrypoint copies them into `passwd.txt`. The initial admin password goes only to `data/app/admin_initial_password.txt`.
- `app/mailer.py` (SMTP for the reset and the alert mail) is standard library only: the subscriber imports it
  (compose mounts `app/` read-only at `/opt/app`, on `PYTHONPATH`).
- The subscriber takes the device ID from the MQTT topic (the ACL ties it to the device's login), never from the
  payload's `id`.
- Screenshot names in `docs/screenshots/` are stable (README and the gallery link them). The tour's readings end at
  the start of the current UTC hour, so regenerating in another hour changes the dashboard timestamps.
