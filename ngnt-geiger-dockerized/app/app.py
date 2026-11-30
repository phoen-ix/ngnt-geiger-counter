import contextlib
import logging
import math
import os
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, flash, redirect, render_template, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect
from itsdangerous import BadSignature
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from helpers import (
    admin_required,
    derive_mqtt_credentials,
    get_db,
    get_settings,
    hash_legacy_device_passwords,
    login_required,
    provision_device,
    send_password_reset_email,
    unprovision_device,
)

logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET_KEY"]
csrf = CSRFProtect(app)
# The client's address: the peer's, or behind a reverse proxy the one exactly TRUSTED_PROXY_HOPS
# proxies back in X-Forwarded-For (what the client wrote in front of it is not believed).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=int(os.environ.get("TRUSTED_PROXY_HOPS", "0")), x_proto=0)
limiter = Limiter(get_remote_address, app=app, storage_uri="memory://", default_limits=[])


def address_and_account():
    """Rate-limit key: one person mistyping their password locks out nobody else behind the same address."""
    return f"{get_remote_address()}/{request.form.get('username', '').strip().lower()}"


# ── Template context ─────────────────────────────────────────────────────────

SITE_NAME = os.environ.get("SITE_NAME", "NGNT Geiger Counter")


@app.context_processor
def inject_site_name():
    return {"site_name": SITE_NAME}


# Everything a page loads comes from this app: no inline script (handlers live in
# static/app.js, the chart in static/dashboard.js, Chart.js itself in static/), no
# other origin. style="" attributes are allowed, <style> elements are not.
CONTENT_SECURITY_POLICY = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "style-src-attr 'unsafe-inline'",
        "img-src 'self' data:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


@app.after_request
def content_security_policy(response):
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    return response


@app.before_request
def refresh_session():
    """Verify logged-in user still exists, password hasn't changed, and refresh role."""
    if "user_id" not in session or request.endpoint == "static":
        return
    try:
        db = get_db()
        try:
            with db.cursor() as cur:
                # One round trip: the user and the session timeout setting.
                cur.execute(
                    "SELECT pw_version, role, (SELECT `value` FROM settings "
                    "WHERE `key` = 'session_timeout_minutes') AS session_timeout "
                    "FROM users WHERE id = %s",
                    (session["user_id"],),
                )
                user = cur.fetchone()
        finally:
            db.close()
    except Exception:
        # A DB hiccup is no reason to log everyone out: keep the session as it is.
        logger.exception("refresh_session: DB check failed, keeping the session")
        return
    if not user:
        return end_session("This account no longer exists")
    if "pw_version" in session and user["pw_version"] != session["pw_version"]:
        return end_session("Your password was changed on another device")
    lifetime = timedelta(minutes=int(user["session_timeout"] or 1440))
    # Flask checked the cookie's age before this request read the setting, against the lifetime
    # this worker set last (Flask's 31 days after a start): check it against the setting.
    try:
        app.session_interface.get_signing_serializer(app).loads(
            request.cookies[app.session_interface.get_cookie_name(app)], max_age=lifetime.total_seconds()
        )
    except BadSignature:
        return end_session("You were signed out after being idle")
    session["role"] = user["role"]
    session["pw_version"] = user["pw_version"]
    session.permanent = True
    # For the cookie this response renews (one request at a time per gunicorn worker), and the age
    # Flask checks the next one against. 31 days past the timeout: the session ends at the timeout
    # (above), and the cookie the browser still sends after it lets /login say why.
    app.permanent_session_lifetime = lifetime + timedelta(days=31)


def end_session(reason):
    """Signs the person out and sends them to /login, which shows the reason."""
    session.clear()
    flash(reason, "error")
    return redirect(url_for("login"))


# ── Admin bootstrap ─────────────────────────────────────────────────────────


def bootstrap_admin():
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS cnt FROM users")
        if cur.fetchone()["cnt"] == 0:
            password = secrets.token_urlsafe(20)
            pw_hash = generate_password_hash(password)
            cur.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'admin')",
                ("admin", pw_hash),
            )
            # Only into the owner-only file: container logs are kept and shipped.
            os.makedirs("/app/data", exist_ok=True)
            fd = os.open("/app/data/admin_initial_password.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(f"Username: admin\nPassword: {password}\n")
            print("[bootstrap] admin account created; password in data/app/admin_initial_password.txt", flush=True)
    db.close()


def migrate_schema():
    """Schema changes for databases created by an older dbinit.sql. Runs on every start, so idempotent."""
    db = get_db()
    try:
        with db.cursor() as cur:
            # v3.0-3.5 wrote every device's MQTT password here in plaintext; nothing read it.
            cur.execute("ALTER TABLE devices DROP COLUMN IF EXISTS mqtt_password")
            # The subscriber's alert mail (2026-11-28) keeps which side of the threshold a counter is on.
            cur.execute(
                "ALTER TABLE devices ADD COLUMN IF NOT EXISTS alerted BOOLEAN NOT NULL DEFAULT FALSE "
                "AFTER alert_threshold"
            )
            # Settings rows added after dbinit.sql seeded the database (it runs only on a new one).
            cur.execute("INSERT IGNORE INTO settings (`key`, `value`) VALUES ('smtp_ehlo_name', '')")
    finally:
        db.close()


# Run bootstrap with retries (DB might not be ready)
def bootstrap_with_retry():
    print("[bootstrap] waiting for database...", flush=True)
    error = None
    for _ in range(30):
        try:
            migrate_schema()
            bootstrap_admin()
            return
        except Exception as e:
            error = e
            time.sleep(2)
    print(f"[bootstrap] gave up after 60s: {error!r}", flush=True)


bootstrap_with_retry()
hash_legacy_device_passwords()


# ── Timezone helper ──────────────────────────────────────────────────────────


def utc_to_local(utc: datetime | str, tz_name: str) -> str:
    if isinstance(utc, str):
        utc = datetime.strptime(utc, "%Y-%m-%d %H:%M:%S")
    dt = utc.replace(tzinfo=UTC)
    try:
        local = dt.astimezone(ZoneInfo(tz_name))
    except KeyError:
        local = dt  # fall back to UTC on unknown timezone name
    return local.strftime("%Y-%m-%d %H:%M:%S")


def localize_measured_at(row: dict, tz_name: str) -> None:
    """Add 'measured_at_local' key to a measurement dict."""
    row["measured_at_local"] = utc_to_local(row["measured_at"], tz_name)


def is_device_online(device: dict, offline_timeout: int) -> bool:
    if device.get("status") == "offline":
        return False
    last_seen = device.get("last_seen")
    if not last_seen:
        return False
    if isinstance(last_seen, str):
        last_seen = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S")
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=UTC)
    age_min = (datetime.now(UTC) - last_seen).total_seconds() / 60
    return age_min <= offline_timeout


# ── Auth routes ──────────────────────────────────────────────────────────────


@app.route("/login", methods=["GET", "POST"])
@limiter.limit(
    "10/minute",
    methods=["POST"],
    key_func=address_and_account,
    deduct_when=lambda response: response.status_code == 200,
)  # failed: the form again
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        with db.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE username = %s", (username,))
            user = cur.fetchone()
        db.close()
        if user and check_password_hash(user["password_hash"], password):
            session.permanent = True
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["role"] = user["role"]
            session["pw_version"] = user.get("pw_version", 0)
            flash("Logged in.", "success")
            return redirect(url_for("dashboard"))
        flash("Invalid username or password.", "error")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("5/minute", methods=["POST"])
def register():
    db = get_db()
    try:
        settings = get_settings(db)
    finally:
        db.close()
    if settings.get("registration_enabled", "1") != "1":
        flash("Registration is currently disabled.", "error")
        return redirect(url_for("login"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip() or None
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")

        if not username or not password:
            flash("Username and password are required.", "error")
        elif len(username) < 3 or len(username) > 50:
            flash("Username must be 3-50 characters.", "error")
        elif not re.match(r"^[a-zA-Z0-9_-]+$", username):
            flash("Username may only contain letters, digits, underscores, and hyphens.", "error")
        elif len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
        elif password != password2:
            flash("Passwords do not match.", "error")
        elif email and len(email) > 255:
            flash("Email can be at most 255 characters.", "error")
        else:
            db = get_db()
            with db.cursor() as cur:
                cur.execute("SELECT id FROM users WHERE username = %s", (username,))
                if cur.fetchone():
                    flash("Username already taken.", "error")
                else:
                    pw_hash = generate_password_hash(password)
                    cur.execute(
                        "INSERT INTO users (username, email, password_hash) VALUES (%s, %s, %s)",
                        (username, email, pw_hash),
                    )
                    flash("Account created. Please log in.", "success")
                    db.close()
                    return redirect(url_for("login"))
            db.close()
    return render_template("register.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "success")
    return redirect(url_for("dashboard"))


@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5/minute", methods=["POST"], key_func=address_and_account)  # the account's address gets the mail
def forgot_password():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        db = get_db()
        settings = get_settings(db)
        with db.cursor() as cur:
            cur.execute("DELETE FROM password_resets WHERE used = TRUE OR expires_at <= NOW()")
            cur.execute("SELECT id, email FROM users WHERE username = %s", (username,))
            user = cur.fetchone()
            if user and user["email"]:
                token = secrets.token_hex(32)
                cur.execute(
                    "INSERT INTO password_resets (user_id, token, expires_at) "
                    "VALUES (%s, %s, DATE_ADD(NOW(), INTERVAL 1 HOUR))",
                    (user["id"], token),
                )
                send_password_reset_email(user["email"], token, settings)
        db.close()
        # Always show success to prevent user enumeration
        flash("If that account exists and has an email, a reset link has been sent.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "SELECT pr.*, u.username FROM password_resets pr "
            "JOIN users u ON pr.user_id = u.id "
            "WHERE pr.token = %s AND pr.used = FALSE AND pr.expires_at > NOW()",
            (token,),
        )
        reset = cur.fetchone()
    if not reset:
        db.close()
        flash("Invalid or expired reset link.", "error")
        return redirect(url_for("login"))

    if request.method == "POST":
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "error")
        elif password != password2:
            flash("Passwords do not match.", "error")
        else:
            pw_hash = generate_password_hash(password)
            with db.cursor() as cur:
                cur.execute(
                    "UPDATE users SET password_hash = %s, pw_version = pw_version + 1 WHERE id = %s",
                    (pw_hash, reset["user_id"]),
                )
                # This link and every other one the account was sent.
                cur.execute("UPDATE password_resets SET used = TRUE WHERE user_id = %s", (reset["user_id"],))
            db.close()
            flash("Password reset. Please log in.", "success")
            return redirect(url_for("login"))

    db.close()
    return render_template("reset_password.html")


# ── Dashboard ────────────────────────────────────────────────────────────────

RANGE_OPTIONS = {
    "1h": ("1 HOUR", "Last hour"),
    "6h": ("6 HOUR", "Last 6 hours"),
    "24h": ("24 HOUR", "Last 24 hours"),
    "7d": ("7 DAY", "Last 7 days"),
}


@app.route("/")
def dashboard():
    range_key = request.args.get("range", "24h")
    if range_key not in RANGE_OPTIONS:
        range_key = "24h"
    sql_interval, range_label = RANGE_OPTIONS[range_key]
    device_param = request.args.get("device", "all")

    db = get_db()
    settings = get_settings(db)
    display_tz = settings.get("display_timezone", "Europe/Vienna")
    offline_timeout = int(settings.get("offline_timeout_minutes", "5"))
    default_alert = float(settings.get("default_alert_threshold", "0.5"))

    # Determine visible devices based on auth
    with db.cursor() as cur:
        user_id = session.get("user_id")
        role = session.get("role")

        if role == "admin":
            cur.execute(
                "SELECT d.*, u.username AS owner FROM devices d JOIN users u ON d.user_id = u.id ORDER BY d.device_id"
            )
        elif user_id:
            cur.execute(
                "SELECT d.*, u.username AS owner FROM devices d "
                "JOIN users u ON d.user_id = u.id "
                "WHERE d.user_id = %s OR u.public = TRUE ORDER BY d.device_id",
                (user_id,),
            )
        else:
            cur.execute(
                "SELECT d.*, u.username AS owner FROM devices d "
                "JOIN users u ON d.user_id = u.id "
                "WHERE u.public = TRUE ORDER BY d.device_id"
            )
        visible_devices = cur.fetchall()

    visible_ids = [d["device_id"] for d in visible_devices]
    device_names = {d["device_id"]: d["display_name"] for d in visible_devices}
    device_alerts = {d["device_id"]: d["alert_threshold"] for d in visible_devices}
    device_online_map = {d["device_id"]: is_device_online(d, offline_timeout) for d in visible_devices}

    def device_label(dev_id):
        name = device_names.get(dev_id)
        return name if name else dev_id

    # Validate device param
    device = device_param if device_param in visible_ids else "all"
    device_qs = f"&device={device}" if device != "all" else ""

    latest = None
    chart_data = []
    recent = []

    if visible_ids:
        with db.cursor() as cur:
            filter_ids = [device] if device != "all" else visible_ids

            if not filter_ids:
                filter_ids = visible_ids

            ph = ",".join(["%s"] * len(filter_ids))

            # Latest measurement
            cur.execute(
                f"SELECT device_id, measured_at, cpm, usvh FROM measurements "
                f"WHERE device_id IN ({ph}) ORDER BY measured_at DESC LIMIT 1",
                filter_ids,
            )
            latest = cur.fetchone()

            # Chart data
            cur.execute(
                f"SELECT device_id, measured_at, cpm, usvh FROM measurements "
                f"WHERE device_id IN ({ph}) AND measured_at >= NOW() - INTERVAL {sql_interval} "
                f"ORDER BY measured_at ASC",
                filter_ids,
            )
            chart_data = cur.fetchall()

    # The table: the newest 100 of the chart's rows. Not a query of its own:
    # MariaDB 12.3 answers `device_id = x ORDER BY measured_at DESC LIMIT n`
    # on the partitioned table with a single row.
    recent = chart_data[:-101:-1]

    db.close()

    # Convert timestamps for display
    if latest:
        localize_measured_at(latest, display_tz)

    for row in chart_data:
        localize_measured_at(row, display_tz)

    chart_labels = [r["measured_at_local"] for r in chart_data]
    chart_cpm = [int(r["cpm"]) for r in chart_data]
    chart_usvh = [float(r["usvh"]) for r in chart_data]

    # Alert threshold
    active_alert = default_alert
    if device != "all" and device_alerts.get(device) is not None:
        active_alert = float(device_alerts[device])
    elif device == "all" and latest:
        lid = latest["device_id"]
        if device_alerts.get(lid) is not None:
            active_alert = float(device_alerts[lid])

    return render_template(
        "dashboard.html",
        range_options=RANGE_OPTIONS,
        range=range_key,
        range_label=range_label,
        device=device,
        device_qs=device_qs,
        visible_devices=visible_devices,
        device_label=device_label,
        device_online=device_online_map,
        latest=latest,
        chart_data=chart_data,
        chart_labels=chart_labels,
        chart_cpm=chart_cpm,
        chart_usvh=chart_usvh,
        recent=recent,
        active_alert=active_alert,
    )


# ── Device management ────────────────────────────────────────────────────────


@app.route("/devices", methods=["GET", "POST"])
@login_required
def devices():
    db = get_db()
    user_id = session["user_id"]

    with db.cursor() as cur:
        cur.execute("SELECT pepper FROM users WHERE id = %s", (user_id,))
        user_pepper = cur.fetchone()["pepper"]

    if request.method == "POST":
        action = request.form.get("action")
        refused = None  # why the add form was refused: shown with what was typed

        if action == "add_device":
            mac = request.form.get("mac_address", "").strip().upper()
            display_name = request.form.get("display_name", "").strip() or None

            if not re.match(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$", mac):
                refused = "Invalid MAC address format. Use AA:BB:CC:DD:EE:FF."
            elif display_name and len(display_name) > 100:
                refused = "Display name can be at most 100 characters."
            elif not user_pepper:
                refused = "Set a pepper in your account settings first."
            else:
                device_id, mqtt_password = derive_mqtt_credentials(mac, user_pepper)
                with db.cursor() as cur:
                    cur.execute("SELECT id FROM devices WHERE device_id = %s", (device_id,))
                    if cur.fetchone():
                        refused = f"Device {device_id} already registered."
                    else:
                        cur.execute(
                            "INSERT INTO devices (user_id, device_id, mac_address, display_name, provisioned) "
                            "VALUES (%s, %s, %s, %s, TRUE)",
                            (user_id, device_id, mac, display_name),
                        )
                        provision_device(device_id, mqtt_password)
                        flash(f"Device {device_id} registered and provisioned.", "success")

        elif action in ("update_device", "delete_device"):
            device_db_id = request.form.get("device_db_id")
            display_name = request.form.get("display_name", "").strip() or None
            # Above this dose rate the counter's card turns orange; empty: the admin's default.
            alert = request.form.get("alert_threshold", "").strip()
            try:
                alert = float(alert) if alert else None
                alert_ok = alert is None or (math.isfinite(alert) and alert >= 0)
            except ValueError:
                alert_ok = False
            with db.cursor() as cur:
                cur.execute(
                    "SELECT device_id FROM devices WHERE id = %s AND user_id = %s",
                    (device_db_id, user_id),
                )
                dev = cur.fetchone()
                if not dev:
                    # Another user's, or deleted in another tab.
                    flash("Device not found.", "error")
                elif action == "delete_device":
                    unprovision_device(dev["device_id"])
                    cur.execute("DELETE FROM devices WHERE id = %s AND user_id = %s", (device_db_id, user_id))
                    flash("Device deleted and unprovisioned.", "success")
                elif display_name and len(display_name) > 100:
                    flash("Display name can be at most 100 characters.", "error")
                elif not alert_ok:
                    flash("Alert threshold must be a number of at least 0.", "error")
                else:
                    cur.execute(
                        "UPDATE devices SET display_name = %s, alert_threshold = %s WHERE id = %s AND user_id = %s",
                        (display_name, alert, device_db_id, user_id),
                    )
                    flash("Device updated.", "success")

        if not refused:
            db.close()
            return redirect(url_for("devices"))
        flash(refused, "error")

    # GET, or a refused add: the form keeps what was typed (request.form)
    settings = get_settings(db)
    display_tz = settings.get("display_timezone", "Europe/Vienna")
    with db.cursor() as cur:
        cur.execute("SELECT * FROM devices WHERE user_id = %s ORDER BY device_id", (user_id,))
        user_devices = cur.fetchall()
    for dev in user_devices:
        if dev["last_seen"]:
            dev["last_seen"] = utc_to_local(dev["last_seen"], display_tz)

    db.close()
    return render_template(
        "devices.html",
        devices=user_devices,
        user_pepper=user_pepper,
        default_alert=settings.get("default_alert_threshold", "0.5"),
    )


# ── Account ──────────────────────────────────────────────────────────────────


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    db = get_db()
    user_id = session["user_id"]

    if request.method == "POST":
        action = request.form.get("action")

        if action == "update_profile":
            email = request.form.get("email", "").strip() or None
            pepper = request.form.get("pepper", "").strip() or None
            public = request.form.get("public", "0") == "1"
            if email and len(email) > 255:
                flash("Email can be at most 255 characters.", "error")
            elif pepper and not re.fullmatch(r"[ -~]{1,64}", pepper):
                # derive_mqtt_credentials() and the firmware use it as ASCII bytes.
                flash("The pepper can be at most 64 characters, ASCII letters, digits and symbols only.", "error")
            else:
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE users SET email = %s, pepper = %s, `public` = %s WHERE id = %s",
                        (email, pepper, public, user_id),
                    )
                flash("Profile updated.", "success")

        elif action == "change_password":
            current = request.form.get("current_password", "")
            new_pw = request.form.get("new_password", "")
            new_pw2 = request.form.get("new_password2", "")

            with db.cursor() as cur:
                cur.execute("SELECT password_hash FROM users WHERE id = %s", (user_id,))
                user = cur.fetchone()

            if not check_password_hash(user["password_hash"], current):
                flash("Current password is incorrect.", "error")
            elif len(new_pw) < 6:
                flash("New password must be at least 6 characters.", "error")
            elif new_pw != new_pw2:
                flash("New passwords do not match.", "error")
            else:
                pw_hash = generate_password_hash(new_pw)
                with db.cursor() as cur:
                    cur.execute(
                        "UPDATE users SET password_hash = %s, pw_version = pw_version + 1 WHERE id = %s",
                        (pw_hash, user_id),
                    )
                    # A reset link sent before would set another password.
                    cur.execute("UPDATE password_resets SET used = TRUE WHERE user_id = %s", (user_id,))
                # Signs out the account's other sessions, not this one.
                session["pw_version"] = session.get("pw_version", 0) + 1
                # The bootstrap admin's first password is no longer valid: drop its file.
                if session.get("username") == "admin":
                    with contextlib.suppress(FileNotFoundError):
                        os.remove("/app/data/admin_initial_password.txt")
                flash("Password changed.", "success")

        db.close()
        return redirect(url_for("account"))

    # GET
    with db.cursor() as cur:
        cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()

    db.close()
    return render_template("account.html", user=user)


# ── Admin ────────────────────────────────────────────────────────────────────

SETTINGS_KEYS = [
    "base_url",
    "display_timezone",
    "offline_timeout_minutes",
    "default_cpm_factor",  # reserved: applied on-device (firmware)
    "default_alert_threshold",
    "registration_enabled",
    "session_timeout_minutes",
]
SMTP_KEYS = [
    "smtp_host",
    "smtp_port",
    "smtp_user",
    "smtp_password",
    "smtp_from",
    "smtp_tls",
    "smtp_ehlo_name",
]
# The admin form's labels, for its error messages.
SETTING_LABELS = {
    "base_url": "Base URL",
    "display_timezone": "Display Timezone",
    "offline_timeout_minutes": "Offline Timeout (minutes)",
    "default_cpm_factor": "Default CPM Factor",
    "default_alert_threshold": "Default Alert Threshold (\u03bcSv/h)",
    "registration_enabled": "Registration",
    "session_timeout_minutes": "Session Timeout (minutes)",
    "smtp_host": "SMTP Host",
    "smtp_port": "SMTP Port",
    "smtp_user": "SMTP User",
    "smtp_password": "SMTP Password",
    "smtp_from": "From Address",
    "smtp_tls": "Use STARTTLS",
    "smtp_ehlo_name": "EHLO Name",
}


def setting_error(key: str, val: str) -> str | None:
    """Why `val` can't be stored for `key`: the dashboard, every signed-in
    request and the reset mail parse these, so a bad value would break them."""
    label = SETTING_LABELS[key]
    if len(val) > 255:
        return f"{label} can be at most 255 characters."
    if key in ("offline_timeout_minutes", "session_timeout_minutes") and not (
        re.fullmatch("[0-9]+", val) and int(val) >= 1
    ):
        return f"{label} must be a whole number of at least 1."
    if key == "smtp_port" and not (re.fullmatch("[0-9]+", val) and 1 <= int(val) <= 65535):
        return f"{label} must be a port number (1-65535)."
    if key == "smtp_ehlo_name" and not re.fullmatch("[A-Za-z0-9.-]*", val):
        return f"{label} may only contain letters, digits, dots and hyphens."
    if key == "default_alert_threshold":
        try:
            if float(val) >= 0:
                return None
        except ValueError:
            pass
        return f"{label} must be a number of at least 0."
    if key == "display_timezone":
        try:
            ZoneInfo(val)
        except ZoneInfoNotFoundError, ValueError:
            return f"{label} must be a timezone name such as Europe/Vienna."
    return None


@app.route("/admin", methods=["GET", "POST"])
@admin_required
def admin():
    db = get_db()

    if request.method == "POST":
        action = request.form.get("action")

        if action in ("save_settings", "save_smtp"):
            keys = SETTINGS_KEYS if action == "save_settings" else SMTP_KEYS
            values = {k: request.form[k].strip() for k in keys if k in request.form}
            # The page never shows the stored password: left empty, it is kept, unless there is
            # no SMTP user any more (no login, so no password).
            if not values.get("smtp_password") and values.get("smtp_user"):
                values.pop("smtp_password", None)
            errors = [e for k, v in values.items() if (e := setting_error(k, v))]
            if errors:
                flash(errors[0], "error")
            else:
                with db.cursor() as cur:
                    stmt = (
                        "INSERT INTO settings (`key`, `value`) VALUES (%s, %s) "
                        "ON DUPLICATE KEY UPDATE `value` = VALUES(`value`)"
                    )
                    for key, val in values.items():
                        cur.execute(stmt, (key, val))
                flash("Settings saved." if action == "save_settings" else "SMTP settings saved.", "success")

        elif action in ("set_role", "set_public", "delete_user"):
            try:
                target_id = int(request.form.get("target_user_id", 0))
            except ValueError, TypeError:
                flash("Invalid request.", "error")
                db.close()
                return redirect(url_for("admin"))

            if action in ("set_role", "set_public"):
                # The value the button asks for, not a flip: a double click, or a tab opened
                # before the last change, leaves it as it is and says so.
                if action == "set_role":
                    column, value = "role", request.form.get("role")
                    word = value if value in ("admin", "user") else None
                else:
                    column, value = "public", {"1": 1, "0": 0}.get(request.form.get("public"))
                    word = {1: "public", 0: "private"}.get(value)
                if word is None:
                    flash("Invalid request.", "error")
                elif column == "role" and target_id == session["user_id"]:
                    flash("You cannot change your own role.", "error")
                else:
                    with db.cursor() as cur:
                        cur.execute(f"SELECT username, `{column}` AS was FROM users WHERE id = %s", (target_id,))
                        u = cur.fetchone()
                        if not u:
                            flash("User not found.", "error")
                        elif u["was"] == value:
                            flash(f"{u['username']} is already {word}.", "success")
                        else:
                            cur.execute(f"UPDATE users SET `{column}` = %s WHERE id = %s", (value, target_id))
                            flash("Role updated." if column == "role" else "Visibility updated.", "success")

            elif action == "delete_user" and target_id != session["user_id"]:
                with db.cursor() as cur:
                    # Unprovision all devices
                    cur.execute("SELECT device_id FROM devices WHERE user_id = %s", (target_id,))
                    for dev in cur.fetchall():
                        unprovision_device(dev["device_id"])
                    cur.execute("DELETE FROM users WHERE id = %s", (target_id,))
                flash("User deleted.", "success")

        db.close()
        return redirect(url_for("admin"))

    # GET
    settings = get_settings(db)
    with db.cursor() as cur:
        cur.execute(
            "SELECT u.*, (SELECT COUNT(*) FROM devices d WHERE d.user_id = u.id) AS device_count "
            "FROM users u ORDER BY u.id"
        )
        users = cur.fetchall()
    display_tz = settings.get("display_timezone", "Europe/Vienna")
    for u in users:
        u["created_at"] = utc_to_local(u["created_at"], display_tz)

    db.close()
    return render_template("admin.html", settings=settings, users=users)
