import csv
import io
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "wedding.db"
STATIC_DIR = Path(__file__).parent / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Wedding Guest List")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS invitations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            invitation_name TEXT NOT NULL,
            family TEXT NOT NULL DEFAULT 'Other',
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
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (invitation_id) REFERENCES invitations(id) ON DELETE CASCADE
        )
        """
    )
    conn.commit()
    conn.close()


init_db()


def split_first_last(full_name: str, family: str = "") -> tuple[str, str]:
    clean = " ".join(full_name.strip().split())
    if not clean:
        return "", ""
    if family and family != "Other" and clean.lower().endswith(" " + family.lower()):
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


@app.get("/api/invitations")
async def list_invitations(
    family: Optional[str] = None,
    followup_only: Optional[bool] = False,
    q: Optional[str] = None,
):
    conn = get_db()
    inv_rows = conn.execute("SELECT * FROM invitations ORDER BY id ASC").fetchall()
    guest_rows = conn.execute("SELECT * FROM guests ORDER BY invitation_id ASC, sort_order ASC, id ASC").fetchall()
    conn.close()

    guests_by_inv: dict[int, list[dict]] = {}
    for g in guest_rows:
        guests_by_inv.setdefault(g["invitation_id"], []).append(dict(g))

    all_families = sorted({r["family"] for r in inv_rows if r["family"]})
    total_invitations = len(inv_rows)
    total_guests = len(guest_rows)
    followup_inv_count = 0
    family_totals: dict[str, dict] = {}

    full_list = []
    for r in inv_rows:
        inv = dict(r)
        g_list = guests_by_inv.get(inv["id"], [])
        inv["guests"] = g_list
        inv["guest_count"] = len(g_list)
        has_fu = bool(inv["to_confirm"]) or any(bool(g["needs_followup"]) or bool(g["follow_up"].strip()) for g in g_list)
        inv["has_followup"] = has_fu
        if has_fu:
            followup_inv_count += 1

        fam = inv["family"] or "Other"
        ft = family_totals.setdefault(fam, {"family": fam, "invitations": 0, "guests": 0})
        ft["invitations"] += 1
        ft["guests"] += len(g_list)
        full_list.append(inv)

    # Apply filters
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
                    inv["notes"],
                    *[
                        f"{g['first_name']} {g['last_name']} {g['phone']} {g['email']} {g['address']} {g['notes']} {g['follow_up']}"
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
            "filtered_invitations": len(filtered),
            "filtered_guests": sum(i["guest_count"] for i in filtered),
            "followup_count": followup_inv_count,
            "families": all_families,
            "by_family": sorted(family_totals.values(), key=lambda x: -x["guests"]),
        },
    }


@app.post("/api/invitations")
async def create_invitation(payload: dict):
    inv_name = str(payload.get("invitation_name", "")).strip()
    if not inv_name:
        raise HTTPException(status_code=400, detail="Name on Invitation is required")
    family = str(payload.get("family") or "Other").strip()
    to_confirm = 1 if payload.get("to_confirm") else 0
    notes = str(payload.get("notes") or "").strip()
    initial_guests = max(1, min(100, int(payload.get("initial_guests") or 1)))
    now_iso = datetime.utcnow().isoformat()

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO invitations (invitation_name, family, to_confirm, notes, created_at) VALUES (?, ?, ?, ?, ?)",
        (inv_name, family, to_confirm, notes, now_iso),
    )
    inv_id = cur.lastrowid

    for idx in range(1, initial_guests + 1):
        fn, ln = build_placeholder_name(inv_name, family, idx)
        fu_text = "Confirm guest count" if (idx == 1 and to_confirm) else ""
        cur.execute(
            """
            INSERT INTO guests (invitation_id, first_name, last_name, phone, address, email, notes, follow_up, needs_followup, sort_order, created_at)
            VALUES (?, ?, ?, '', '', '', ?, ?, ?, ?, ?)
            """,
            (inv_id, fn, ln, notes if idx == 1 else "", fu_text, to_confirm if idx == 1 else 0, idx, now_iso),
        )

    conn.commit()
    conn.close()
    return {"ok": True, "id": inv_id}


@app.put("/api/invitations/{inv_id}")
async def update_invitation(inv_id: int, payload: dict):
    conn = get_db()
    row = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Invitation not found")
    conn.execute(
        "UPDATE invitations SET invitation_name=?, family=?, to_confirm=?, notes=? WHERE id=?",
        (
            str(payload.get("invitation_name", row["invitation_name"])).strip(),
            str(payload.get("family", row["family"])).strip() or "Other",
            1 if payload.get("to_confirm", row["to_confirm"]) else 0,
            str(payload.get("notes", row["notes"]) or "").strip(),
            inv_id,
        ),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


@app.delete("/api/invitations/{inv_id}")
async def delete_invitation(inv_id: int):
    conn = get_db()
    conn.execute("DELETE FROM invitations WHERE id = ?", (inv_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/invitations/{inv_id}/guests")
async def add_guest(inv_id: int, payload: dict):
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

    now_iso = datetime.utcnow().isoformat()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO guests (invitation_id, first_name, last_name, phone, address, email, notes, follow_up, needs_followup, sort_order, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            inv_id,
            fn,
            ln,
            str(payload.get("phone") or "").strip(),
            str(payload.get("address") or "").strip(),
            str(payload.get("email") or "").strip(),
            str(payload.get("notes") or "").strip(),
            str(payload.get("follow_up") or "").strip(),
            1 if payload.get("needs_followup") else 0,
            next_idx,
            now_iso,
        ),
    )
    gid = cur.lastrowid
    conn.commit()
    row = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (gid,)).fetchone())
    conn.close()
    return {"guest": row}


@app.put("/api/guests/{guest_id}")
async def update_guest(guest_id: int, payload: dict):
    conn = get_db()
    row = conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Guest not found")
    conn.execute(
        """
        UPDATE guests
        SET first_name=?, last_name=?, phone=?, address=?, email=?, notes=?, follow_up=?, needs_followup=?
        WHERE id=?
        """,
        (
            str(payload.get("first_name", row["first_name"]) or "").strip(),
            str(payload.get("last_name", row["last_name"]) or "").strip(),
            str(payload.get("phone", row["phone"]) or "").strip(),
            str(payload.get("address", row["address"]) or "").strip(),
            str(payload.get("email", row["email"]) or "").strip(),
            str(payload.get("notes", row["notes"]) or "").strip(),
            str(payload.get("follow_up", row["follow_up"]) or "").strip(),
            1 if payload.get("needs_followup", row["needs_followup"]) else 0,
            guest_id,
        ),
    )
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM guests WHERE id = ?", (guest_id,)).fetchone())
    conn.close()
    return {"guest": updated}


@app.delete("/api/guests/{guest_id}")
async def delete_guest(guest_id: int):
    conn = get_db()
    conn.execute("DELETE FROM guests WHERE id = ?", (guest_id,))
    conn.commit()
    conn.close()
    return {"ok": True}


@app.post("/api/invitations/bulk-import")
async def bulk_import(payload: dict):
    items = payload.get("invitations", [])
    replace_all = bool(payload.get("replace_all", False))
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="invitations list required")

    conn = get_db()
    cur = conn.cursor()
    if replace_all:
        cur.execute("DELETE FROM guests")
        cur.execute("DELETE FROM invitations")

    now_iso = datetime.utcnow().isoformat()
    inv_added = 0
    guests_added = 0
    for item in items:
        inv_name = str(item.get("invitation_name", "")).strip()
        if not inv_name:
            continue
        family = str(item.get("family") or "Other").strip()
        raw_cnt = item.get("guests")
        to_confirm = 1 if item.get("to_confirm") else 0
        notes = str(item.get("notes") or "").strip()
        count = int(raw_cnt) if raw_cnt not in (None, "", 0) else 1
        fu_note = ""
        if to_confirm:
            fu_note = "Confirm guest count (?)" if raw_cnt in (None, "", 0) else "To confirm (?)"
        elif "unclear" in notes.lower():
            to_confirm = 1
            fu_note = notes

        cur.execute(
            "INSERT INTO invitations (invitation_name, family, to_confirm, notes, created_at) VALUES (?, ?, ?, ?, ?)",
            (inv_name, family, to_confirm, notes, now_iso),
        )
        inv_id = cur.lastrowid
        inv_added += 1

        for idx in range(1, count + 1):
            fn, ln = build_placeholder_name(inv_name, family, idx)
            cur.execute(
                """
                INSERT INTO guests (invitation_id, first_name, last_name, phone, address, email, notes, follow_up, needs_followup, sort_order, created_at)
                VALUES (?, ?, ?, '', '', '', ?, ?, ?, ?, ?)
                """,
                (
                    inv_id,
                    fn,
                    ln,
                    notes if idx == 1 else "",
                    fu_note if idx == 1 else "",
                    to_confirm if idx == 1 else 0,
                    idx,
                    now_iso,
                ),
            )
            guests_added += 1

    conn.commit()
    conn.close()
    return {"ok": True, "invitations_added": inv_added, "guests_added": guests_added}


@app.get("/api/export.csv")
async def export_csv():
    conn = get_db()
    rows = conn.execute(
        """
        SELECT i.id AS inv_id, i.family, i.invitation_name, i.to_confirm, i.notes AS inv_notes,
               g.first_name, g.last_name, g.phone, g.address, g.email, g.notes AS guest_notes,
               g.follow_up, g.needs_followup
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
            "Invitation ID", "Family", "Name on Invitation", "First Name", "Last Name",
            "Phone Number", "Address", "Email", "Notes", "Follow-Up", "Needs Follow-Up",
        ]
    )
    for r in rows:
        w.writerow(
            [
                r["inv_id"], r["family"], r["invitation_name"],
                r["first_name"] or "", r["last_name"] or "",
                r["phone"] or "", r["address"] or "", r["email"] or "",
                r["guest_notes"] or r["inv_notes"] or "",
                r["follow_up"] or "", "Yes" if r["needs_followup"] else "No",
            ]
        )
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=wedding_guest_list.csv"},
    )
