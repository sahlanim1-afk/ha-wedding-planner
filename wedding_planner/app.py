import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "wedding.db"
OPTIONS_PATH = DATA_DIR / "options.json"
SECRET_PATH = DATA_DIR / ".session_secret"
STATIC_DIR = Path(__file__).parent / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_FAMILIES = ["El Dib", "Abed El Ahad", "Sahlani", "Friends", "Colleagues"]

if SECRET_PATH.exists():
    SESSION_SECRET = SECRET_PATH.read_text(encoding="utf-8").strip()
else:
    SESSION_SECRET = secrets.token_hex(32)
    SECRET_PATH.write_text(SESSION_SECRET, encoding="utf-8")

app = FastAPI(title="Wedding Guest List")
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


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS families (
            name TEXT PRIMARY KEY
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS invitations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invitation_name TEXT NOT NULL,
            family TEXT NOT NULL DEFAULT 'Friends',
            address TEXT NOT NULL DEFAULT '',
            to_confirm INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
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

    # Safe migrations from v1.0.0
    ensure_column(conn, "invitations", "address", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "guests", "dietary_restrictions", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "guests", "child_under_8", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "guests", "table_number", "TEXT NOT NULL DEFAULT ''")

    # Migrate 'Other' -> 'Friends'
    cur.execute("UPDATE invitations SET family = 'Friends' WHERE family = 'Other' OR family = ''")
    cur.execute("DELETE FROM families WHERE name = 'Other'")

    for fam in DEFAULT_FAMILIES:
        cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (fam,))
    for r in cur.execute("SELECT DISTINCT family FROM invitations WHERE family != ''").fetchall():
        cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (r["family"],))

    conn.commit()
    conn.close()


init_db()


def load_users() -> list[dict]:
    if OPTIONS_PATH.exists():
        try:
            opts = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            users = opts.get("users") or []
            if isinstance(users, list):
                return users
        except Exception:
            pass
    return []


def sign_session(username: str, role: str) -> str:
    payload = f"{username}|{role}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def verify_session(token: Optional[str]) -> Optional[dict]:
    if not token or token.count("|") != 2:
        return None
    username, role, sig = token.split("|", 2)
    expected = hmac.new(SESSION_SECRET.encode(), f"{username}|{role}".encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected):
        return {"username": username, "role": role, "via": "login"}
    return None


def is_ingress_request(request: Request) -> bool:
    if request.headers.get("X-Ingress-Path"):
        return True
    client_host = request.client.host if request.client else ""
    return client_host == "172.30.32.2"


def get_current_user(request: Request, wed_session: Optional[str] = Cookie(default=None)) -> dict:
    # Home Assistant Ingress requests are already authenticated by HA
    if is_ingress_request(request):
        ha_user = (
            request.headers.get("X-Remote-User-Display-Name")
            or request.headers.get("X-Remote-User-Name")
            or request.headers.get("X-Ingress-User")
            or "Micho (HA)"
        ).strip()
        return {"username": ha_user, "role": "admin", "via": "ingress"}

    # Standalone / remote requests require login cookie when users are configured
    sess = verify_session(wed_session)
    if sess:
        return sess

    if not load_users():
        return {"username": "Local", "role": "admin", "via": "local"}

    raise HTTPException(status_code=401, detail="Authentication required")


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
        (datetime.now().isoformat(timespec="seconds"), username, action, entity_type, str(entity_id), summary, details),
    )


def split_first_last(full_name: str, family: str = "") -> tuple[str, str]:
    clean = " ".join(full_name.strip().split())
    if not clean:
        return "", ""
    if family and family not in ("Other", "Friends", "Colleagues") and clean.lower().endswith(" " + family.lower()):
        first = clean[: -(len(family) + 1)].strip()
        return first, family
    parts = clean.split(" ", 1)
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1]


def build_placeholder_name(invitation_name: str, family: str, index: int) -> tuple[str, str]:
    first, last = split_first_last(invitation_name, family)
    if index == 1:
        return first, last
    if last:
        return first, f"{last} {index}"
    return f"{first} {index}", ""


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))


@app.get("/manifest.json")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/api/auth/me")
async def auth_me(request: Request, wed_session: Optional[str] = Cookie(default=None)):
    try:
        user = get_current_user(request, wed_session)
        return {"authenticated": True, "user": user}
    except HTTPException:
        return {"authenticated": False, "user": None}


@app.post("/api/auth/login")
async def auth_login(payload: dict, response: Response):
    uname = str(payload.get("username", "")).strip()
    pw = str(payload.get("password", ""))
    for u in load_users():
        if str(u.get("username", "")).strip().lower() == uname.lower() and hmac.compare_digest(str(u.get("password", "")), pw):
            role = str(u.get("role") or "editor")
            real_name = str(u.get("username", "")).strip()
            token = sign_session(real_name, role)
            response.set_cookie(
                key="wed_session",
                value=token,
                httponly=True,
                samesite="lax",
                max_age=60 * 60 * 24 * 30,
            )
            return {"ok": True, "user": {"username": real_name, "role": role, "via": "login"}}
    raise HTTPException(status_code=401, detail="Invalid username or password")


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie("wed_session")
    return {"ok": True}


@app.get("/api/families")
async def list_families(user: dict = Depends(get_current_user)):
    conn = get_db()
    rows = [r["name"] for r in conn.execute("SELECT name FROM families ORDER BY name ASC").fetchall()]
    conn.close()
    return {"families": rows}


@app.post("/api/families")
async def add_family(payload: dict, user: dict = Depends(get_current_user)):
    name = str(payload.get("name", "")).strip()
    if not name or len(name) > 50:
        raise HTTPException(status_code=400, detail="Family/group name must be 1–50 characters")
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (name,))
    log_change(conn, user["username"], "create", "family", name, f"Added family/group '{name}'")
    conn.commit()
    conn.close()
    return {"ok": True, "name": name}


@app.get("/api/invitations")
async def list_invitations(
    family: Optional[str] = None,
    followup_only: Optional[bool] = False,
    q: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    conn = get_db()
    inv_rows = conn.execute("SELECT * FROM invitations ORDER BY id ASC").fetchall()
    guest_rows = conn.execute("SELECT * FROM guests ORDER BY invitation_id ASC, sort_order ASC, id ASC").fetchall()
    fam_rows = [r["name"] for r in conn.execute("SELECT name FROM families ORDER BY name ASC").fetchall()]
    conn.close()

    guests_by_inv: dict[int, list[dict]] = {}
    total_children = 0
    total_dietary = 0
    for g in guest_rows:
        gd = dict(g)
        gd["has_followup"] = bool(gd["follow_up"].strip())
        if gd.get("child_under_8"):
            total_children += 1
        if gd.get("dietary_restrictions"):
            total_dietary += 1
        guests_by_inv.setdefault(gd["invitation_id"], []).append(gd)

    total_invitations = len(inv_rows)
    total_guests = len(guest_rows)
    followup_inv_count = 0
    family_totals: dict[str, dict] = {f: {"family": f, "invitations": 0, "guests": 0} for f in fam_rows}

    full_list = []
    for r in inv_rows:
        inv = dict(r)
        g_list = guests_by_inv.get(inv["id"], [])
        inv["guests"] = g_list
        inv["guest_count"] = len(g_list)
        has_fu = bool(inv["to_confirm"]) or any(g["has_followup"] for g in g_list)
        inv["has_followup"] = has_fu
        if has_fu:
            followup_inv_count += 1

        fam = inv["family"] or "Friends"
        ft = family_totals.setdefault(fam, {"family": fam, "invitations": 0, "guests": 0})
        ft["invitations"] += 1
        ft["guests"] += len(g_list)
        full_list.append(inv)

    filtered = []
    ql = (q or "").strip().lower()
    for inv in full_list:
        if family and inv["family"] != family:
            continue
        if followup_only and not inv["has_followup"]:
            continue
        if ql:
            hay = " ".join(
                [
                    inv["invitation_name"],
                    inv["family"],
                    inv["address"],
                    inv["notes"],
                    *[
                        f"{g['first_name']} {g['last_name']} {g['phone']} {g['email']} {g['notes']} {g['follow_up']} {g['table_number']}"
                        for g in inv["guests"]
                    ],
                ]
            ).lower()
            if ql not in hay:
                continue
        filtered.append(inv)

    return {
        "invitations": filtered,
        "summary": {
            "total_invitations": total_invitations,
            "total_guests": total_guests,
            "total_children": total_children,
            "total_dietary": total_dietary,
            "filtered_invitations": len(filtered),
            "filtered_guests": sum(i["guest_count"] for i in filtered),
            "followup_count": followup_inv_count,
            "families": sorted(family_totals.keys()),
            "by_family": sorted(family_totals.values(), key=lambda x: (-x["guests"], x["family"])),
        },
        "user": user,
    }


@app.post("/api/invitations")
async def create_invitation(payload: dict, user: dict = Depends(get_current_user)):
    inv_name = str(payload.get("invitation_name", "")).strip()
    if not inv_name:
        raise HTTPException(status_code=400, detail="Name on Invitation is required")
    family = str(payload.get("family") or "Friends").strip()
    address = str(payload.get("address") or "").strip()
    to_confirm = 1 if payload.get("to_confirm") else 0
    notes = str(payload.get("notes") or "").strip()
    initial_guests = max(1, min(100, int(payload.get("initial_guests") or 1)))
    now_iso = datetime.utcnow().isoformat()

    conn = get_db()
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (family,))
    cur.execute(
        "INSERT INTO invitations (invitation_name, family, address, to_confirm, notes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (inv_name, family, address, to_confirm, notes, now_iso),
    )
    inv_id = cur.lastrowid

    for idx in range(1, initial_guests + 1):
        fn, ln = build_placeholder_name(inv_name, family, idx)
        fu_text = "Confirm guest count" if (idx == 1 and to_confirm) else ""
        cur.execute(
            """
            INSERT INTO guests (
                invitation_id, first_name, last_name, phone, address, email, notes,
                follow_up, needs_followup, dietary_restrictions, child_under_8, table_number, sort_order, created_at
            ) VALUES (?, ?, ?, '', '', '', ?, ?, ?, 0, 0, '', ?, ?)
            """,
            (inv_id, fn, ln, notes if idx == 1 else "", fu_text, 1 if fu_text else 0, idx, now_iso),
        )

    log_change(conn, user["username"], "create", "invitation", inv_id, f"Added invitation '{inv_name}' ({family}, {initial_guests} guests)")
    conn.commit()
    conn.close()
    return {"ok": True, "id": inv_id}


@app.put("/api/invitations/{inv_id}")
async def update_invitation(inv_id: int, payload: dict, user: dict = Depends(get_current_user)):
    conn = get_db()
    row = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found")

    old = dict(row)
    new_name = str(payload.get("invitation_name", old["invitation_name"])).strip()
    new_fam = str(payload.get("family", old["family"])).strip() or "Friends"
    new_addr = str(payload.get("address", old["address"]) or "").strip()
    new_conf = 1 if payload.get("to_confirm", old["to_confirm"]) else 0
    new_notes = str(payload.get("notes", old["notes"]) or "").strip()

    conn.execute("INSERT OR IGNORE INTO families (name) VALUES (?)", (new_fam,))
    conn.execute(
        "UPDATE invitations SET invitation_name=?, family=?, address=?, to_confirm=?, notes=? WHERE id=?",
        (new_name, new_fam, new_addr, new_conf, new_notes, inv_id),
    )

    diffs = []
    for k, o, n in [
        ("invitation_name", old["invitation_name"], new_name),
        ("family", old["family"], new_fam),
        ("address", old["address"], new_addr),
        ("to_confirm", old["to_confirm"], new_conf),
        ("notes", old["notes"], new_notes),
    ]:
        if o != n:
            diffs.append(f"{k}: '{o}' -> '{n}'")
    if diffs:
        log_change(conn, user["username"], "update", "invitation", inv_id, f"Updated invitation '{new_name}'", "; ".join(diffs))

    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/invitations/{inv_id}")
async def delete_invitation(inv_id: int, user: dict = Depends(get_current_user)):
    conn = get_db()
    row = conn.execute("SELECT invitation_name, family FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if row:
        log_change(conn, user["username"], "delete", "invitation", inv_id, f"Deleted invitation '{row['invitation_name']}' ({row['family']})")
    conn.execute("DELETE FROM invitations WHERE id = ?", (inv_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/invitations/{inv_id}/guests")
async def add_guest(inv_id: int, payload: dict, user: dict = Depends(get_current_user)):
    conn = get_db()
    inv = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found")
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
            follow_up, needs_followup, dietary_restrictions, child_under_8, table_number, sort_order, created_at
        ) VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inv_id,
            fn,
            ln,
            str(payload.get("phone") or "").strip(),
            str(payload.get("email") or "").strip(),
            str(payload.get("notes") or "").strip(),
            fu,
            1 if fu else 0,
            1 if payload.get("dietary_restrictions") else 0,
            1 if payload.get("child_under_8") else 0,
            str(payload.get("table_number") or "").strip(),
            next_idx,
            now_iso,
        ),
    )
    gid = cur.lastrowid
    disp = f"{fn} {ln}".strip()
    log_change(conn, user["username"], "create", "guest", gid, f"Added guest '{disp}' under '{inv['invitation_name']}'")
    conn.commit()
    row = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (gid,)).fetchone())
    conn.close()
    return {"guest": row}


@app.put("/api/guests/{guest_id}")
async def update_guest(guest_id: int, payload: dict, user: dict = Depends(get_current_user)):
    conn = get_db()
    row = conn.execute(
        "SELECT g.*, i.invitation_name FROM guests g JOIN invitations i ON i.id = g.invitation_id WHERE g.id = ?",
        (guest_id,),
    ).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Guest not found")

    old = dict(row)
    new_fn = str(payload.get("first_name", old["first_name"]) or "").strip()
    new_ln = str(payload.get("last_name", old["last_name"]) or "").strip()
    new_phone = str(payload.get("phone", old["phone"]) or "").strip()
    new_email = str(payload.get("email", old["email"]) or "").strip()
    new_notes = str(payload.get("notes", old["notes"]) or "").strip()
    new_fu = str(payload.get("follow_up", old["follow_up"]) or "").strip()
    new_needs_fu = 1 if new_fu else 0
    new_diet = 1 if payload.get("dietary_restrictions", old["dietary_restrictions"]) else 0
    new_child = 1 if payload.get("child_under_8", old["child_under_8"]) else 0
    new_table = str(payload.get("table_number", old["table_number"]) or "").strip()

    conn.execute(
        """
        UPDATE guests
        SET first_name=?, last_name=?, phone=?, email=?, notes=?, follow_up=?, needs_followup=?,
            dietary_restrictions=?, child_under_8=?, table_number=?
        WHERE id=?
        """,
        (new_fn, new_ln, new_phone, new_email, new_notes, new_fu, new_needs_fu, new_diet, new_child, new_table, guest_id),
    )

    diffs = []
    for k, o, n in [
        ("first_name", old["first_name"], new_fn),
        ("last_name", old["last_name"], new_ln),
        ("phone", old["phone"], new_phone),
        ("email", old["email"], new_email),
        ("notes", old["notes"], new_notes),
        ("follow_up", old["follow_up"], new_fu),
        ("dietary_restrictions", old["dietary_restrictions"], new_diet),
        ("child_under_8", old["child_under_8"], new_child),
        ("table_number", old["table_number"], new_table),
    ]:
        if o != n:
            diffs.append(f"{k}: '{o}' -> '{n}'")
    if diffs:
        disp = f"{new_fn} {new_ln}".strip() or f"Guest #{guest_id}"
        log_change(conn, user["username"], "update", "guest", guest_id, f"Updated '{disp}' ({old['invitation_name']})", "; ".join(diffs))

    conn.commit()
    updated = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone())
    conn.close()
    return {"guest": updated}


@app.delete("/api/guests/{guest_id}")
async def delete_guest(guest_id: int, user: dict = Depends(get_current_user)):
    conn = get_db()
    row = conn.execute(
        "SELECT g.first_name, g.last_name, i.invitation_name FROM guests g JOIN invitations i ON i.id = g.invitation_id WHERE g.id = ?",
        (guest_id,),
    ).fetchone()
    if row:
        disp = f"{row['first_name']} {row['last_name']}".strip()
        log_change(conn, user["username"], "delete", "guest", guest_id, f"Removed guest '{disp}' from '{row['invitation_name']}'")
    conn.execute("DELETE FROM guests WHERE id = ?", (guest_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.get("/api/audit")
async def get_audit_log(limit: int = 200, user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    conn = get_db()
    rows = [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (min(limit, 1000),)).fetchall()]
    conn.close()
    pub_file = DATA_DIR / "public_url.txt"
    public_url = pub_file.read_text(encoding="utf-8").strip() if pub_file.exists() else ""
    return {"logs": rows, "public_url": public_url}


@app.get("/api/export.csv")
async def export_csv(user: dict = Depends(get_current_user)):
    conn = get_db()
    rows = conn.execute(
        """
        SELECT i.id AS inv_id, i.family, i.invitation_name, i.address AS inv_address, i.notes AS inv_notes,
               g.first_name, g.last_name, g.phone, g.email, g.table_number,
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
            "Invitation ID", "Family", "Name on Invitation", "Invitation Address",
            "First Name", "Last Name", "Phone Number", "Email", "Table #",
            "Dietary Restrictions", "Child Under 8", "Notes", "Follow-Up",
        ]
    )
    for r in rows:
        w.writerow(
            [
                r["inv_id"], r["family"], r["invitation_name"], r["inv_address"] or "",
                r["first_name"] or "", r["last_name"] or "",
                r["phone"] or "", r["email"] or "", r["table_number"] or "",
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
        headers={"Content-Disposition": "attachment; filename=wedding_guest_list.csv"},
    )
