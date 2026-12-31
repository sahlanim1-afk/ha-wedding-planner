import base64
import csv
import hashlib
import hmac
import html as html_lib
import io
import json
import os
import re
import secrets
import sqlite3
import string
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

import segno
from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "wedding.db"
MEDIA_DIR = DATA_DIR / "media"
OPTIONS_PATH = DATA_DIR / "options.json"
SECRET_PATH = DATA_DIR / ".session_secret"
STATIC_DIR = Path(__file__).parent / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_FAMILIES = ["Family A", "Family B", "Friends", "Colleagues"]
VALID_RSVP = {"pending", "attending", "declined", "maybe"}
MAX_UPLOAD_BYTES = 300 * 1024 * 1024  # 300 MB per photo/video

DEFAULT_SETTINGS = {
    "couple_names": "Micho & Gigi",
    "primary_url": "https://www.michoandgigi.com",
    "lebanon_title": "Lebanon Wedding",
    "lebanon_date": "2027-08-07",
    "lebanon_time": "16:00",
    "lebanon_location": "Lebanon",
    "lebanon_ceremony_venue": "",
    "lebanon_ceremony_address": "",
    "lebanon_ceremony_time": "16:00",
    "lebanon_reception_venue": "",
    "lebanon_reception_address": "",
    "lebanon_reception_time": "",
    "lebanon_details": "Ceremony & evening celebration in Lebanon starting at 4:00 PM. Venue, hotel blocks, and travel tips will be posted here soon.",
    "cleveland_title": "Cleveland Reception",
    "cleveland_date": "Date TBD (Post-Lebanon)",
    "cleveland_time": "",
    "cleveland_location": "Cleveland, Ohio",
    "cleveland_reception_venue": "",
    "cleveland_reception_address": "",
    "cleveland_details": "Stateside celebration & reception in Cleveland, Ohio for family and friends.",
    "whatsapp_number": "",
    "sms_number": "",
    "twilio_account_sid": "",
    "twilio_auth_token": "",
    "twilio_sms_from": "",
    "twilio_whatsapp_from": "",
    "auto_approve_photos": "1",
    "engagement_album_visibility": "helpers",
    "hero_media_mode": "video",
    "hero_media_id": "",
    "hero_height": "460",
    "hero_width": "62",
    "hero_pos_x": "50",
    "hero_pos_y": "50",
    "hero_fit": "cover",
    "hero_fade": "48",
    "hero_text_x": "0",
    "hero_text_y": "0",
    "hero_m_height": "340",
    "hero_m_pos_x": "50",
    "hero_m_pos_y": "35",
    "hero_m_fit": "cover",
    "hero_m_fade": "62",
    "hero_m_text_y": "-42",
}

if SECRET_PATH.exists():
    SESSION_SECRET = SECRET_PATH.read_text(encoding="utf-8").strip()
else:
    SESSION_SECRET = secrets.token_hex(32)
    SECRET_PATH.write_text(SESSION_SECRET, encoding="utf-8")

app = FastAPI(title="Wedding Platform")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def generate_rsvp_code(conn: sqlite3.Connection) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(50):
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        if not conn.execute("SELECT 1 FROM invitations WHERE rsvp_code = ?", (code,)).fetchone():
            return code
    return secrets.token_hex(4).upper()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return f"pbkdf2_sha256${salt}${dk}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or not stored.startswith("pbkdf2_sha256$"):
        return hmac.compare_digest(password, stored or "")
    parts = stored.split("$")
    if len(parts) != 3:
        return False
    _, salt, expected = parts
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return hmac.compare_digest(dk, expected)


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()

    cur.execute("CREATE TABLE IF NOT EXISTS families (name TEXT PRIMARY KEY)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS invitations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invitation_name TEXT NOT NULL,
            family TEXT NOT NULL DEFAULT 'Friends',
            address TEXT NOT NULL DEFAULT '',
            to_confirm INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            rsvp_code TEXT NOT NULL DEFAULT '',
            lebanon_invited INTEGER NOT NULL DEFAULT 1,
            cleveland_invited INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS guests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invitation_id INTEGER NOT NULL,
            first_name TEXT NOT NULL DEFAULT '',
            last_name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            address TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            follow_up TEXT NOT NULL DEFAULT '',
            needs_followup INTEGER NOT NULL DEFAULT 0,
            dietary_restrictions INTEGER NOT NULL DEFAULT 0,
            child_under_8 INTEGER NOT NULL DEFAULT 0,
            table_number TEXT NOT NULL DEFAULT '',
            lebanon_invited INTEGER NOT NULL DEFAULT 1,
            lebanon_rsvp TEXT NOT NULL DEFAULT 'pending',
            lebanon_table TEXT NOT NULL DEFAULT '',
            cleveland_invited INTEGER NOT NULL DEFAULT 0,
            cleveland_rsvp TEXT NOT NULL DEFAULT 'pending',
            cleveland_table TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (invitation_id) REFERENCES invitations(id) ON DELETE CASCADE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            username TEXT NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            summary TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            is_admin INTEGER NOT NULL DEFAULT 0,
            can_view_guests INTEGER NOT NULL DEFAULT 0,
            can_edit_guests INTEGER NOT NULL DEFAULT 0,
            can_delete_guests INTEGER NOT NULL DEFAULT 0,
            can_send_invites INTEGER NOT NULL DEFAULT 0,
            can_moderate_photos INTEGER NOT NULL DEFAULT 0,
            can_view_audit INTEGER NOT NULL DEFAULT 0,
            can_manage_users INTEGER NOT NULL DEFAULT 0,
            allowed_families TEXT NOT NULL DEFAULT '["*"]',
            allowed_events TEXT NOT NULL DEFAULT 'both',
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            FOREIGN KEY (group_id) REFERENCES user_groups(id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS media_uploads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            original_name TEXT NOT NULL DEFAULT '',
            media_type TEXT NOT NULL DEFAULT 'photo',
            mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            event TEXT NOT NULL DEFAULT 'lebanon',
            uploader_name TEXT NOT NULL DEFAULT 'Guest',
            caption TEXT NOT NULL DEFAULT '',
            approved INTEGER NOT NULL DEFAULT 1,
            featured_on_home INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS site_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS site_visits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            path TEXT NOT NULL,
            ip TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            device_type TEXT NOT NULL DEFAULT 'Desktop',
            os_name TEXT NOT NULL DEFAULT '',
            browser TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '',
            invitation_name TEXT NOT NULL DEFAULT '',
            referrer TEXT NOT NULL DEFAULT '',
            user_agent TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT ''
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS messages_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            direction TEXT NOT NULL DEFAULT 'inbound',
            channel TEXT NOT NULL DEFAULT 'sms',
            from_number TEXT NOT NULL DEFAULT '',
            to_number TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            invitation_id INTEGER,
            invitation_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'received'
        )
        """
    )

    # Non-destructive migrations from v1/v2 -> v3
    ensure_column(conn, "invitations", "address", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "invitations", "phone", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "invitations", "email", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "invitations", "rsvp_code", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "invitations", "lebanon_invited", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(conn, "invitations", "cleveland_invited", "INTEGER NOT NULL DEFAULT 0")

    # Backfill invitation-level phone & email from first guest that has them
    for inv_r in cur.execute("SELECT id, phone, email FROM invitations").fetchall():
        if not (inv_r["phone"] or "").strip():
            gp = cur.execute("SELECT phone FROM guests WHERE invitation_id = ? AND phone != '' ORDER BY sort_order ASC, id ASC LIMIT 1", (inv_r["id"],)).fetchone()
            if gp:
                cur.execute("UPDATE invitations SET phone = ? WHERE id = ?", (gp["phone"], inv_r["id"]))
        if not (inv_r["email"] or "").strip():
            ge = cur.execute("SELECT email FROM guests WHERE invitation_id = ? AND email != '' ORDER BY sort_order ASC, id ASC LIMIT 1", (inv_r["id"],)).fetchone()
            if ge:
                cur.execute("UPDATE invitations SET email = ? WHERE id = ?", (ge["email"], inv_r["id"]))

    ensure_column(conn, "guests", "dietary_restrictions", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "guests", "child_under_8", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "guests", "table_number", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "guests", "lebanon_invited", "INTEGER NOT NULL DEFAULT 1")
    ensure_column(conn, "guests", "lebanon_rsvp", "TEXT NOT NULL DEFAULT 'pending'")
    ensure_column(conn, "guests", "lebanon_table", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "guests", "cleveland_invited", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "guests", "cleveland_rsvp", "TEXT NOT NULL DEFAULT 'pending'")
    ensure_column(conn, "guests", "cleveland_table", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "media_uploads", "featured_on_home", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "site_visits", "location", "TEXT NOT NULL DEFAULT ''")

    # Backfill lebanon_table from legacy table_number where blank
    cur.execute("UPDATE guests SET lebanon_table = table_number WHERE lebanon_table = '' AND table_number != ''")

    # Migrate 'Other' -> 'Friends'
    cur.execute("UPDATE invitations SET family = 'Friends' WHERE family = 'Other' OR family = ''")
    cur.execute("DELETE FROM families WHERE name = 'Other'")

    # Ensure every existing invitation has a unique RSVP code
    missing_codes = cur.execute("SELECT id FROM invitations WHERE rsvp_code = '' OR rsvp_code IS NULL").fetchall()
    for r in missing_codes:
        cur.execute("UPDATE invitations SET rsvp_code = ? WHERE id = ?", (generate_rsvp_code(conn), r["id"]))

    # Seed families only if empty
    existing_fams = [r["name"] for r in cur.execute("SELECT name FROM families").fetchall()]
    if not existing_fams:
        for fam in DEFAULT_FAMILIES:
            cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (fam,))
    for r in cur.execute("SELECT DISTINCT family FROM invitations WHERE family != ''").fetchall():
        cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (r["family"],))

    # Seed default site settings
    for k, v in DEFAULT_SETTINGS.items():
        cur.execute("INSERT OR IGNORE INTO site_settings (key, value) VALUES (?, ?)", (k, v))

    # Seed default RBAC groups
    now_iso = datetime.utcnow().isoformat()
    default_groups = [
        ("Admins", "Full control over all guests, events, groups, users, photos, and audit log.", 1, 1, 1, 1, 1, 1, 1, 1, '["*"]', "both"),
        ("Family Helpers (All)", "Can view and edit all family guest lists & RSVPs, plus all Guest features.", 0, 1, 1, 0, 1, 0, 0, 0, '["*"]', "both"),
        ("Gigi's Family Helpers", "Parents & siblings managing Gigi's side guest list & RSVPs, plus Guest features.", 0, 1, 1, 0, 1, 0, 0, 0, '["El Dib","Abed El Ahad"]', "both"),
        ("Micho's Family Helpers", "Parents & siblings managing Micho's side guest list & RSVPs, plus Guest features.", 0, 1, 1, 0, 1, 0, 0, 0, '["Sahlani"]', "both"),
        ("Guest Viewer", "Read-only access to guest list & RSVPs plus all Guest features.", 0, 1, 0, 0, 0, 0, 0, 0, '["*"]', "both"),
    ]
    for g in default_groups:
        cur.execute(
            """
            INSERT OR IGNORE INTO user_groups (
                name, description, is_admin, can_view_guests, can_edit_guests, can_delete_guests,
                can_send_invites, can_moderate_photos, can_view_audit, can_manage_users,
                allowed_families, allowed_events, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (*g, now_iso),
        )

    conn.commit()
    conn.close()


init_db()


def load_options_users() -> list[dict]:
    if OPTIONS_PATH.exists():
        try:
            opts = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            users = opts.get("users") or []
            if isinstance(users, list):
                return users
        except Exception:
            pass
    return []


SECRET_SETTING_KEYS = {"twilio_account_sid", "twilio_auth_token", "twilio_sms_from", "twilio_whatsapp_from"}


def get_settings(conn: sqlite3.Connection, include_secrets: bool = False) -> dict:
    out = dict(DEFAULT_SETTINGS)
    for r in conn.execute("SELECT key, value FROM site_settings").fetchall():
        out[r["key"]] = r["value"]
    if not include_secrets:
        for sk in SECRET_SETTING_KEYS:
            out.pop(sk, None)
    return out


def group_row_to_perms(row: sqlite3.Row) -> dict:
    try:
        fams = json.loads(row["allowed_families"] or '["*"]')
        if not isinstance(fams, list) or not fams:
            fams = ["*"]
    except Exception:
        fams = ["*"]
    is_adm = bool(row["is_admin"])
    return {
        "group_id": row["id"],
        "group_name": row["name"],
        "is_admin": is_adm,
        "can_view_guests": is_adm or bool(row["can_view_guests"]),
        "can_edit_guests": is_adm or bool(row["can_edit_guests"]),
        "can_delete_guests": is_adm or bool(row["can_delete_guests"]),
        "can_send_invites": is_adm or bool(row["can_send_invites"]),
        "can_moderate_photos": is_adm or bool(row["can_moderate_photos"]),
        "can_view_audit": is_adm or bool(row["can_view_audit"]),
        "can_manage_users": is_adm or bool(row["can_manage_users"]),
        "allowed_families": ["*"] if is_adm else fams,
        "allowed_events": "both" if is_adm else (row["allowed_events"] or "both"),
    }


def guest_anonymous_user() -> dict:
    return {
        "authenticated": False,
        "username": "Guest",
        "display_name": "Guest",
        "role": "guest",
        "via": "public",
        "permissions": {
            "group_id": None,
            "group_name": "Guests",
            "is_admin": False,
            "can_view_guests": False,
            "can_edit_guests": False,
            "can_delete_guests": False,
            "can_send_invites": False,
            "can_moderate_photos": False,
            "can_view_audit": False,
            "can_manage_users": False,
            "allowed_families": [],
            "allowed_events": "both",
        },
    }


def admin_permissions_obj(group_name: str = "Admins") -> dict:
    return {
        "group_id": 1,
        "group_name": group_name,
        "is_admin": True,
        "can_view_guests": True,
        "can_edit_guests": True,
        "can_delete_guests": True,
        "can_send_invites": True,
        "can_moderate_photos": True,
        "can_view_audit": True,
        "can_manage_users": True,
        "allowed_families": ["*"],
        "allowed_events": "both",
    }


def sign_session(username: str, source: str) -> str:
    payload = f"{username}|{source}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def parse_session(token: Optional[str]) -> Optional[tuple[str, str]]:
    if not token or token.count("|") != 2:
        return None
    username, source, sig = token.split("|", 2)
    expected = hmac.new(SESSION_SECRET.encode(), f"{username}|{source}".encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected):
        return username, source
    return None


def is_ingress_request(request: Request) -> bool:
    # Never treat public Cloudflare Tunnel traffic as Home Assistant Ingress
    if request.headers.get("CF-Ray") or request.headers.get("CF-Connecting-IP"):
        return False
    if request.headers.get("X-Ingress-Path"):
        return True
    client_host = request.client.host if request.client else ""
    return client_host == "172.30.32.2"


def resolve_user(request: Request, wed_session: Optional[str] = Cookie(default=None)) -> dict:
    if is_ingress_request(request):
        ha_user = (
            request.headers.get("X-Remote-User-Display-Name")
            or request.headers.get("X-Remote-User-Name")
            or request.headers.get("X-Ingress-User")
            or "Micho (HA)"
        ).strip()
        return {
            "authenticated": True,
            "username": ha_user,
            "display_name": ha_user,
            "role": "admin",
            "via": "ingress",
            "permissions": admin_permissions_obj("Admins (HA)"),
        }

    parsed = parse_session(wed_session)
    if not parsed:
        return guest_anonymous_user()

    uname, source = parsed
    conn = get_db()
    try:
        if source == "db":
            row = conn.execute(
                """
                SELECT u.username, u.display_name, u.active, g.*
                FROM app_users u
                JOIN user_groups g ON g.id = u.group_id
                WHERE lower(u.username) = lower(?)
                """,
                (uname,),
            ).fetchone()
            if row and row["active"]:
                perms = group_row_to_perms(row)
                return {
                    "authenticated": True,
                    "username": row["username"],
                    "display_name": row["display_name"] or row["username"],
                    "role": "admin" if perms["is_admin"] else "helper",
                    "via": "login",
                    "permissions": perms,
                }
        elif source == "options":
            for u in load_options_users():
                if str(u.get("username", "")).strip().lower() == uname.lower():
                    role = str(u.get("role") or "editor").lower()
                    real_name = str(u.get("username", "")).strip()
                    if role == "admin":
                        return {
                            "authenticated": True,
                            "username": real_name,
                            "display_name": real_name,
                            "role": "admin",
                            "via": "login",
                            "permissions": admin_permissions_obj("Admins"),
                        }
                    grp = conn.execute("SELECT * FROM user_groups WHERE name = 'Family Helpers (All)'").fetchone()
                    perms = group_row_to_perms(grp) if grp else {
                        "group_id": None, "group_name": "Family Helpers (All)", "is_admin": False,
                        "can_view_guests": True, "can_edit_guests": True, "can_delete_guests": False,
                        "can_send_invites": True, "can_moderate_photos": False, "can_view_audit": False,
                        "can_manage_users": False, "allowed_families": ["*"], "allowed_events": "both",
                    }
                    return {
                        "authenticated": True,
                        "username": real_name,
                        "display_name": real_name,
                        "role": "helper",
                        "via": "login",
                        "permissions": perms,
                    }
    finally:
        conn.close()

    return guest_anonymous_user()


def require_perm(perm_key: str):
    def _dep(user: dict = Depends(resolve_user)) -> dict:
        if not user.get("authenticated"):
            raise HTTPException(status_code=401, detail="Sign in required")
        perms = user.get("permissions") or {}
        if not perms.get("is_admin") and not perms.get(perm_key):
            raise HTTPException(status_code=403, detail="Insufficient permissions for your user group")
        return user
    return _dep


def family_allowed(user: dict, family: str) -> bool:
    perms = user.get("permissions") or {}
    if perms.get("is_admin"):
        return True
    allowed = perms.get("allowed_families") or []
    return "*" in allowed or family in allowed


def log_change(
    conn: sqlite3.Connection,
    username: str,
    action: str,
    entity_type: str,
    entity_id: object,
    summary: str,
    details: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log (timestamp, username, action, entity_type, entity_id, summary, details)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (datetime.utcnow().isoformat() + "Z", username, action, entity_type, str(entity_id), summary, details),
    )


def build_placeholder_name(inv_name: str, family: str, idx: int) -> tuple[str, str]:
    clean = inv_name.strip()
    if idx == 1:
        parts = clean.split()
        if len(parts) >= 2:
            return parts[0], " ".join(parts[1:])
        return clean, (family if family not in ("Friends", "Colleagues", "") and family.lower() != clean.lower() else "")
    return f"{clean} {idx}", ""


def normalize_phone(p: str) -> str:
    return re.sub(r"\D+", "", p or "")


def parse_user_agent(ua: str) -> tuple[str, str, str]:
    u = (ua or "").lower()
    if any(b in u for b in ("bot", "crawler", "spider", "slurp", "headless", "curl/", "wget/", "python-requests")):
        return "Bot", "Bot", "Bot"
    if "ipad" in u or "tablet" in u:
        dev = "Tablet"
    elif any(m in u for m in ("iphone", "android", "mobile")):
        dev = "Mobile"
    else:
        dev = "Desktop"

    if "iphone" in u:
        os_name = "iPhone"
    elif "ipad" in u:
        os_name = "iPad"
    elif "android" in u:
        os_name = "Android"
    elif "windows" in u:
        os_name = "Windows"
    elif "mac os x" in u or "macintosh" in u:
        os_name = "macOS"
    elif "linux" in u:
        os_name = "Linux"
    else:
        os_name = "Other"

    if "whatsapp" in u:
        br = "WhatsApp"
    elif "edg/" in u or "edga/" in u or "edgios/" in u:
        br = "Edge"
    elif "crios/" in u or ("chrome/" in u and "edg/" not in u):
        br = "Chrome"
    elif "firefox/" in u or "fxios/" in u:
        br = "Firefox"
    elif "safari/" in u and "chrome/" not in u:
        br = "Safari"
    else:
        br = "Browser"
    return dev, os_name, br


_geo_cache: dict[str, tuple[str, str]] = {}


def lookup_ip_geo(ip: str) -> tuple[str, str]:
    clean = (ip or "").strip()
    if not clean or clean.startswith(("127.", "10.", "192.168.", "172.16.", "172.17.", "172.30.", "::1")):
        return "Local Network", ""
    if clean in _geo_cache:
        return _geo_cache[clean]
    try:
        req = urllib.request.Request(f"https://ipwho.is/{clean}", headers={"User-Agent": "WeddingPlatform/3.7"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if data.get("success"):
            parts = [p for p in [data.get("city"), data.get("region"), data.get("country_code")] if p]
            loc = ", ".join(parts)
            isp = (data.get("connection") or {}).get("isp") or ""
            if isp:
                loc = f"{loc} ({isp[:32]})" if loc else isp[:32]
            cc = str(data.get("country_code") or "").upper()
            _geo_cache[clean] = (loc, cc)
            return loc, cc
    except Exception:
        pass
    return "", ""


def _fill_visit_geo_async(visit_id: int, ip: str) -> None:
    loc, cc = lookup_ip_geo(ip)
    if not loc and not cc:
        return
    try:
        conn = get_db()
        if cc:
            conn.execute(
                "UPDATE site_visits SET location = ?, country = CASE WHEN country = '' THEN ? ELSE country END WHERE id = ?",
                (loc, cc, visit_id),
            )
        else:
            conn.execute("UPDATE site_visits SET location = ? WHERE id = ?", (loc, visit_id))
        conn.commit()
        conn.close()
    except Exception:
        pass


def record_visit(request: Request, user: dict, path: str, invitation_name: str = "") -> None:
    try:
        if is_ingress_request(request):
            return
        ua = request.headers.get("User-Agent") or ""
        dev, os_name, br = parse_user_agent(ua)
        if dev == "Bot":
            return
        ip = (
            request.headers.get("CF-Connecting-IP")
            or (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            or (request.client.host if request.client else "")
        )
        country = (request.headers.get("CF-IPCountry") or "").upper()
        cf_city = (request.headers.get("CF-IPCity") or "").strip()
        cf_reg = (request.headers.get("CF-Region") or "").strip()
        init_loc = ", ".join([p for p in [cf_city, cf_reg, country] if p]) if cf_city else _geo_cache.get(ip, ("", ""))[0]
        ref = (request.headers.get("Referer") or "")[:200]
        uname = user.get("display_name", "") if user.get("authenticated") else ""
        conn = get_db()
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO site_visits (timestamp, path, ip, country, device_type, os_name, browser, username, invitation_name, referrer, user_agent, location)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.utcnow().isoformat() + "Z", path[:120], ip[:64], country[:8], dev, os_name, br, uname[:60], invitation_name[:120], ref, ua[:300], init_loc[:140]),
        )
        vid = cur.lastrowid
        conn.commit()
        conn.close()
        if not init_loc and ip:
            threading.Thread(target=_fill_visit_geo_async, args=(vid, ip), daemon=True).start()
    except Exception:
        pass


# ---------- Page & Static Routes ----------

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.get("/r/{code}", response_class=HTMLResponse)
@app.get("/rsvp", response_class=HTMLResponse)
@app.get("/photos", response_class=HTMLResponse)
@app.get("/guests", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
async def root(request: Request, code: Optional[str] = None, user: dict = Depends(resolve_user)):
    inv_name = ""
    if code:
        conn = get_db()
        r = conn.execute("SELECT invitation_name FROM invitations WHERE upper(rsvp_code) = ?", (code.strip().upper(),)).fetchone()
        conn.close()
        if r:
            inv_name = r["invitation_name"]
    record_visit(request, user, request.url.path, inv_name)
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


def _legal_page_html(title: str, body_html: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_lib.escape(title)} — Michel &amp; Georgette Wedding</title>
<style>
body{{margin:0;background:#0b1020;color:#e5e7eb;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;line-height:1.6}}
.wrap{{max-width:760px;margin:0 auto;padding:32px 20px 60px}}
.card{{background:#131a2e;border:1px solid #26314f;border-radius:16px;padding:24px;margin-top:16px}}
h1{{color:#f5d061;margin:0 0 8px;font-size:26px}} h2{{color:#93c5fd;margin:20px 0 8px;font-size:18px}}
a{{color:#f5d061}} .muted{{color:#9ca3af;font-size:14px}}
.box{{background:#0b1020;border:1px solid #334155;border-radius:12px;padding:16px;margin:14px 0}}
.btn{{display:inline-block;background:#f5d061;color:#111827;font-weight:700;padding:10px 18px;border-radius:10px;text-decoration:none;margin-top:8px}}
</style></head><body><div class="wrap">
<a href="/" style="text-decoration:none;font-size:14px">← Back to Michel &amp; Georgette Wedding (www.michoandgigi.com)</a>
<div class="card">{body_html}</div>
<p class="muted" style="margin-top:18px;text-align:center">
  <a href="/sms-opt-in">SMS &amp; WhatsApp Opt-In</a> • <a href="/terms">Terms &amp; Conditions</a> • <a href="/privacy">Privacy Policy</a> • <a href="/rsvp">Online RSVP</a>
</p></div></body></html>"""
    )


@app.get("/sms-opt-in", response_class=HTMLResponse)
async def sms_opt_in_page():
    conn = get_db()
    s = get_settings(conn)
    conn.close()
    num = html_lib.escape(s.get("sms_number") or s.get("whatsapp_number") or "our dedicated wedding SMS/WhatsApp number")
    return _legal_page_html(
        "SMS & WhatsApp Opt-In",
        f"""
        <h1>SMS &amp; WhatsApp Messaging Opt-In</h1>
        <p class="muted">Program Name: <strong>Micho &amp; Gigi Wedding Updates &amp; RSVP</strong> (Michel Sahlani • www.michoandgigi.com)</p>
        <h2>How Guests Opt In</h2>
        <p>Invited family and friends of Michel &amp; Georgette's wedding opt in to receive SMS and/or WhatsApp messages in one of two ways:</p>
        <ol>
          <li><strong>Text-to-Opt-In:</strong> By voluntarily texting or sending a WhatsApp message (such as <code>YES</code>, <code>RSVP</code>, <code>INFO</code>, or their personal 6-character invitation code) to <strong>{num}</strong> as printed on their wedding invitation.</li>
          <li><strong>Website RSVP Consent:</strong> By voluntarily submitting their RSVP and phone number on <a href="https://www.michoandgigi.com/rsvp">https://www.michoandgigi.com/rsvp</a> and checking the SMS/WhatsApp consent box below.</li>
        </ol>
        <div class="box">
          <strong>Web Opt-In Consent Disclosure (shown to guests):</strong>
          <p style="margin:8px 0"><label><input type="checkbox" disabled checked/> I consent to receive wedding RSVP confirmations, event schedule reminders, and venue updates via SMS and/or WhatsApp from <strong>Micho &amp; Gigi Wedding</strong> (Michel Sahlani). Message frequency varies (typically 1–5 messages total before and during the wedding). Message &amp; data rates may apply. Reply <strong>STOP</strong> to opt out at any time, or <strong>HELP</strong> for assistance. View our <a href="/privacy">Privacy Policy</a> and <a href="/terms">Terms &amp; Conditions</a>.</label></p>
        </div>
        <h2>Sample Messages</h2>
        <ul>
          <li><em>RSVP Confirmation:</em> "Micho &amp; Gigi Wedding: Hi Sayed! Thanks for confirming your RSVP for our wedding on Aug 7, 2027. View details or update your response anytime at https://www.michoandgigi.com/r/SDXLTW. Reply HELP for info or STOP to opt out."</li>
          <li><em>Event Reminder:</em> "Micho &amp; Gigi Wedding: Reminder — our Lebanon ceremony begins at 4:00 PM on Aug 7, 2027. Details &amp; directions: https://www.michoandgigi.com. Reply STOP to opt out."</li>
        </ul>
        <h2>Opt-Out &amp; Support</h2>
        <p>Reply <strong>STOP</strong> at any time to immediately unsubscribe from all SMS/WhatsApp notifications. Reply <strong>HELP</strong> for event info or contact Michel Sahlani at <a href="mailto:sahlanim1@gmail.com">sahlanim1@gmail.com</a>.</p>
        <a class="btn" href="/rsvp">Go to Wedding RSVP →</a>
        """,
    )


@app.get("/terms", response_class=HTMLResponse)
async def terms_page():
    return _legal_page_html(
        "Terms & Conditions",
        """
        <h1>Terms &amp; Conditions</h1>
        <p class="muted">Effective Date: December 2026 • Michel Sahlani (Micho &amp; Gigi Wedding • www.michoandgigi.com)</p>
        <h2>1. Program Description</h2>
        <p><strong>Micho &amp; Gigi Wedding</strong> provides personal, non-commercial SMS and WhatsApp messaging exclusively to invited family and friends of Michel &amp; Georgette's wedding (August 7, 2027 in Lebanon and the Cleveland, Ohio reception). Messages include RSVP confirmations, event schedules, venue/travel updates, and photo-sharing links.</p>
        <h2>2. Message Frequency &amp; Rates</h2>
        <p>Message frequency varies based on guest interaction and wedding milestones (typically 1–5 messages total). <strong>Message and data rates may apply</strong> depending on your mobile carrier plan.</p>
        <h2>3. Opt-Out Instructions</h2>
        <p>You may opt out of receiving messages at any time by replying <strong>STOP</strong>. After sending STOP, you will receive one final confirmation message and no further messages will be sent unless you opt back in.</p>
        <h2>4. Help &amp; Support</h2>
        <p>For assistance, reply <strong>HELP</strong> to any message or email <a href="mailto:sahlanim1@gmail.com">sahlanim1@gmail.com</a>.</p>
        <h2>5. Carrier Disclaimer</h2>
        <p>Mobile carriers are not liable for delayed or undelivered messages.</p>
        <h2>6. Privacy</h2>
        <p>Your information is used solely for wedding planning and guest communication. Please review our <a href="/privacy">Privacy Policy</a>.</p>
        """,
    )


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_page():
    return _legal_page_html(
        "Privacy Policy",
        """
        <h1>Privacy Policy</h1>
        <p class="muted">Effective Date: December 2026 • Michel Sahlani (Micho &amp; Gigi Wedding • www.michoandgigi.com)</p>
        <h2>1. Information We Collect</h2>
        <p>When invited guests RSVP or message <strong>Micho &amp; Gigi Wedding</strong>, we collect only the information voluntarily provided for wedding coordination: guest names, RSVP attendance status, optional email/mailing address, phone number, and any wedding photos/notes you choose to share.</p>
        <h2>2. How We Use Your Information</h2>
        <p>Information is used strictly to manage our wedding guest list, seating, RSVP confirmations, and event schedule updates for our Lebanon wedding and Cleveland reception.</p>
        <h2>3. SMS &amp; Mobile Information Sharing Policy</h2>
        <div class="box">
          <strong>No mobile information, phone numbers, or SMS/WhatsApp opt-in consent data will ever be shared with, sold to, or rented to third parties or affiliates for marketing or promotional purposes.</strong> All the above categories exclude text messaging originator opt-in data and consent; this information will not be shared with any third parties.
        </div>
        <h2>4. Data Retention &amp; Deletion</h2>
        <p>All guest data is self-hosted privately by Michel &amp; Georgette. You may request deletion of your contact information or opt out of SMS/WhatsApp at any time by replying <strong>STOP</strong> or emailing <a href="mailto:sahlanim1@gmail.com">sahlanim1@gmail.com</a>.</p>
        """,
    )


# ---------- Auth Routes ----------

@app.get("/api/auth/me")
async def auth_me(user: dict = Depends(resolve_user)):
    return {"authenticated": user["authenticated"], "user": user}


@app.post("/api/auth/login")
async def auth_login(payload: dict, response: Response):
    uname = str(payload.get("username", "")).strip()
    pw = str(payload.get("password", ""))
    if not uname or not pw:
        raise HTTPException(status_code=401, detail="Username and password required")

    conn = get_db()
    try:
        row = conn.execute(
            """
            SELECT u.username, u.display_name, u.password_hash, u.active, g.*
            FROM app_users u
            JOIN user_groups g ON g.id = u.group_id
            WHERE lower(u.username) = lower(?)
            """,
            (uname,),
        ).fetchone()
        if row:
            if not row["active"]:
                raise HTTPException(status_code=403, detail="This account is disabled")
            if verify_password(pw, row["password_hash"]):
                token = sign_session(row["username"], "db")
                response.set_cookie(key="wed_session", value=token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
                perms = group_row_to_perms(row)
                return {
                    "ok": True,
                    "user": {
                        "authenticated": True,
                        "username": row["username"],
                        "display_name": row["display_name"] or row["username"],
                        "role": "admin" if perms["is_admin"] else "helper",
                        "via": "login",
                        "permissions": perms,
                    },
                }
    finally:
        conn.close()

    # Fallback to HA add-on options.json users
    for u in load_options_users():
        if str(u.get("username", "")).strip().lower() == uname.lower() and hmac.compare_digest(str(u.get("password", "")), pw):
            real_name = str(u.get("username", "")).strip()
            token = sign_session(real_name, "options")
            response.set_cookie(key="wed_session", value=token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
            role = str(u.get("role") or "editor").lower()
            return {
                "ok": True,
                "user": {
                    "authenticated": True,
                    "username": real_name,
                    "display_name": real_name,
                    "role": "admin" if role == "admin" else "helper",
                    "via": "login",
                },
            }

    raise HTTPException(status_code=401, detail="Invalid username or password")


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie("wed_session")
    return {"ok": True}


def can_view_engagement_album(user: dict, settings: dict) -> bool:
    vis = (settings.get("engagement_album_visibility") or "helpers").lower()
    if vis == "public":
        return True
    perms = (user.get("permissions") or {})
    if perms.get("is_admin"):
        return True
    if vis == "helpers":
        return bool(user.get("authenticated"))
    return False


# ---------- Public Guest Routes ----------

@app.get("/api/public/site")
async def public_site(user: dict = Depends(resolve_user)):
    conn = get_db()
    settings = get_settings(conn)
    can_eng = can_view_engagement_album(user, settings)
    if can_eng:
        photo_count = conn.execute("SELECT COUNT(*) AS c FROM media_uploads WHERE approved = 1").fetchone()["c"]
    else:
        photo_count = conn.execute("SELECT COUNT(*) AS c FROM media_uploads WHERE approved = 1 AND event != 'engagement'").fetchone()["c"]
    featured = []
    for r in conn.execute(
        "SELECT * FROM media_uploads WHERE approved = 1 AND featured_on_home = 1 ORDER BY media_type ASC, id ASC"
    ).fetchall():
        d = dict(r)
        d["url"] = f"api/media/{d['filename']}"
        featured.append(d)
    conn.close()
    return {
        "settings": settings,
        "photo_count": photo_count,
        "featured_media": featured,
        "can_view_engagement": can_eng,
        "user": user,
    }


@app.get("/api/public/rsvp/lookup")
async def public_rsvp_lookup(request: Request, code: Optional[str] = None, q: Optional[str] = None, user: dict = Depends(resolve_user)):
    conn = get_db()
    inv = None
    c_clean = (code or "").strip().upper()
    q_clean = (q or "").strip()

    if c_clean:
        inv = conn.execute("SELECT * FROM invitations WHERE upper(rsvp_code) = ?", (c_clean,)).fetchone()
    elif q_clean:
        q_digits = normalize_phone(q_clean)
        if len(q_digits) >= 7:
            for ir in conn.execute("SELECT * FROM invitations WHERE phone != ''").fetchall():
                if normalize_phone(ir["phone"]).endswith(q_digits[-7:]):
                    inv = ir
                    break
        if not inv and len(q_digits) >= 7:
            for g in conn.execute("SELECT invitation_id, phone FROM guests WHERE phone != ''").fetchall():
                if normalize_phone(g["phone"]).endswith(q_digits[-7:]):
                    inv = conn.execute("SELECT * FROM invitations WHERE id = ?", (g["invitation_id"],)).fetchone()
                    break
        if not inv:
            inv = conn.execute(
                "SELECT * FROM invitations WHERE lower(invitation_name) = lower(?)", (q_clean,)
            ).fetchone()
        if not inv and len(q_clean) >= 3:
            matches = conn.execute(
                "SELECT * FROM invitations WHERE lower(invitation_name) LIKE ? LIMIT 2",
                (f"%{q_clean.lower()}%",),
            ).fetchall()
            if len(matches) == 1:
                inv = matches[0]
            elif len(matches) > 1:
                conn.close()
                raise HTTPException(
                    status_code=400,
                    detail="Multiple invitations matched that name. Please enter your full name, phone number, or RSVP code.",
                )

    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found. Check your RSVP code, full name, or phone number.")

    guests = [
        {
            "id": g["id"],
            "first_name": g["first_name"],
            "last_name": g["last_name"],
            "lebanon_invited": bool(g["lebanon_invited"] and inv["lebanon_invited"]),
            "lebanon_rsvp": g["lebanon_rsvp"] or "pending",
            "cleveland_invited": bool(g["cleveland_invited"] and inv["cleveland_invited"]),
            "cleveland_rsvp": g["cleveland_rsvp"] or "pending",
            "dietary_restrictions": bool(g["dietary_restrictions"]),
            "child_under_8": bool(g["child_under_8"]),
            "notes": g["notes"] or "",
        }
        for g in conn.execute(
            "SELECT * FROM guests WHERE invitation_id = ? ORDER BY sort_order ASC, id ASC", (inv["id"],)
        ).fetchall()
    ]
    conn.close()
    record_visit(request, user, f"/rsvp (lookup: {inv['rsvp_code']})", inv["invitation_name"])
    return {
        "invitation": {
            "id": inv["id"],
            "invitation_name": inv["invitation_name"],
            "rsvp_code": inv["rsvp_code"],
            "lebanon_invited": bool(inv["lebanon_invited"]),
            "cleveland_invited": bool(inv["cleveland_invited"]),
            "guests": guests,
        }
    }


@app.post("/api/public/rsvp/submit")
async def public_rsvp_submit(payload: dict):
    code = str(payload.get("rsvp_code", "")).strip().upper()
    guest_updates = payload.get("guests") or []
    remove_ids = payload.get("remove_guest_ids") or []
    if not code or not isinstance(guest_updates, list):
        raise HTTPException(status_code=400, detail="Valid RSVP code and guest responses required")

    conn = get_db()
    inv = conn.execute("SELECT * FROM invitations WHERE upper(rsvp_code) = ?", (code,)).fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Invalid RSVP code")

    removed_names = []
    if isinstance(remove_ids, list) and remove_ids:
        existing_rows = conn.execute(
            "SELECT id, first_name, last_name FROM guests WHERE invitation_id = ?", (inv["id"],)
        ).fetchall()
        existing_ids = {r["id"] for r in existing_rows}
        to_remove = [int(x) for x in remove_ids if int(x) in existing_ids]
        # Keep at least 1 guest on the invitation
        if len(existing_ids) - len(set(to_remove)) < 1:
            conn.close()
            raise HTTPException(status_code=400, detail="At least one guest must remain on the invitation (mark Declined instead).")
        for rid in set(to_remove):
            r = next(x for x in existing_rows if x["id"] == rid)
            nm = f"{r['first_name']} {r['last_name']}".strip() or f"Guest #{rid}"
            removed_names.append(nm)
            conn.execute("DELETE FROM guests WHERE id = ? AND invitation_id = ?", (rid, inv["id"]))

    updated_summaries = []
    for gu in guest_updates:
        gid = int(gu.get("id") or 0)
        if gid in set(int(x) for x in remove_ids if str(x).isdigit()):
            continue
        row = conn.execute(
            "SELECT * FROM guests WHERE id = ? AND invitation_id = ?", (gid, inv["id"])
        ).fetchone()
        if not row:
            continue
        leb_rsvp = str(gu.get("lebanon_rsvp") or row["lebanon_rsvp"] or "pending").lower()
        cle_rsvp = str(gu.get("cleveland_rsvp") or row["cleveland_rsvp"] or "pending").lower()
        if leb_rsvp not in VALID_RSVP:
            leb_rsvp = "pending"
        if cle_rsvp not in VALID_RSVP:
            cle_rsvp = "pending"
        diet = 1 if gu.get("dietary_restrictions", row["dietary_restrictions"]) else 0
        child = 1 if gu.get("child_under_8", row["child_under_8"]) else 0
        notes = str(gu.get("notes", row["notes"]) or "").strip()
        new_fn = str(gu.get("first_name", row["first_name"]) or "").strip()[:60]
        new_ln = str(gu.get("last_name", row["last_name"]) or "").strip()[:60]
        if not new_fn and not new_ln:
            new_fn, new_ln = row["first_name"], row["last_name"]

        conn.execute(
            """
            UPDATE guests
            SET first_name=?, last_name=?, lebanon_rsvp=?, cleveland_rsvp=?, dietary_restrictions=?, child_under_8=?, notes=?
            WHERE id=?
            """,
            (new_fn, new_ln, leb_rsvp, cle_rsvp, diet, child, notes, gid),
        )
        old_name = f"{row['first_name']} {row['last_name']}".strip()
        name = f"{new_fn} {new_ln}".strip()
        name_note = f" (renamed from {old_name})" if name != old_name else ""
        updated_summaries.append(f"{name}{name_note}: LB={leb_rsvp}, CLE={cle_rsvp}")

    if removed_names:
        updated_summaries.append("Removed guests: " + ", ".join(removed_names))

    if updated_summaries:
        log_change(
            conn,
            f"Guest RSVP ({inv['invitation_name']})",
            "rsvp",
            "invitation",
            inv["id"],
            f"Online RSVP submitted for '{inv['invitation_name']}'",
            "; ".join(updated_summaries),
        )
    conn.commit()
    conn.close()
    return {"ok": True, "updated": len(updated_summaries), "removed": len(removed_names)}


# ---------- Public & Moderated Photo/Video Sharing ----------

@app.get("/api/public/photos")
async def list_photos(event: Optional[str] = None, user: dict = Depends(resolve_user)):
    can_mod = bool((user.get("permissions") or {}).get("can_moderate_photos"))
    conn = get_db()
    settings = get_settings(conn)
    can_eng = can_view_engagement_album(user, settings)
    if can_mod:
        rows = conn.execute("SELECT * FROM media_uploads ORDER BY id DESC").fetchall()
    else:
        rows = conn.execute("SELECT * FROM media_uploads WHERE approved = 1 ORDER BY id DESC").fetchall()
    conn.close()
    items = []
    for r in rows:
        if r["event"] == "engagement" and not can_eng:
            continue
        if event in ("engagement", "lebanon", "cleveland") and r["event"] != event:
            continue
        d = dict(r)
        d["url"] = f"api/media/{d['filename']}"
        items.append(d)
    return {
        "items": items,
        "can_moderate": can_mod,
        "can_view_engagement": can_eng,
        "engagement_visibility": settings.get("engagement_album_visibility", "helpers"),
    }


@app.post("/api/public/photos/upload")
async def upload_photo(
    file: UploadFile = File(...),
    event: str = Form("lebanon"),
    uploader_name: str = Form("Guest"),
    caption: str = Form(""),
    featured_on_home: str = Form("0"),
    user: dict = Depends(resolve_user),
):
    ct = (file.content_type or "").lower()
    if not (ct.startswith("image/") or ct.startswith("video/")):
        raise HTTPException(status_code=400, detail="Only image and video files are supported")

    ext = Path(file.filename or "upload.jpg").suffix.lower()
    if not ext or len(ext) > 8:
        ext = ".mp4" if ct.startswith("video/") else ".jpg"
    fname = f"{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(6)}{ext}"
    dest = MEDIA_DIR / fname

    total_bytes = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=400, detail="File must be under 300 MB")
                out.write(chunk)
    except Exception:
        if dest.exists():
            dest.unlink()
        raise

    if total_bytes == 0:
        if dest.exists():
            dest.unlink()
        raise HTTPException(status_code=400, detail="Empty file")

    ev = event if event in ("engagement", "lebanon", "cleveland") else "lebanon"
    mtype = "video" if ct.startswith("video/") else "photo"
    up_name = (uploader_name or "Guest").strip()[:60] or "Guest"
    cap = (caption or "").strip()[:200]
    can_mod = bool((user.get("permissions") or {}).get("can_moderate_photos"))
    feat = 1 if (can_mod and str(featured_on_home).lower() in ("1", "true", "yes")) else 0

    conn = get_db()
    settings = get_settings(conn)
    if ev == "engagement" and not can_view_engagement_album(user, settings):
        conn.close()
        if dest.exists():
            dest.unlink()
        raise HTTPException(status_code=403, detail="Only authorized users can upload to the Engagement album")

    approved = 1 if (can_mod or settings.get("auto_approve_photos", "1") == "1") else 0
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO media_uploads (filename, original_name, media_type, mime_type, size_bytes, event, uploader_name, caption, approved, featured_on_home, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (fname, (file.filename or "")[:120], mtype, ct, total_bytes, ev, up_name, cap, approved, feat, datetime.utcnow().isoformat() + "Z"),
    )
    mid = cur.lastrowid
    log_change(conn, up_name, "upload", "media", mid, f"Uploaded {mtype} to {ev.title()} album")
    conn.commit()
    conn.close()
    return {"ok": True, "id": mid, "approved": bool(approved), "featured_on_home": bool(feat)}


@app.get("/api/media/{filename}")
async def serve_media(filename: str):
    safe = Path(filename).name
    fpath = MEDIA_DIR / safe
    if not fpath.exists():
        raise HTTPException(status_code=404, detail="Media not found")
    return FileResponse(fpath)


@app.put("/api/admin/photos/{media_id}")
async def moderate_photo(media_id: int, payload: dict, user: dict = Depends(require_perm("can_moderate_photos"))):
    conn = get_db()
    row = conn.execute("SELECT * FROM media_uploads WHERE id = ?", (media_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Media not found")
    approved = 1 if payload.get("approved", row["approved"]) else 0
    featured = 1 if payload.get("featured_on_home", row["featured_on_home"]) else 0
    ev = str(payload.get("event", row["event"]))
    if ev not in ("engagement", "lebanon", "cleveland"):
        ev = row["event"]
    cap = str(payload.get("caption", row["caption"]) or "").strip()[:200]
    conn.execute(
        "UPDATE media_uploads SET approved = ?, featured_on_home = ?, event = ?, caption = ? WHERE id = ?",
        (approved, featured, ev, cap, media_id),
    )
    log_change(
        conn,
        user["display_name"],
        "moderate",
        "media",
        media_id,
        f"Updated media #{media_id} (approved={approved}, featured={featured}, album={ev})",
    )
    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/admin/photos/{media_id}")
async def delete_photo(media_id: int, user: dict = Depends(require_perm("can_moderate_photos"))):
    conn = get_db()
    row = conn.execute("SELECT filename FROM media_uploads WHERE id = ?", (media_id,)).fetchone()
    if row:
        fp = MEDIA_DIR / Path(row["filename"]).name
        if fp.exists():
            fp.unlink()
        conn.execute("DELETE FROM media_uploads WHERE id = ?", (media_id,))
        log_change(conn, user["display_name"], "delete", "media", media_id, f"Deleted photo/video #{media_id}")
    conn.commit()
    conn.close()
    return {"ok": True}


# ---------- Guest List & Dual-Event Management (RBAC Protected) ----------

@app.get("/api/families")
async def list_families(user: dict = Depends(require_perm("can_view_guests"))):
    conn = get_db()
    rows = [r["name"] for r in conn.execute("SELECT name FROM families ORDER BY name ASC").fetchall()]
    conn.close()
    rows = [f for f in rows if family_allowed(user, f)]
    return {"families": rows}


@app.post("/api/families")
async def add_family(payload: dict, user: dict = Depends(require_perm("can_edit_guests"))):
    name = str(payload.get("name", "")).strip()
    if not name or len(name) > 50:
        raise HTTPException(status_code=400, detail="Family/group name must be 1–50 characters")
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (name,))
    log_change(conn, user["display_name"], "create", "family", name, f"Added family/group '{name}'")
    conn.commit()
    conn.close()
    return {"ok": True, "name": name}


@app.get("/api/invitations")
async def list_invitations(
    family: Optional[str] = None,
    event: Optional[str] = "all",
    rsvp: Optional[str] = "all",
    followup_only: Optional[bool] = False,
    q: Optional[str] = None,
    user: dict = Depends(require_perm("can_view_guests")),
):
    conn = get_db()
    inv_rows = conn.execute("SELECT * FROM invitations ORDER BY id ASC").fetchall()
    guest_rows = conn.execute("SELECT * FROM guests ORDER BY invitation_id ASC, sort_order ASC, id ASC").fetchall()
    fam_rows = [r["name"] for r in conn.execute("SELECT name FROM families ORDER BY name ASC").fetchall()]
    settings = get_settings(conn)
    conn.close()

    guests_by_inv: dict[int, list[dict]] = {}
    for g in guest_rows:
        gd = dict(g)
        gd["has_followup"] = bool((gd.get("follow_up") or "").strip())
        guests_by_inv.setdefault(gd["invitation_id"], []).append(gd)

    allowed_ev = (user.get("permissions") or {}).get("allowed_events") or "both"
    visible_invs = []
    family_totals: dict[str, dict] = {f: {"family": f, "invitations": 0, "guests": 0} for f in fam_rows if family_allowed(user, f)}

    stats = {
        "total_invitations": 0,
        "total_guests": 0,
        "total_children": 0,
        "total_dietary": 0,
        "followup_count": 0,
        "lebanon_invited": 0,
        "lebanon_attending": 0,
        "lebanon_declined": 0,
        "lebanon_pending": 0,
        "cleveland_invited": 0,
        "cleveland_attending": 0,
        "cleveland_declined": 0,
        "cleveland_pending": 0,
        "overlap_guests": 0,
    }

    for r in inv_rows:
        inv = dict(r)
        fam = inv["family"] or "Friends"
        if not family_allowed(user, fam):
            continue
        if allowed_ev == "lebanon" and not inv["lebanon_invited"]:
            continue
        if allowed_ev == "cleveland" and not inv["cleveland_invited"]:
            continue

        g_list = guests_by_inv.get(inv["id"], [])
        inv["guests"] = g_list
        inv["guest_count"] = len(g_list)
        has_fu = bool(inv["to_confirm"]) or any(g["has_followup"] for g in g_list)
        inv["has_followup"] = has_fu

        stats["total_invitations"] += 1
        stats["total_guests"] += len(g_list)
        if has_fu:
            stats["followup_count"] += 1

        for g in g_list:
            if g.get("child_under_8"):
                stats["total_children"] += 1
            if g.get("dietary_restrictions"):
                stats["total_dietary"] += 1
            leb_on = bool(inv["lebanon_invited"] and g.get("lebanon_invited", 1))
            cle_on = bool(inv["cleveland_invited"] and g.get("cleveland_invited", 0))
            if leb_on:
                stats["lebanon_invited"] += 1
                lr = g.get("lebanon_rsvp") or "pending"
                if lr == "attending":
                    stats["lebanon_attending"] += 1
                elif lr == "declined":
                    stats["lebanon_declined"] += 1
                else:
                    stats["lebanon_pending"] += 1
            if cle_on:
                stats["cleveland_invited"] += 1
                cr = g.get("cleveland_rsvp") or "pending"
                if cr == "attending":
                    stats["cleveland_attending"] += 1
                elif cr == "declined":
                    stats["cleveland_declined"] += 1
                else:
                    stats["cleveland_pending"] += 1
            if leb_on and cle_on:
                stats["overlap_guests"] += 1

        ft = family_totals.setdefault(fam, {"family": fam, "invitations": 0, "guests": 0})
        ft["invitations"] += 1
        ft["guests"] += len(g_list)
        visible_invs.append(inv)

    filtered = []
    ql = (q or "").strip().lower()
    ev_f = (event or "all").lower()
    rsvp_f = (rsvp or "all").lower()

    for inv in visible_invs:
        if family and inv["family"] != family:
            continue
        if ev_f == "lebanon" and not inv["lebanon_invited"]:
            continue
        if ev_f == "cleveland" and not inv["cleveland_invited"]:
            continue
        if ev_f == "both" and not (inv["lebanon_invited"] and inv["cleveland_invited"]):
            continue
        if followup_only and not inv["has_followup"]:
            continue
        if rsvp_f in VALID_RSVP:
            def _matches_rsvp(g):
                if ev_f == "cleveland":
                    return bool(inv["cleveland_invited"] and g.get("cleveland_invited")) and (g.get("cleveland_rsvp") or "pending") == rsvp_f
                if ev_f == "lebanon":
                    return bool(inv["lebanon_invited"] and g.get("lebanon_invited", 1)) and (g.get("lebanon_rsvp") or "pending") == rsvp_f
                return (
                    (bool(inv["lebanon_invited"] and g.get("lebanon_invited", 1)) and (g.get("lebanon_rsvp") or "pending") == rsvp_f)
                    or (bool(inv["cleveland_invited"] and g.get("cleveland_invited")) and (g.get("cleveland_rsvp") or "pending") == rsvp_f)
                )
            if not any(_matches_rsvp(g) for g in inv["guests"]):
                continue
        if ql:
            hay = " ".join(
                [
                    inv["invitation_name"],
                    inv["family"],
                    inv["address"],
                    inv.get("phone", ""),
                    inv.get("email", ""),
                    inv["notes"],
                    inv["rsvp_code"],
                    *[
                        f"{g['first_name']} {g['last_name']} {g['phone']} {g['email']} {g['notes']} {g['follow_up']} {g['lebanon_table']} {g['cleveland_table']}"
                        for g in inv["guests"]
                    ],
                ]
            ).lower()
            if ql not in hay:
                continue
        filtered.append(inv)

    stats["filtered_invitations"] = len(filtered)
    stats["filtered_guests"] = sum(i["guest_count"] for i in filtered)
    stats["families"] = sorted(family_totals.keys())
    stats["by_family"] = sorted(family_totals.values(), key=lambda x: (-x["guests"], x["family"]))

    return {"invitations": filtered, "summary": stats, "settings": settings, "user": user}


@app.post("/api/invitations")
async def create_invitation(payload: dict, user: dict = Depends(require_perm("can_edit_guests"))):
    inv_name = str(payload.get("invitation_name", "")).strip()
    if not inv_name:
        raise HTTPException(status_code=400, detail="Name on Invitation is required")
    family = str(payload.get("family") or "Friends").strip()
    if not family_allowed(user, family):
        raise HTTPException(status_code=403, detail=f"Your group cannot add invitations to '{family}'")
    address = str(payload.get("address") or "").strip()
    phone = str(payload.get("phone") or "").strip()
    email = str(payload.get("email") or "").strip()
    to_confirm = 1 if payload.get("to_confirm") else 0
    notes = str(payload.get("notes") or "").strip()
    leb_inv = 1 if payload.get("lebanon_invited", True) else 0
    cle_inv = 1 if payload.get("cleveland_invited", False) else 0
    initial_guests = max(1, min(100, int(payload.get("initial_guests") or 1)))
    now_iso = datetime.utcnow().isoformat()

    conn = get_db()
    cur = conn.cursor()
    code = generate_rsvp_code(conn)
    cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (family,))
    cur.execute(
        """
        INSERT INTO invitations (
            invitation_name, family, address, phone, email, to_confirm, notes, rsvp_code,
            lebanon_invited, cleveland_invited, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (inv_name, family, address, phone, email, to_confirm, notes, code, leb_inv, cle_inv, now_iso),
    )
    inv_id = cur.lastrowid

    for idx in range(1, initial_guests + 1):
        fn, ln = build_placeholder_name(inv_name, family, idx)
        fu_text = "Confirm guest count" if (idx == 1 and to_confirm) else ""
        cur.execute(
            """
            INSERT INTO guests (
                invitation_id, first_name, last_name, phone, address, email, notes,
                follow_up, needs_followup, dietary_restrictions, child_under_8, table_number,
                lebanon_invited, lebanon_rsvp, lebanon_table,
                cleveland_invited, cleveland_rsvp, cleveland_table,
                sort_order, created_at
            ) VALUES (?, ?, ?, '', '', '', ?, ?, ?, 0, 0, '', ?, 'pending', '', ?, 'pending', '', ?, ?)
            """,
            (inv_id, fn, ln, notes if idx == 1 else "", fu_text, 1 if fu_text else 0, leb_inv, cle_inv, idx, now_iso),
        )

    log_change(conn, user["display_name"], "create", "invitation", inv_id, f"Added invitation '{inv_name}' ({family}, {initial_guests} guests)")
    conn.commit()
    conn.close()
    return {"ok": True, "id": inv_id, "rsvp_code": code}


@app.put("/api/invitations/{inv_id}")
async def update_invitation(inv_id: int, payload: dict, user: dict = Depends(require_perm("can_edit_guests"))):
    conn = get_db()
    row = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found")
    old = dict(row)
    if not family_allowed(user, old["family"]):
        conn.close()
        raise HTTPException(status_code=403, detail="Not permitted for this family")

    new_name = str(payload.get("invitation_name", old["invitation_name"])).strip()
    new_fam = str(payload.get("family", old["family"])).strip() or "Friends"
    if not family_allowed(user, new_fam):
        conn.close()
        raise HTTPException(status_code=403, detail=f"Not permitted to move to '{new_fam}'")
    new_addr = str(payload.get("address", old["address"]) or "").strip()
    new_phone = str(payload.get("phone", old.get("phone", "")) or "").strip()
    new_email = str(payload.get("email", old.get("email", "")) or "").strip()
    new_conf = 1 if payload.get("to_confirm", old["to_confirm"]) else 0
    new_notes = str(payload.get("notes", old["notes"]) or "").strip()
    new_leb = 1 if payload.get("lebanon_invited", old["lebanon_invited"]) else 0
    new_cle = 1 if payload.get("cleveland_invited", old["cleveland_invited"]) else 0

    conn.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (new_fam,))
    conn.execute(
        """
        UPDATE invitations
        SET invitation_name=?, family=?, address=?, phone=?, email=?, to_confirm=?, notes=?, lebanon_invited=?, cleveland_invited=?
        WHERE id=?
        """,
        (new_name, new_fam, new_addr, new_phone, new_email, new_conf, new_notes, new_leb, new_cle, inv_id),
    )

    # Sync newly enabled event to child guests so they inherit the invite
    if new_leb and not old["lebanon_invited"]:
        conn.execute("UPDATE guests SET lebanon_invited = 1 WHERE invitation_id = ?", (inv_id,))
    if new_cle and not old["cleveland_invited"]:
        conn.execute("UPDATE guests SET cleveland_invited = 1 WHERE invitation_id = ?", (inv_id,))

    diffs = []
    for k, o, n in [
        ("invitation_name", old["invitation_name"], new_name),
        ("family", old["family"], new_fam),
        ("address", old["address"], new_addr),
        ("phone", old.get("phone", ""), new_phone),
        ("email", old.get("email", ""), new_email),
        ("lebanon_invited", old["lebanon_invited"], new_leb),
        ("cleveland_invited", old["cleveland_invited"], new_cle),
        ("notes", old["notes"], new_notes),
    ]:
        if o != n:
            diffs.append(f"{k}: '{o}' -> '{n}'")
    if diffs:
        log_change(conn, user["display_name"], "update", "invitation", inv_id, f"Updated invitation '{new_name}'", "; ".join(diffs))

    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/invitations/{inv_id}")
async def delete_invitation(inv_id: int, user: dict = Depends(require_perm("can_delete_guests"))):
    conn = get_db()
    row = conn.execute("SELECT invitation_name, family FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if row:
        if not family_allowed(user, row["family"]):
            conn.close()
            raise HTTPException(status_code=403, detail="Not permitted for this family")
        log_change(conn, user["display_name"], "delete", "invitation", inv_id, f"Deleted invitation '{row['invitation_name']}' ({row['family']})")
    conn.execute("DELETE FROM invitations WHERE id = ?", (inv_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/invitations/{inv_id}/guests")
async def add_guest(inv_id: int, payload: dict, user: dict = Depends(require_perm("can_edit_guests"))):
    conn = get_db()
    inv = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found")
    if not family_allowed(user, inv["family"]):
        conn.close()
        raise HTTPException(status_code=403, detail="Not permitted for this family")

    cnt = conn.execute("SELECT COUNT(*) AS c FROM guests WHERE invitation_id = ?", (inv_id,)).fetchone()["c"]
    next_idx = cnt + 1
    def_fn, def_ln = build_placeholder_name(inv["invitation_name"], inv["family"], next_idx)
    fn = str(payload.get("first_name", "")).strip()
    ln = str(payload.get("last_name", "")).strip()
    if not fn and not ln:
        fn, ln = def_fn, def_ln

    fu = str(payload.get("follow_up") or "").strip()
    now_iso = datetime.utcnow().isoformat()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO guests (
            invitation_id, first_name, last_name, phone, address, email, notes,
            follow_up, needs_followup, dietary_restrictions, child_under_8, table_number,
            lebanon_invited, lebanon_rsvp, lebanon_table,
            cleveland_invited, cleveland_rsvp, cleveland_table,
            sort_order, created_at
        ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, '', ?, 'pending', '', ?, 'pending', '', ?, ?)
        """,
        (
            inv_id, fn, ln,
            str(payload.get("phone") or "").strip(),
            str(payload.get("email") or "").strip(),
            str(payload.get("notes") or "").strip(),
            fu, 1 if fu else 0,
            1 if payload.get("dietary_restrictions") else 0,
            1 if payload.get("child_under_8") else 0,
            int(inv["lebanon_invited"]),
            int(inv["cleveland_invited"]),
            next_idx, now_iso,
        ),
    )
    gid = cur.lastrowid
    disp = f"{fn} {ln}".strip()
    log_change(conn, user["display_name"], "create", "guest", gid, f"Added guest '{disp}' under '{inv['invitation_name']}'")
    conn.commit()
    row = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (gid,)).fetchone())
    conn.close()
    return {"guest": row}


@app.put("/api/guests/{guest_id}")
async def update_guest(guest_id: int, payload: dict, user: dict = Depends(require_perm("can_edit_guests"))):
    conn = get_db()
    row = conn.execute(
        "SELECT g.*, i.invitation_name, i.family FROM guests g JOIN invitations i ON i.id = g.invitation_id WHERE g.id = ?",
        (guest_id,),
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Guest not found")
    old = dict(row)
    if not family_allowed(user, old["family"]):
        conn.close()
        raise HTTPException(status_code=403, detail="Not permitted for this family")

    new_fn = str(payload.get("first_name", old["first_name"]) or "").strip()
    new_ln = str(payload.get("last_name", old["last_name"]) or "").strip()
    new_phone = str(payload.get("phone", old["phone"]) or "").strip()
    new_email = str(payload.get("email", old["email"]) or "").strip()
    new_notes = str(payload.get("notes", old["notes"]) or "").strip()
    new_fu = str(payload.get("follow_up", old["follow_up"]) or "").strip()
    new_needs_fu = 1 if new_fu else 0
    new_diet = 1 if payload.get("dietary_restrictions", old["dietary_restrictions"]) else 0
    new_child = 1 if payload.get("child_under_8", old["child_under_8"]) else 0
    new_leb_inv = 1 if payload.get("lebanon_invited", old["lebanon_invited"]) else 0
    new_leb_rsvp = str(payload.get("lebanon_rsvp", old["lebanon_rsvp"]) or "pending").lower()
    if new_leb_rsvp not in VALID_RSVP:
        new_leb_rsvp = "pending"
    new_leb_tbl = str(payload.get("lebanon_table", old["lebanon_table"]) or "").strip()
    new_cle_inv = 1 if payload.get("cleveland_invited", old["cleveland_invited"]) else 0
    new_cle_rsvp = str(payload.get("cleveland_rsvp", old["cleveland_rsvp"]) or "pending").lower()
    if new_cle_rsvp not in VALID_RSVP:
        new_cle_rsvp = "pending"
    new_cle_tbl = str(payload.get("cleveland_table", old["cleveland_table"]) or "").strip()

    conn.execute(
        """
        UPDATE guests
        SET first_name=?, last_name=?, phone=?, email=?, notes=?, follow_up=?, needs_followup=?,
            dietary_restrictions=?, child_under_8=?, table_number=?,
            lebanon_invited=?, lebanon_rsvp=?, lebanon_table=?,
            cleveland_invited=?, cleveland_rsvp=?, cleveland_table=?
        WHERE id=?
        """,
        (
            new_fn, new_ln, new_phone, new_email, new_notes, new_fu, new_needs_fu,
            new_diet, new_child, new_leb_tbl,
            new_leb_inv, new_leb_rsvp, new_leb_tbl,
            new_cle_inv, new_cle_rsvp, new_cle_tbl,
            guest_id,
        ),
    )

    diffs = []
    for k, o, n in [
        ("name", f"{old['first_name']} {old['last_name']}".strip(), f"{new_fn} {new_ln}".strip()),
        ("phone", old["phone"], new_phone),
        ("email", old["email"], new_email),
        ("lebanon_rsvp", old["lebanon_rsvp"], new_leb_rsvp),
        ("lebanon_table", old["lebanon_table"], new_leb_tbl),
        ("cleveland_rsvp", old["cleveland_rsvp"], new_cle_rsvp),
        ("cleveland_table", old["cleveland_table"], new_cle_tbl),
        ("dietary", old["dietary_restrictions"], new_diet),
        ("child_<8", old["child_under_8"], new_child),
        ("follow_up", old["follow_up"], new_fu),
    ]:
        if o != n:
            diffs.append(f"{k}: '{o}' -> '{n}'")
    if diffs:
        disp = f"{new_fn} {new_ln}".strip() or f"Guest #{guest_id}"
        log_change(conn, user["display_name"], "update", "guest", guest_id, f"Updated '{disp}' ({old['invitation_name']})", "; ".join(diffs))

    conn.commit()
    updated = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone())
    conn.close()
    return {"guest": updated}


@app.delete("/api/guests/{guest_id}")
async def delete_guest(guest_id: int, user: dict = Depends(require_perm("can_edit_guests"))):
    conn = get_db()
    row = conn.execute(
        "SELECT g.first_name, g.last_name, i.invitation_name, i.family FROM guests g JOIN invitations i ON i.id = g.invitation_id WHERE g.id = ?",
        (guest_id,),
    ).fetchone()
    if row:
        if not family_allowed(user, row["family"]):
            conn.close()
            raise HTTPException(status_code=403, detail="Not permitted for this family")
        disp = f"{row['first_name']} {row['last_name']}".strip()
        log_change(conn, user["display_name"], "delete", "guest", guest_id, f"Removed guest '{disp}' from '{row['invitation_name']}'")
    conn.execute("DELETE FROM guests WHERE id = ?", (guest_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/invitations/{inv_id}/qr.svg")
async def invitation_qr(inv_id: int, user: dict = Depends(require_perm("can_view_guests"))):
    conn = get_db()
    inv = conn.execute("SELECT rsvp_code, family FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    settings = get_settings(conn)
    conn.close()
    if not inv:
        raise HTTPException(status_code=404, detail="Invitation not found")
    if not family_allowed(user, inv["family"]):
        raise HTTPException(status_code=403, detail="Not permitted for this family")

    base = (settings.get("primary_url") or "https://www.michoandgigi.com").rstrip("/")
    url = f"{base}/r/{inv['rsvp_code']}"
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=6, border=2, dark="#111827", light="#ffffff")
    return Response(content=buf.getvalue(), media_type="image/svg+xml")


# ---------- Admin: User Groups, Individual Users, Settings & Audit ----------

@app.get("/api/admin/rbac")
async def admin_get_rbac(user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    groups = []
    for r in conn.execute("SELECT * FROM user_groups ORDER BY is_admin DESC, id ASC").fetchall():
        d = dict(r)
        try:
            d["allowed_families"] = json.loads(d["allowed_families"] or '["*"]')
        except Exception:
            d["allowed_families"] = ["*"]
        groups.append(d)
    users = [
        dict(r)
        for r in conn.execute(
            """
            SELECT u.id, u.username, u.display_name, u.group_id, u.active, u.created_at, g.name AS group_name
            FROM app_users u
            JOIN user_groups g ON g.id = u.group_id
            ORDER BY u.id ASC
            """
        ).fetchall()
    ]
    families = [r["name"] for r in conn.execute("SELECT name FROM families ORDER BY name ASC").fetchall()]
    settings = get_settings(conn)
    conn.close()
    return {"groups": groups, "users": users, "families": families, "settings": settings}


@app.post("/api/admin/groups")
async def admin_create_group(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    name = str(payload.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="Group name required")
    fams = payload.get("allowed_families")
    if not isinstance(fams, list) or not fams:
        fams = ["*"]
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO user_groups (
                name, description, is_admin, can_view_guests, can_edit_guests, can_delete_guests,
                can_send_invites, can_moderate_photos, can_view_audit, can_manage_users,
                allowed_families, allowed_events, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                str(payload.get("description") or "").strip(),
                1 if payload.get("is_admin") else 0,
                1 if payload.get("can_view_guests", True) else 0,
                1 if payload.get("can_edit_guests", True) else 0,
                1 if payload.get("can_delete_guests", False) else 0,
                1 if payload.get("can_send_invites", True) else 0,
                1 if payload.get("can_moderate_photos", False) else 0,
                1 if payload.get("can_view_audit", False) else 0,
                1 if payload.get("can_manage_users", False) else 0,
                json.dumps(fams),
                str(payload.get("allowed_events") or "both"),
                datetime.utcnow().isoformat() + "Z",
            ),
        )
        gid = cur.lastrowid
        log_change(conn, user["display_name"], "create", "group", gid, f"Created user group '{name}'")
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="Group name already exists")
    conn.close()
    return {"ok": True, "id": gid}


@app.put("/api/admin/groups/{group_id}")
async def admin_update_group(group_id: int, payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    row = conn.execute("SELECT * FROM user_groups WHERE id = ?", (group_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Group not found")
    fams = payload.get("allowed_families")
    fams_json = json.dumps(fams) if isinstance(fams, list) and fams else row["allowed_families"]
    conn.execute(
        """
        UPDATE user_groups
        SET name=?, description=?, is_admin=?, can_view_guests=?, can_edit_guests=?, can_delete_guests=?,
            can_send_invites=?, can_moderate_photos=?, can_view_audit=?, can_manage_users=?,
            allowed_families=?, allowed_events=?
        WHERE id=?
        """,
        (
            str(payload.get("name", row["name"])).strip() or row["name"],
            str(payload.get("description", row["description"]) or "").strip(),
            1 if payload.get("is_admin", row["is_admin"]) else 0,
            1 if payload.get("can_view_guests", row["can_view_guests"]) else 0,
            1 if payload.get("can_edit_guests", row["can_edit_guests"]) else 0,
            1 if payload.get("can_delete_guests", row["can_delete_guests"]) else 0,
            1 if payload.get("can_send_invites", row["can_send_invites"]) else 0,
            1 if payload.get("can_moderate_photos", row["can_moderate_photos"]) else 0,
            1 if payload.get("can_view_audit", row["can_view_audit"]) else 0,
            1 if payload.get("can_manage_users", row["can_manage_users"]) else 0,
            fams_json,
            str(payload.get("allowed_events", row["allowed_events"]) or "both"),
            group_id,
        ),
    )
    log_change(conn, user["display_name"], "update", "group", group_id, f"Updated user group '{payload.get('name', row['name'])}'")
    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/admin/groups/{group_id}")
async def admin_delete_group(group_id: int, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    in_use = conn.execute("SELECT COUNT(*) AS c FROM app_users WHERE group_id = ?", (group_id,)).fetchone()["c"]
    if in_use > 0:
        conn.close()
        raise HTTPException(status_code=400, detail="Reassign users out of this group before deleting it")
    conn.execute("DELETE FROM user_groups WHERE id = ? AND name != 'Admins'", (group_id,))
    log_change(conn, user["display_name"], "delete", "group", group_id, f"Deleted user group #{group_id}")
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/admin/users")
async def admin_create_user(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    uname = str(payload.get("username", "")).strip()
    display = str(payload.get("display_name") or uname).strip()
    pw = str(payload.get("password", ""))
    group_id = int(payload.get("group_id") or 0)
    if not uname or len(pw) < 4 or not group_id:
        raise HTTPException(status_code=400, detail="Username, password (4+ chars), and group are required")
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO app_users (username, display_name, password_hash, group_id, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (uname, display, hash_password(pw), group_id, datetime.utcnow().isoformat() + "Z"),
        )
        uid = cur.lastrowid
        log_change(conn, user["display_name"], "create", "user", uid, f"Created user '{display}' (@{uname})")
        conn.commit()
    except sqlite3.IntegrityError:
        conn.close()
        raise HTTPException(status_code=400, detail="Username already exists")
    conn.close()
    return {"ok": True, "id": uid}


@app.put("/api/admin/users/{user_id}")
async def admin_update_user(user_id: int, payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    row = conn.execute("SELECT * FROM app_users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    display = str(payload.get("display_name", row["display_name"])).strip() or row["username"]
    group_id = int(payload.get("group_id", row["group_id"]))
    active = 1 if payload.get("active", row["active"]) else 0
    pw = str(payload.get("password") or "")
    if pw:
        conn.execute(
            "UPDATE app_users SET display_name=?, group_id=?, active=?, password_hash=? WHERE id=?",
            (display, group_id, active, hash_password(pw), user_id),
        )
    else:
        conn.execute(
            "UPDATE app_users SET display_name=?, group_id=?, active=? WHERE id=?",
            (display, group_id, active, user_id),
        )
    log_change(conn, user["display_name"], "update", "user", user_id, f"Updated user '{display}'")
    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: int, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    row = conn.execute("SELECT display_name, username FROM app_users WHERE id = ?", (user_id,)).fetchone()
    if row:
        log_change(conn, user["display_name"], "delete", "user", user_id, f"Deleted user '{row['display_name']}' (@{row['username']})")
    conn.execute("DELETE FROM app_users WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.put("/api/admin/settings")
async def admin_update_settings(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    for k, v in payload.items():
        if k in DEFAULT_SETTINGS:
            conn.execute("INSERT OR REPLACE INTO site_settings (key, value) VALUES (?, ?)", (k, str(v or "").strip()))
    log_change(conn, user["display_name"], "update", "settings", "site", "Updated wedding site settings")
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/audit")
async def get_audit_log(limit: int = 200, user: dict = Depends(require_perm("can_view_audit"))):
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(limit, 1000),)).fetchall()]
    conn.close()
    return {"logs": rows}


@app.get("/api/admin/traffic")
async def get_traffic(limit: int = 200, user: dict = Depends(require_perm("can_view_audit"))):
    conn = get_db()
    # Backfill up to 10 recent visits missing IP location
    missing = conn.execute("SELECT id, ip FROM site_visits WHERE location = '' AND ip != '' ORDER BY id DESC LIMIT 10").fetchall()
    for m in missing:
        loc, cc = lookup_ip_geo(m["ip"])
        if loc:
            conn.execute(
                "UPDATE site_visits SET location = ?, country = CASE WHEN country = '' THEN ? ELSE country END WHERE id = ?",
                (loc, cc, m["id"]),
            )
    if missing:
        conn.commit()
    all_rows = conn.execute("SELECT * FROM site_visits ORDER BY id DESC LIMIT 5000").fetchall()
    conn.close()

    today_prefix = datetime.utcnow().strftime("%Y-%m-%d")
    unique_ips = set()
    today_count = 0
    mobile_count = 0
    desktop_count = 0
    by_country: dict[str, int] = {}

    for r in all_rows:
        if r["ip"]:
            unique_ips.add(r["ip"])
        if (r["timestamp"] or "").startswith(today_prefix):
            today_count += 1
        if r["device_type"] in ("Mobile", "Tablet"):
            mobile_count += 1
        else:
            desktop_count += 1
        c = r["country"] or "Local"
        by_country[c] = by_country.get(c, 0) + 1

    visits = [dict(r) for r in all_rows[: min(limit, 500)]]
    return {
        "summary": {
            "total_visits": len(all_rows),
            "unique_visitors": len(unique_ips),
            "today_visits": today_count,
            "mobile_visits": mobile_count,
            "desktop_visits": desktop_count,
            "by_country": sorted([{"country": k, "count": v} for k, v in by_country.items()], key=lambda x: -x["count"]),
        },
        "visits": visits,
    }


@app.delete("/api/admin/traffic")
async def clear_traffic(user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    conn.execute("DELETE FROM site_visits")
    log_change(conn, user["display_name"], "delete", "traffic", "all", "Cleared site traffic log")
    conn.commit()
    conn.close()
    return {"ok": True}


def _format_time_12h(hhmm: str) -> str:
    if not hhmm or ":" not in hhmm:
        return hhmm or ""
    try:
        h, m = map(int, hhmm.split(":")[:2])
        ampm = "PM" if h >= 12 else "AM"
        h12 = h % 12 or 12
        return f"{h12}:{m:02d} {ampm}"
    except Exception:
        return hhmm


def _send_twilio_message(settings: dict, to_number: str, body: str, channel: str = "sms") -> tuple[bool, str]:
    sid = (settings.get("twilio_account_sid") or "").strip()
    token = (settings.get("twilio_auth_token") or "").strip()
    if not sid or not token:
        return False, "Twilio Account SID and Auth Token are not configured yet"
    ch = "whatsapp" if channel == "whatsapp" else "sms"
    from_num = (settings.get("twilio_whatsapp_from") if ch == "whatsapp" else settings.get("twilio_sms_from")) or ""
    from_num = from_num.strip()
    if not from_num:
        return False, f"Twilio {ch.upper()} From number is not configured"
    to_clean = to_number.strip()
    if not to_clean.startswith("+") and not to_clean.startswith("whatsapp:"):
        digits = normalize_phone(to_clean)
        to_clean = f"+1{digits}" if len(digits) == 10 else f"+{digits}"
    if ch == "whatsapp":
        if not from_num.startswith("whatsapp:"):
            from_num = f"whatsapp:{from_num}"
        if not to_clean.startswith("whatsapp:"):
            to_clean = f"whatsapp:{to_clean}"
    else:
        from_num = from_num.replace("whatsapp:", "")
        to_clean = to_clean.replace("whatsapp:", "")

    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    data = urllib.parse.urlencode({"From": from_num, "To": to_clean, "Body": body}).encode("utf-8")
    auth = base64.b64encode(f"{sid}:{token}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", f"Basic {auth}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            return True, str(res.get("sid") or "sent")
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", errors="ignore")[:240]
        return False, f"Twilio HTTP {e.code}: {err_txt}"
    except Exception as e:
        return False, str(e)


def _match_invitation_by_phone_or_code(conn: sqlite3.Connection, sender_digits: str, body: str):
    # 1. Check for 6-char RSVP code in message
    for tok in re.findall(r"\b[A-Z0-9]{6}\b", (body or "").upper()):
        inv = conn.execute("SELECT * FROM invitations WHERE upper(rsvp_code) = ?", (tok,)).fetchone()
        if inv:
            return inv
    # 2. Match by invitation phone or guest phone (last 7 digits)
    if len(sender_digits) >= 7:
        tail = sender_digits[-7:]
        for ir in conn.execute("SELECT * FROM invitations WHERE phone != ''").fetchall():
            if normalize_phone(ir["phone"]).endswith(tail):
                return ir
        for g in conn.execute("SELECT invitation_id, phone FROM guests WHERE phone != ''").fetchall():
            if normalize_phone(g["phone"]).endswith(tail):
                return conn.execute("SELECT * FROM invitations WHERE id = ?", (g["invitation_id"],)).fetchone()
    return None


@app.post("/api/webhooks/twilio")
async def twilio_webhook(request: Request):
    """Native Twilio SMS & WhatsApp webhook returning TwiML XML."""
    form = await request.form()
    raw_from = str(form.get("From") or "").strip()
    raw_to = str(form.get("To") or "").strip()
    raw_body = str(form.get("Body") or "").strip()
    channel = "whatsapp" if raw_from.lower().startswith("whatsapp:") else "sms"
    sender_digits = normalize_phone(raw_from)

    conn = get_db()
    settings = get_settings(conn, include_secrets=False)
    base_url = (settings.get("primary_url") or "https://www.michoandgigi.com").rstrip("/")
    couple = settings.get("couple_names") or "Micho & Gigi"
    inv = _match_invitation_by_phone_or_code(conn, sender_digits, raw_body)

    now_iso = datetime.utcnow().isoformat() + "Z"
    conn.execute(
        """
        INSERT INTO messages_log (timestamp, direction, channel, from_number, to_number, body, invitation_id, invitation_name, status)
        VALUES (?, 'inbound', ?, ?, ?, ?, ?, ?, 'received')
        """,
        (now_iso, channel, raw_from, raw_to, raw_body, inv["id"] if inv else None, inv["invitation_name"] if inv else ""),
    )

    upper = raw_body.upper().strip()
    reply = ""

    if upper in ("STOP", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"):
        reply = f"{couple} Wedding: You've been unsubscribed from wedding texts. Reply START anytime to rejoin."
    elif upper in ("HELP", "MENU", "?"):
        reply = (
            f"{couple} Wedding Concierge:\n"
            "• Reply YES or NO to RSVP (or LEBANON YES / CLEVELAND YES)\n"
            "• Reply INFO for dates, times & venues\n"
            "• Reply PHOTOS for our photo gallery\n"
            "• Reply STATUS to check your RSVP\n"
            f"• Online: {base_url}/rsvp\n"
            "Reply STOP to opt out."
        )
    elif any(k in upper for k in ("INFO", "DATE", "TIME", "VENUE", "WHERE", "WHEN", "DIRECTIONS", "LOCATION")):
        leb_t = _format_time_12h(settings.get("lebanon_ceremony_time") or settings.get("lebanon_time") or "16:00")
        lines = [f"{couple} Wedding Info:"]
        leb_line = f"Lebanon: {settings.get('lebanon_date') or 'Aug 7, 2027'} at {leb_t}"
        if settings.get("lebanon_ceremony_venue"):
            leb_line += f" — {settings['lebanon_ceremony_venue']}"
        if settings.get("lebanon_ceremony_address"):
            leb_line += f" ({settings['lebanon_ceremony_address']})"
        lines.append(leb_line)
        if settings.get("lebanon_reception_venue"):
            rec = f"Lebanon Reception: {settings['lebanon_reception_venue']}"
            if settings.get("lebanon_reception_time"):
                rec += f" at {_format_time_12h(settings['lebanon_reception_time'])}"
            lines.append(rec)
        cle_line = f"Cleveland Reception: {settings.get('cleveland_date') or 'TBD'}"
        if settings.get("cleveland_reception_venue"):
            cle_line += f" — {settings['cleveland_reception_venue']}"
        lines.append(cle_line)
        lines.append(f"Full details: {base_url}")
        reply = "\n".join(lines)
    elif "PHOTO" in upper or "PICTURE" in upper or "VIDEO" in upper:
        reply = f"Share & view wedding photos and videos here: {base_url}/photos"
    elif "STATUS" in upper:
        if inv:
            guests = conn.execute("SELECT first_name, last_name, lebanon_rsvp, cleveland_rsvp FROM guests WHERE invitation_id = ? ORDER BY sort_order, id", (inv["id"],)).fetchall()
            g_lines = [f"- {g['first_name']} {g['last_name']}".strip() + f" (LB: {g['lebanon_rsvp']}" + (f", CLE: {g['cleveland_rsvp']}" if inv["cleveland_invited"] else "") + ")" for g in guests[:10]]
            reply = f"RSVP for {inv['invitation_name']}:\n" + "\n".join(g_lines) + f"\nUpdate anytime: {base_url}/r/{inv['rsvp_code']}"
        else:
            reply = f"We couldn't match your phone number yet. Text your 6-character RSVP code or visit {base_url}/rsvp."
    else:
        # Check for RSVP intent (YES / NO / MAYBE)
        status = None
        if re.search(r"\b(YES|Y|ATTENDING|COMING|ACCEPT)\b", upper):
            status = "attending"
        elif re.search(r"\b(NO|N|DECLINE|DECLINED|CANT|CAN'T|UNABLE)\b", upper):
            status = "declined"
        elif re.search(r"\b(MAYBE|UNSURE)\b", upper):
            status = "maybe"

        if status and inv:
            want_leb = "LEBANON" in upper or "LB" in upper or "BOTH" in upper
            want_cle = "CLEVELAND" in upper or "CLE" in upper or "BOTH" in upper
            if not want_leb and not want_cle:
                want_leb = bool(inv["lebanon_invited"])
                want_cle = bool(inv["cleveland_invited"])
            updated_evs = []
            if want_leb and inv["lebanon_invited"]:
                conn.execute("UPDATE guests SET lebanon_rsvp = ? WHERE invitation_id = ?", (status, inv["id"]))
                updated_evs.append("Lebanon")
            if want_cle and inv["cleveland_invited"]:
                conn.execute("UPDATE guests SET cleveland_rsvp = ? WHERE invitation_id = ?", (status, inv["id"]))
                updated_evs.append("Cleveland")
            ev_txt = " & ".join(updated_evs) or "Wedding"
            log_change(
                conn,
                f"{channel.upper()} ({inv['invitation_name']})",
                "rsvp",
                "invitation",
                inv["id"],
                f"{channel.upper()} RSVP '{status}' for {ev_txt} ({inv['invitation_name']})",
                f"Message: {raw_body}",
            )
            reply = (
                f"{couple} Wedding: Thank you, {inv['invitation_name']}! "
                f"We've marked your party as {status.title()} for {ev_txt}. "
                f"To edit individual guest names or details: {base_url}/r/{inv['rsvp_code']}"
            )
        elif inv:
            reply = (
                f"Thanks for messaging {couple} Wedding, {inv['invitation_name']}! "
                f"We've received your note. Reply YES/NO to RSVP, INFO for event details, or manage your invitation here: {base_url}/r/{inv['rsvp_code']}"
            )
        else:
            reply = (
                f"Hi from {couple} Wedding! We received your message. "
                f"To RSVP by text, reply with your 6-character RSVP code + YES/NO, reply INFO for wedding details, or visit {base_url}/rsvp."
            )

    conn.execute(
        """
        INSERT INTO messages_log (timestamp, direction, channel, from_number, to_number, body, invitation_id, invitation_name, status)
        VALUES (?, 'outbound', ?, ?, ?, ?, ?, ?, 'replied')
        """,
        (datetime.utcnow().isoformat() + "Z", channel, raw_to, raw_from, reply, inv["id"] if inv else None, inv["invitation_name"] if inv else ""),
    )
    conn.commit()
    conn.close()

    twiml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{html_lib.escape(reply)}</Message></Response>'
    return Response(content=twiml, media_type="application/xml")


@app.get("/api/admin/messages")
async def admin_get_messages(limit: int = 100, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM messages_log ORDER BY id DESC LIMIT ?", (min(limit, 500),)).fetchall()]
    s = get_settings(conn, include_secrets=True)
    conn.close()
    tok = s.get("twilio_auth_token") or ""
    return {
        "messages": rows,
        "twilio": {
            "account_sid": s.get("twilio_account_sid") or "",
            "has_auth_token": bool(tok),
            "sms_from": s.get("twilio_sms_from") or "",
            "whatsapp_from": s.get("twilio_whatsapp_from") or "",
            "webhook_url": f"{(s.get('primary_url') or 'https://www.michoandgigi.com').rstrip('/')}/api/webhooks/twilio",
        },
    }


@app.put("/api/admin/twilio")
async def admin_save_twilio(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    conn = get_db()
    mapping = {
        "account_sid": "twilio_account_sid",
        "auth_token": "twilio_auth_token",
        "sms_from": "twilio_sms_from",
        "whatsapp_from": "twilio_whatsapp_from",
    }
    for pk, sk in mapping.items():
        if pk in payload:
            val = str(payload.get(pk) or "").strip()
            if pk == "auth_token" and not val:
                continue  # keep existing token if blank
            conn.execute("INSERT OR REPLACE INTO site_settings (key, value) VALUES (?, ?)", (sk, val))
    if payload.get("sms_from"):
        conn.execute("INSERT OR REPLACE INTO site_settings (key, value) VALUES ('sms_number', ?)", (str(payload["sms_from"]).strip(),))
    if payload.get("whatsapp_from"):
        conn.execute("INSERT OR REPLACE INTO site_settings (key, value) VALUES ('whatsapp_number', ?)", (str(payload["whatsapp_from"]).replace("whatsapp:", "").strip(),))
    log_change(conn, user["display_name"], "update", "settings", "twilio", "Updated Twilio SMS/WhatsApp settings")
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/admin/messages/send")
async def admin_send_message(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    to_num = str(payload.get("to") or "").strip()
    body = str(payload.get("body") or "").strip()
    channel = "whatsapp" if str(payload.get("channel") or "sms").lower() == "whatsapp" else "sms"
    inv_name = str(payload.get("invitation_name") or "").strip()
    if not to_num or not body:
        raise HTTPException(status_code=400, detail="Recipient phone number and message body are required")
    conn = get_db()
    settings = get_settings(conn, include_secrets=True)
    ok, info = _send_twilio_message(settings, to_num, body, channel)
    from_num = settings.get("twilio_whatsapp_from") if channel == "whatsapp" else settings.get("twilio_sms_from")
    conn.execute(
        """
        INSERT INTO messages_log (timestamp, direction, channel, from_number, to_number, body, invitation_name, status)
        VALUES (?, 'outbound', ?, ?, ?, ?, ?, ?)
        """,
        (datetime.utcnow().isoformat() + "Z", channel, from_num or "", to_num, body, inv_name, "sent" if ok else f"error: {info[:120]}"),
    )
    conn.commit()
    conn.close()
    if not ok:
        raise HTTPException(status_code=400, detail=info)
    return {"ok": True, "sid": info}


@app.post("/api/admin/messages/broadcast")
async def admin_broadcast_message(payload: dict, user: dict = Depends(require_perm("can_manage_users"))):
    audience = str(payload.get("audience") or "pending").lower()
    channel = "whatsapp" if str(payload.get("channel") or "sms").lower() == "whatsapp" else "sms"
    template = str(payload.get("body") or "").strip()
    if not template:
        raise HTTPException(status_code=400, detail="Message text is required")

    conn = get_db()
    settings = get_settings(conn, include_secrets=True)
    base_url = (settings.get("primary_url") or "https://www.michoandgigi.com").rstrip("/")
    invs = conn.execute("SELECT * FROM invitations WHERE phone != '' ORDER BY id ASC").fetchall()
    sent, failed = 0, 0
    errors = []

    for inv in invs:
        guests = conn.execute("SELECT lebanon_rsvp, cleveland_rsvp FROM guests WHERE invitation_id = ?", (inv["id"],)).fetchall()
        if audience == "lebanon" and not inv["lebanon_invited"]:
            continue
        if audience == "cleveland" and not inv["cleveland_invited"]:
            continue
        if audience == "pending" and not any(g["lebanon_rsvp"] == "pending" or g["cleveland_rsvp"] == "pending" for g in guests):
            continue
        if audience == "attending" and not any(g["lebanon_rsvp"] == "attending" or g["cleveland_rsvp"] == "attending" for g in guests):
            continue

        msg = template.replace("{name}", inv["invitation_name"]).replace("{rsvp_link}", f"{base_url}/r/{inv['rsvp_code']}")
        ok, info = _send_twilio_message(settings, inv["phone"], msg, channel)
        from_num = settings.get("twilio_whatsapp_from") if channel == "whatsapp" else settings.get("twilio_sms_from")
        conn.execute(
            """
            INSERT INTO messages_log (timestamp, direction, channel, from_number, to_number, body, invitation_id, invitation_name, status)
            VALUES (?, 'outbound', ?, ?, ?, ?, ?, ?, ?)
            """,
            (datetime.utcnow().isoformat() + "Z", channel, from_num or "", inv["phone"], msg, inv["id"], inv["invitation_name"], "sent" if ok else f"error: {info[:120]}"),
        )
        if ok:
            sent += 1
        else:
            failed += 1
            if len(errors) < 5:
                errors.append(f"{inv['invitation_name']}: {info}")

    log_change(conn, user["display_name"], "broadcast", "messages", audience, f"Sent {channel.upper()} broadcast to {audience}: {sent} sent, {failed} failed")
    conn.commit()
    conn.close()
    return {"ok": True, "sent": sent, "failed": failed, "errors": errors}


# ---------- Phase 2 Ready Webhooks (WhatsApp / SMS Text-to-RSVP) ----------

@app.post("/api/webhooks/text-rsvp")
async def text_rsvp_webhook(payload: dict):
    """Generic webhook ready for Twilio SMS or WhatsApp Cloud API bridge:
    Accepts { 'from': '+1...', 'body': 'YES 2', 'channel': 'whatsapp'|'sms', 'event': 'lebanon'|'cleveland' }.
    """
    sender = normalize_phone(str(payload.get("from") or ""))
    body = str(payload.get("body") or "").strip().upper()
    channel = str(payload.get("channel") or "sms").lower()
    if len(sender) < 7 or not body:
        raise HTTPException(status_code=400, detail="Missing sender phone or message body")

    status = "attending" if body.startswith(("YES", "Y", "ATTENDING", "COMING")) else (
        "declined" if body.startswith(("NO", "N", "DECLINE", "CANT", "CAN'T")) else None
    )
    if not status:
        return {"ok": False, "reply": "Reply YES or NO to update your RSVP, or visit www.michoandgigi.com/rsvp"}

    conn = get_db()
    matched_inv = None
    for g in conn.execute("SELECT invitation_id, phone FROM guests WHERE phone != ''").fetchall():
        if normalize_phone(g["phone"]).endswith(sender[-7:]):
            matched_inv = conn.execute("SELECT * FROM invitations WHERE id = ?", (g["invitation_id"],)).fetchone()
            break

    if not matched_inv:
        conn.close()
        return {"ok": False, "reply": "We couldn't match your phone number. Please RSVP at www.michoandgigi.com/rsvp"}

    event_target = str(payload.get("event") or ("lebanon" if channel == "whatsapp" else "cleveland")).lower()
    col = "cleveland_rsvp" if event_target == "cleveland" else "lebanon_rsvp"
    conn.execute(f"UPDATE guests SET {col} = ? WHERE invitation_id = ?", (status, matched_inv["id"]))
    log_change(
        conn,
        f"{channel.upper()} Bot ({matched_inv['invitation_name']})",
        "rsvp",
        "invitation",
        matched_inv["id"],
        f"{channel.upper()} RSVP '{status}' for {event_target.title()} ({matched_inv['invitation_name']})",
        f"Raw message: {body}",
    )
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "reply": f"Thank you! Marked {matched_inv['invitation_name']} as {status.title()} for {event_target.title()}.",
    }


@app.get("/api/export.csv")
async def export_csv(user: dict = Depends(require_perm("can_view_guests"))):
    conn = get_db()
    rows = conn.execute(
        """
        SELECT i.id AS inv_id, i.family, i.invitation_name, i.address AS inv_address,
               i.phone AS inv_phone, i.email AS inv_email, i.rsvp_code,
               i.lebanon_invited AS inv_leb, i.cleveland_invited AS inv_cle, i.notes AS inv_notes,
               g.first_name, g.last_name, g.phone, g.email,
               g.lebanon_invited, g.lebanon_rsvp, g.lebanon_table,
               g.cleveland_invited, g.cleveland_rsvp, g.cleveland_table,
               g.dietary_restrictions, g.child_under_8, g.notes AS guest_notes, g.follow_up
        FROM invitations i
        LEFT JOIN guests g ON g.invitation_id = i.id
        ORDER BY i.id ASC, g.sort_order ASC, g.id ASC
        """
    ).fetchall()
    conn.close()

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(
        [
            "Invitation ID", "RSVP Code", "Family", "Name on Invitation", "Invitation Address",
            "First Name", "Last Name", "Phone Number", "Email",
            "Lebanon Invited", "Lebanon RSVP", "Lebanon Table #",
            "Cleveland Invited", "Cleveland RSVP", "Cleveland Table #",
            "Dietary Restrictions", "Child Under 8", "Notes", "Follow-Up",
        ]
    )
    for r in rows:
        if not family_allowed(user, r["family"] or "Friends"):
            continue
        w.writerow(
            [
                r["inv_id"], r["rsvp_code"], r["family"], r["invitation_name"], r["inv_address"] or "",
                r["first_name"] or "", r["last_name"] or "", r["inv_phone"] or r["phone"] or "", r["inv_email"] or r["email"] or "",
                "Yes" if (r["inv_leb"] and r["lebanon_invited"]) else "No",
                r["lebanon_rsvp"] or "pending",
                r["lebanon_table"] or "",
                "Yes" if (r["inv_cle"] and r["cleveland_invited"]) else "No",
                r["cleveland_rsvp"] or "pending",
                r["cleveland_table"] or "",
                "Yes" if r["dietary_restrictions"] else "No",
                "Yes" if r["child_under_8"] else "No",
                r["guest_notes"] or r["inv_notes"] or "",
                r["follow_up"] or "",
            ]
        )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=wedding_guest_list_v3.csv"},
    )


def _truthy(val: object, default: bool = False) -> bool:
    s = str(val or "").strip().lower()
    if not s:
        return default
    return s in ("1", "true", "yes", "y", "x")


@app.post("/api/import.csv")
async def import_csv(file: UploadFile = File(...), user: dict = Depends(require_perm("can_edit_guests"))):
    raw = await file.read()
    try:
        text = raw.decode("utf-8-sig")
    except Exception:
        text = raw.decode("latin-1", errors="ignore")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV file is empty or missing header row")

    # Group rows into invitations
    grouped: list[tuple[str, list[dict]]] = []
    idx_map: dict[str, int] = {}
    for row in reader:
        norm = {str(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        inv_name = norm.get("name on invitation") or norm.get("invitation_name") or norm.get("invitation") or ""
        if not inv_name:
            continue
        code = (norm.get("rsvp code") or norm.get("rsvp_code") or "").upper()
        inv_id_str = norm.get("invitation id") or norm.get("invitation_id") or ""
        fam = norm.get("family") or "Friends"
        key = f"code:{code}" if code else (f"id:{inv_id_str}" if inv_id_str.isdigit() else f"name:{inv_name.lower()}|{fam.lower()}")
        if key not in idx_map:
            idx_map[key] = len(grouped)
            grouped.append((key, []))
        grouped[idx_map[key]][1].append(norm)

    if not grouped:
        raise HTTPException(status_code=400, detail="No valid rows found (requires 'Name on Invitation' column)")

    conn = get_db()
    cur = conn.cursor()
    now_iso = datetime.utcnow().isoformat()
    created_invs = 0
    updated_invs = 0
    synced_guests = 0

    for _, rows in grouped:
        first = rows[0]
        inv_name = first.get("name on invitation") or first.get("invitation_name") or first.get("invitation")
        fam = first.get("family") or "Friends"
        if not family_allowed(user, fam):
            continue
        addr = first.get("invitation address") or first.get("address") or ""
        inv_phone = first.get("phone number") or first.get("phone") or ""
        inv_email = first.get("email") or ""
        code = (first.get("rsvp code") or first.get("rsvp_code") or "").upper()
        inv_id_str = first.get("invitation id") or first.get("invitation_id") or ""

        any_leb = any(_truthy(r.get("lebanon invited"), True) for r in rows)
        any_cle = any(_truthy(r.get("cleveland invited"), False) for r in rows)

        existing = None
        if code:
            existing = cur.execute("SELECT * FROM invitations WHERE upper(rsvp_code) = ?", (code,)).fetchone()
        if not existing and inv_id_str.isdigit():
            existing = cur.execute("SELECT * FROM invitations WHERE id = ?", (int(inv_id_str),)).fetchone()
        if not existing:
            existing = cur.execute(
                "SELECT * FROM invitations WHERE lower(invitation_name) = lower(?) AND lower(family) = lower(?)",
                (inv_name, fam),
            ).fetchone()

        cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (fam,))

        if existing:
            inv_id = existing["id"]
            cur.execute(
                """
                UPDATE invitations
                SET invitation_name=?, family=?, address=?, phone=?, email=?, lebanon_invited=?, cleveland_invited=?
                WHERE id=?
                """,
                (
                    inv_name, fam, addr or existing["address"],
                    inv_phone or existing["phone"], inv_email or existing["email"],
                    1 if any_leb else 0, 1 if any_cle else 0, inv_id,
                ),
            )
            updated_invs += 1
        else:
            new_code = code if (code and not cur.execute("SELECT 1 FROM invitations WHERE rsvp_code = ?", (code,)).fetchone()) else generate_rsvp_code(conn)
            cur.execute(
                """
                INSERT INTO invitations (
                    invitation_name, family, address, phone, email, to_confirm, notes, rsvp_code,
                    lebanon_invited, cleveland_invited, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?)
                """,
                (inv_name, fam, addr, inv_phone, inv_email, new_code, 1 if any_leb else 0, 1 if any_cle else 0, now_iso),
            )
            inv_id = cur.lastrowid
            created_invs += 1

        existing_guests = cur.execute(
            "SELECT * FROM guests WHERE invitation_id = ? ORDER BY sort_order ASC, id ASC", (inv_id,)
        ).fetchall()

        for idx, r in enumerate(rows):
            fn = r.get("first name") or r.get("first_name") or ""
            ln = r.get("last name") or r.get("last_name") or ""
            if not fn and not ln:
                fn, ln = build_placeholder_name(inv_name, fam, idx + 1)
            phone = r.get("phone number") or r.get("phone") or ""
            email = r.get("email") or ""
            leb_inv = 1 if _truthy(r.get("lebanon invited"), True) else 0
            leb_rsvp = (r.get("lebanon rsvp") or "pending").lower()
            if leb_rsvp not in VALID_RSVP:
                leb_rsvp = "pending"
            leb_tbl = r.get("lebanon table #") or r.get("table #") or ""
            cle_inv = 1 if _truthy(r.get("cleveland invited"), False) else 0
            cle_rsvp = (r.get("cleveland rsvp") or "pending").lower()
            if cle_rsvp not in VALID_RSVP:
                cle_rsvp = "pending"
            cle_tbl = r.get("cleveland table #") or ""
            diet = 1 if _truthy(r.get("dietary restrictions"), False) else 0
            child = 1 if _truthy(r.get("child under 8"), False) else 0
            notes = r.get("notes") or ""
            fu = r.get("follow-up") or r.get("follow_up") or ""

            if idx < len(existing_guests):
                gid = existing_guests[idx]["id"]
                cur.execute(
                    """
                    UPDATE guests
                    SET first_name=?, last_name=?, phone=?, email=?, notes=?, follow_up=?, needs_followup=?,
                        dietary_restrictions=?, child_under_8=?, table_number=?,
                        lebanon_invited=?, lebanon_rsvp=?, lebanon_table=?,
                        cleveland_invited=?, cleveland_rsvp=?, cleveland_table=?
                    WHERE id=?
                    """,
                    (
                        fn, ln, phone, email, notes, fu, 1 if fu else 0,
                        diet, child, leb_tbl,
                        leb_inv, leb_rsvp, leb_tbl,
                        cle_inv, cle_rsvp, cle_tbl,
                        gid,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO guests (
                        invitation_id, first_name, last_name, phone, address, email, notes,
                        follow_up, needs_followup, dietary_restrictions, child_under_8, table_number,
                        lebanon_invited, lebanon_rsvp, lebanon_table,
                        cleveland_invited, cleveland_rsvp, cleveland_table,
                        sort_order, created_at
                    ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inv_id, fn, ln, phone, email, notes, fu, 1 if fu else 0,
                        diet, child, leb_tbl,
                        leb_inv, leb_rsvp, leb_tbl,
                        cle_inv, cle_rsvp, cle_tbl,
                        idx + 1, now_iso,
                    ),
                )
            synced_guests += 1

    log_change(
        conn,
        user["display_name"],
        "import",
        "csv",
        "bulk",
        f"Imported CSV: {updated_invs} updated, {created_invs} created ({synced_guests} guests synced)",
    )
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "updated_invitations": updated_invs,
        "created_invitations": created_invs,
        "synced_guests": synced_guests,
    }
