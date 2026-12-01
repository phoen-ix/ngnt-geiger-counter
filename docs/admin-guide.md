# Geiger counter admin guide

The admin's tasks in the web dashboard, plus backups, upgrades and a reset of the Docker stack.

Audience: users with the **admin** role, and whoever runs the server. Installing the stack: [README](../README.md#quick-start). Everyday use (dashboard, adding a counter): [user guide](user-guide.md). Every screen: [screenshot gallery](screenshots/README.md).

**Contents:** [What admins can do](#what-admins-can-do) · [First sign-in](#first-sign-in) · [Global settings](#global-settings) · [Password-reset email (SMTP)](#password-reset-email-smtp) · [Managing users](#managing-users) · [Who sees which counters](#who-sees-which-counters) · [Sign-in limits and a reverse proxy](#sign-in-limits-and-a-reverse-proxy) · [Counters without TLS](#counters-without-tls) · [Backups](#backups) · [Upgrading](#upgrading) · [Reset](#reset)

## What admins can do

Everything sits on one page, **Admin** in the top bar, at `/admin`. The role checks in the code:

| What | Check |
|------|-------|
| **Admin** link in the top bar | `session.role == 'admin'` (`base.html`) |
| `/admin` (settings, SMTP, users) | `@admin_required`: signed out goes to `/login`, other roles to the dashboard |
| Every counter on the dashboard | `role == 'admin'` in `dashboard()` |

The role is read from the database on every request, so a role change applies at the user's next page load. Admins use **Devices** and **Account** like everyone else ([user guide](user-guide.md)).

<img src="screenshots/admin.png" alt="Admin page: global settings, SMTP settings and the user list with role, visibility, device count and creation date" width="800">

## First sign-in

On its first start the stack creates the user `admin` with a random password and writes it only to `data/app/admin_initial_password.txt` (owned by uid 1000, the web app's user; mode 0600), never to the logs.

1. Read the password ([README, step 3](../README.md#quick-start)): `docker compose exec ngnt-geiger-flask cat /app/data/admin_initial_password.txt`
2. Open `http://<your-server>:1880`, click **Login** and sign in as `admin`.
3. **Account** → **Change Password**: set your own. This deletes `admin_initial_password.txt`.
4. **Admin** → **Global Settings**: set **Base URL** to the address users open, e.g. `https://geiger.example.com`. Click **Save Settings**.
5. If users should be able to reset forgotten passwords, set up [SMTP](#password-reset-email-smtp).

The name in the header and in emails is `SITE_NAME` in `.env`, not an admin setting.

## Global settings

**Admin** → **Global Settings**, then **Save Settings**. An invalid value is rejected with a message and nothing is saved.

| Setting | Default | Effect |
|---------|---------|--------|
| **Base URL** | empty | Start of the link in password-reset emails. Empty: no reset mail is sent (the link would lead nowhere). |
| **Display Timezone** | `Europe/Vienna` | Timestamps on the dashboard, **Devices** and the user list. A tz database name such as `Europe/Berlin`. |
| **Offline Timeout (minutes)** | `5` | A counter shows as offline when its last message is older than this, or when the broker reported it gone. |
| **Default CPM Factor** | `0.0057` | Greyed out: each counter converts CPM to µSv/h itself (**CPM Factor** in its setup portal). |
| **Default Alert Threshold (μSv/h)** | `0.5` | Above this the dashboard's **Dose rate** card turns orange and the owner gets one alert email, for every counter whose owner set no threshold of its own on **Devices**. |
| **Session Timeout (minutes)** | `1440` | How long a sign-in lasts after the user's last page load. Past it, the user's next click leads to the login page with **You were signed out after being idle**. |
| **Registration** | **Open** | **Disabled**: the **Register** page sends visitors back to the login page with **Registration is currently disabled.** |

There is no form to create a user: people register themselves. To add someone while registration is disabled, set it to **Open** until they have registered.

## Password-reset email (SMTP)

**Admin** → **SMTP (Password Reset and Alert Email)**, then **Save SMTP**. The same server sends the alert email: when a reading goes above a counter's alert threshold, the MQTT subscriber mails the counter's owner once, and again only after a reading at or below it.

| Field | Default | Notes |
|-------|---------|-------|
| **SMTP Host** | empty | Empty: no reset or alert mail is sent. |
| **SMTP Port** | `587` | |
| **SMTP User**, **SMTP Password** | empty | Leave **SMTP User** empty for a server without login. The page never shows the stored password: left empty, it is kept; saved without a user, it is cleared. |
| **From Address** | empty | `Name <address>` or an address (the name defaults to `SITE_NAME`). Empty: the **SMTP User** is the sender. An address at `example.com`, `.local` or without a dot in the domain sends nothing. |
| **EHLO Name** | empty | The name the app greets the mail server with (EHLO). Empty: the domain of the sender. Letters, digits, dots and hyphens only. |
| **Use STARTTLS** | **Yes** | **No** sends without encryption (e.g. a relay on port 25). Port `465` is always implicit TLS. The server certificate is verified. |

To test, enter an email address under **Account**, sign out and use **Forgot password?** with your username. A mail that fails or is not sent is only logged (`docker logs ngnt-geiger-flask`, a line starting `reset mail`); the page shows the same answer either way. The link is valid for one hour. Only users with an email address in their account get one.

## Managing users

**Admin** → **Users** lists every account with **Email**, **Role**, **Public**, the number of **Devices** and when it was **Created**.

- **Make someone admin or user:** click the button in **Role** (it shows the current role). Your own role button is disabled.
- **Show or hide someone's counters:** click the button in **Public** (**Yes**/**No**). This is the same setting as **Public profile** on that user's **Account** page.
- Both buttons set the other value, they don't flip it: a double click, or the same button in a tab opened before the change, changes nothing and says so (e.g. **alice is already admin.**).
- **Delete a user:** click **Delete** and confirm. The broker stops accepting their counters, the account and its counters are removed, and the user is signed out at their next request (the login page says **This account no longer exists**). Their stored readings stay in the database but no longer appear. There is no **Delete** on your own row.

You can't edit another user's email, pepper or password. A user who forgot their password and has no email address can't get back in; they can register a new account.

## Who sees which counters

| Who | Sees on the dashboard |
|-----|-----------------------|
| Visitors (not signed in) | Counters of users whose profile is public |
| Signed-in users | Their own counters plus all public ones |
| Admins | Every counter |

New accounts start private. **Devices** always lists only your own counters, also for admins.

## Sign-in limits and a reverse proxy

The forms that try passwords or send mail are limited per client address:

| Form | Limit | What counts |
|------|-------|-------------|
| **Login** | 10 a minute | Failed sign-ins, per address and account. A sign-in that works, or opening the page, never counts. |
| **Forgot password** | 5 a minute | Requests, per address and account. |
| **Register** | 5 a minute | Sign-ups, per address. |

Past the limit the form answers **429 Too Many Requests** until the minute is over. So one person mistyping their password locks out nobody else in the same home or office. Each of the web app's two workers counts on its own, and a restart forgets the counts.

**Behind a reverse proxy** (nginx, Traefik, Caddy, …) every request arrives from the proxy's address. Set `TRUSTED_PROXY_HOPS` in `.env` to the number of proxies in front of the app that add `X-Forwarded-For` (one proxy: `1`), then `docker compose up -d`. The app then takes the address the outermost proxy saw. Leave it at `0` (the default) when browsers reach port 1880 directly: with a higher value anyone could name their own address in that header.

## Counters without TLS

Counters send over TLS to port `8883` (firmware v3.2 and later). The broker's plain port is published on the server itself only (`MOSQUITTO_PORTS=127.0.0.1:2883:1883` in `.env`), for tools running there. A counter with older firmware connects without TLS to port `2883`: to let it in from the network, set `MOSQUITTO_PORTS=2883:1883` in `.env` and run `docker compose up -d`. Its login and readings then cross the network unencrypted; update its firmware and set the port back when you can.

## Backups

The state lives in the checkout's `ngnt-geiger-dockerized/` directory:

| What | Where | Holds |
|------|-------|-------|
| Database | `data/db/` (MariaDB `ngnt-geigercounter`) | Users, counters, settings (incl. SMTP password), readings |
| Device logins | `config/mosquitto/devices.conf` | One password hash per registered counter; the broker reads it at start-up |
| Configuration | `.env` | Database and MQTT passwords, `FLASK_SECRET_KEY` |
| TLS certificate | `volumes/mosquitto/certs/` | Self-signed, made on first start. Counters don't check it, so a new one works too. |

`data/app/` holds only the initial admin password, `volumes/mosquitto/data/` nothing (persistence is off). Back up the database with a dump; copying `data/db/` while it runs is not safe. In `ngnt-geiger-dockerized/`:

```bash
docker compose exec -T ngnt-geiger-mariadb sh -c \
  'mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" --single-transaction --routines --events --databases ngnt-geigercounter' \
  > geiger-$(date +%F).sql
sudo cp config/mosquitto/devices.conf .env /path/to/backup/
```

`--routines --events` keep the procedure and the monthly event that add new partitions to the readings table.

**Restore** (on this or a fresh checkout):

1. `docker compose down`
2. Put `.env` and `config/mosquitto/devices.conf` back.
3. `docker compose up -d ngnt-geiger-mariadb` and wait until `docker compose logs ngnt-geiger-mariadb` shows `ready for connections`.
4. Import the dump:
   ```bash
   docker compose exec -T ngnt-geiger-mariadb sh -c 'mariadb -uroot -p"$MARIADB_ROOT_PASSWORD"' < geiger-2026-11-06.sql
   ```
5. `docker compose up -d`

The dump replaces the tables. Keep `devices.conf` and the database from the same time: a counter registered after the backup is missing from both.

## Upgrading

Take a [backup](#backups) first. Then, in `ngnt-geiger-dockerized/`:

```bash
git pull
docker compose up -d --build --force-recreate
```

`--force-recreate` matters: the web app and the subscriber run from the mounted checkout, so only a new container picks up their code. On start Flask applies the schema changes an older database lacks.

A host that runs only the dashboard and its database (the broker stopped, for instance because another stack holds port 8883) names those two in every `up` on this page, or a bare `up` starts the broker and the subscriber too: `docker compose up -d --build --force-recreate ngnt-geiger-mariadb ngnt-geiger-flask`.

### MariaDB

- **Version:** `DOCKER_IMAGE_MARIADB_TAG` in `.env` (`.env.example` ships `12.3.4`). An existing install keeps its own value until you change it.
- **In-place upgrade:** the service sets `MARIADB_AUTO_UPGRADE=1`, so after raising the tag the container upgrades `data/db` on its first start.
- **Dump first:** a major-version upgrade cannot be rolled back.

### Database settings are `DB_*` (from v3.5 or earlier)

The web app and the subscriber read their database login as `DB_*`. Rename these keys in `.env` before the `up`
(the values stay):

| Old key | New key |
|---------|---------|
| `MARIADB_ROOT_PASSWORD` | `DB_ROOT_PASSWORD` |
| `MARIADB_USER` | `DB_USER` |
| `MARIADB_PASSWORD` | `DB_PASSWORD` |
| `MARIADB_DATABASE` | `DB_NAME` |

```bash
sed -i -e 's/^MARIADB_ROOT_PASSWORD=/DB_ROOT_PASSWORD=/' -e 's/^MARIADB_USER=/DB_USER=/' \
  -e 's/^MARIADB_PASSWORD=/DB_PASSWORD=/' -e 's/^MARIADB_DATABASE=/DB_NAME=/' -e '/^MARIADB_TIMEZONE=/d' .env
```

`MARIADB_TIMEZONE` goes: the MariaDB image never read it. Inside the MariaDB container the keys keep the image's
names, so the backup commands below are unchanged.

### The database and the password file move into `data/` (from v3.5 or earlier)

MariaDB's data directory is `data/db/` (it was `volumes/mariadb/`), and the web app's directory is `data/app/` (it was `data/`), so the web app no longer sees the database's files. Stop the stack and move both, instead of the plain pull above:

```bash
docker compose down
sudo mv volumes/mariadb data/db
git pull
# only if it is still there (the first password change deletes it):
sudo mv data/admin_initial_password.txt data/app/
docker compose up -d --build --force-recreate
```

`data/app/` comes with the pull; if your uid is not 1000, hand it over as in the [README](../README.md#quick-start) (`sudo chown -R 1000:1000 data/app`).

### Behind a reverse proxy (from v3.5 or earlier)

The sign-in limits now count per client address. Behind Traefik (or any one proxy that adds `X-Forwarded-For`), add `TRUSTED_PROXY_HOPS=1` to `.env` before the `up`; without it every visitor shares the proxy's address ([Sign-in limits and a reverse proxy](#sign-in-limits-and-a-reverse-proxy)).

### The plain MQTT port (from v3.5 or earlier)

New installs publish the plain MQTT port on `127.0.0.1` only. An existing `.env` keeps `MOSQUITTO_PORTS=2883:1883`, open to the network: change it to `127.0.0.1:2883:1883` unless a counter still needs it ([Counters without TLS](#counters-without-tls)).

### Stored device passwords (from v3.5 or earlier)

On its next start Flask removes the device passwords older versions kept:

- **Database:** v3.0–3.5 wrote each device's MQTT password in plaintext into `devices.mqtt_password` (never read). The column is dropped.
- **`devices.conf`:** plaintext `device_id password` lines from v3.4 or earlier become Mosquitto hashes.

Registered counters keep working: their login is derived from MAC + pepper as before.

### The web app no longer runs as root (from v3.5 or earlier)

The web app's container runs as uid 1000 and without Linux capabilities. What the old root container wrote belongs to root, so hand it over once after pulling, before the `up`:

```bash
sudo chown -R 1000:1000 data/app
# only if a counter was ever registered (the file exists):
sudo chown 1000:1000 config/mosquitto/devices.conf
```

Without it the admin's next password change ends in an error page (the initial-password file in `data/app/` cannot be deleted; the new password is set all the same), and no counter can be registered or removed (`devices.conf`). `config/mosquitto/passwd.txt` stays root's: the Mosquitto entrypoint rebuilds it.

### Leftovers in `app/` (from v3.4 or earlier)

Older versions mounted `app/` read-write at `/app` with `data/` and `config/mosquitto/` nested inside. Docker left root-owned `app/data/`, `app/mosquitto-config/` (empty mount points) and `app/__pycache__/` in the checkout. The app is now mounted read-only at `/src`. After pulling, recreate the container and remove them once:

```bash
docker compose up -d ngnt-geiger-flask
sudo rm -rf app/data app/mosquitto-config app/__pycache__
```

## Reset

Wipes all users, counters, readings and device logins and starts like a new install (a new `admin` password in `data/app/`). The containers write these files as root, uid 1000 and the MariaDB user, hence `sudo`. `data/app/` itself stays (the web app, uid 1000, could not write into a directory Docker creates anew as root):

```bash
docker compose down
sudo rm -rf data/db volumes/mosquitto/data/* volumes/mosquitto/certs/* data/app/* config/mosquitto/devices.conf
docker compose up -d
```

`devices.conf` has to go too: Flask skips a counter whose ID is already in it, so a counter registered again with another pepper would keep its old, now wrong, login.
