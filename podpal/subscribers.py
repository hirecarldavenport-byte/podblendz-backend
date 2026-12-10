"""
Today's Pour subscribers, sign-up admin, and community events.

Routes
  POST /subscribers                     sign up (or update topics) from the site's card and DNA quiz
  GET  /subscribers/unsubscribe?token=  one-click unsubscribe link for the email footer
  GET  /admin/users                     everyone who signed in with Google + email-only subscribers
                                        (needs header X-Admin-Key matching the ADMIN_KEY env var)
  POST /community/events                engagement events the site sends (tags, episode clicks, ...)

Tables are created on first use with plain SQL, so this works on Neon Postgres
and on SQLite without touching the existing models.
"""
import hmac
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from podpal.db.session import SessionLocal

router = APIRouter()

BOARDS = {"Brain Health", "AI", "Business", "Finance", "Startups", "Science", "Media", "Relationships"}
DNA_TYPES = {"researcher", "debater", "storyteller", "builder"}
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
SITE = "https://www.podblendz.com"


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def now():
    return datetime.now(timezone.utc).isoformat()


def clip(v, n):
    return None if v is None else str(v)[:n]


_ready = set()


def ensure_tables(db: Session):
    if "tables" in _ready:
        return
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS pour_subscribers (
            email              TEXT PRIMARY KEY,
            topics             TEXT,
            dna_type           TEXT,
            source             TEXT,
            page               TEXT,
            blend_id           TEXT,
            consent_text       TEXT,
            consent_at         TEXT,
            status             TEXT,
            unsubscribe_token  TEXT,
            created_at         TEXT,
            updated_at         TEXT
        )"""))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS community_events (
            id          TEXT PRIMARY KEY,
            type        TEXT,
            blend_id    TEXT,
            page        TEXT,
            data        TEXT,
            created_at  TEXT
        )"""))
    db.commit()
    _ready.add("tables")


# -------------------------------------------------
# SIGN UP
# -------------------------------------------------
@router.post("/subscribers")
async def subscribe(request: Request, db: Session = Depends(get_db)):
    try:
        p = json.loads((await request.body())[:8000] or b"{}")
    except ValueError:
        raise HTTPException(400, "Invalid JSON")

    email = str(p.get("email") or "").strip().lower()
    if not EMAIL_RE.match(email) or len(email) > 254:
        raise HTTPException(400, "Invalid email")
    topics = [t for t in (p.get("topics") or []) if t in BOARDS][:8]
    dna = p.get("dna_type") if p.get("dna_type") in DNA_TYPES else None

    ensure_tables(db)
    row = db.execute(text("SELECT topics, dna_type, unsubscribe_token, created_at FROM pour_subscribers WHERE email = :e"),
                     {"e": email}).fetchone()
    t = now()
    if row:
        old = json.loads(row[0] or "[]")
        # a quiz retake replaces topics; other sign-ups add to them
        merged = topics if p.get("source") == "quiz-update" and topics else list(dict.fromkeys(old + topics))
        db.execute(text("""
            UPDATE pour_subscribers
               SET topics = :topics, dna_type = :dna, source = :source, page = :page, blend_id = :blend,
                   consent_text = :ct, consent_at = :ca, status = 'active', updated_at = :t
             WHERE email = :e"""),
            {"topics": json.dumps(merged), "dna": dna or row[1], "source": clip(p.get("source"), 40),
             "page": clip(p.get("page"), 200), "blend": clip(p.get("blend_id"), 64),
             "ct": clip(p.get("consent_text"), 300), "ca": clip(p.get("consent_at"), 40), "t": t, "e": email})
        created = False
    else:
        db.execute(text("""
            INSERT INTO pour_subscribers
                (email, topics, dna_type, source, page, blend_id, consent_text, consent_at,
                 status, unsubscribe_token, created_at, updated_at)
            VALUES (:e, :topics, :dna, :source, :page, :blend, :ct, :ca, 'active', :tok, :t, :t)"""),
            {"e": email, "topics": json.dumps(topics), "dna": dna, "source": clip(p.get("source"), 40),
             "page": clip(p.get("page"), 200), "blend": clip(p.get("blend_id"), 64),
             "ct": clip(p.get("consent_text"), 300), "ca": clip(p.get("consent_at"), 40),
             "tok": secrets.token_urlsafe(18), "t": t})
        created = True
    db.commit()
    print(f"✅ POUR SIGNUP: {email} {topics} via {p.get('source')} ({'new' if created else 'updated'})")
    return {"ok": True, "new": created}


# -------------------------------------------------
# UNSUBSCRIBE (link for the email footer:
#   https://podblendz-backend.onrender.com/subscribers/unsubscribe?token=<their token>)
# -------------------------------------------------
@router.get("/subscribers/unsubscribe", response_class=HTMLResponse)
def unsubscribe(token: str = "", db: Session = Depends(get_db)):
    ensure_tables(db)
    done = False
    if token:
        res = db.execute(text("UPDATE pour_subscribers SET status = 'unsubscribed', updated_at = :t WHERE unsubscribe_token = :tok"),
                         {"t": now(), "tok": token})
        db.commit()
        done = (res.rowcount or 0) > 0
    msg = ("You're unsubscribed from Today's Pour. No more morning emails. "
           "The Coffee House is still open whenever you want a cup.") if done else \
          "That unsubscribe link didn't work. Reply to any Today's Pour email and we'll take you off by hand."
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Today's Pour · PodBlendz</title></head>
<body style="margin:0;background:#120e0b;color:#f3ead8;font-family:-apple-system,Segoe UI,Roboto,sans-serif">
<div style="max-width:520px;margin:12vh auto;padding:0 22px">
<p style="color:#ff8a3d;font-weight:700;letter-spacing:.14em;font-size:.78rem;text-transform:uppercase">Today's Pour</p>
<h1 style="font-family:Georgia,serif;font-size:2rem;margin:8px 0 12px">{'See you around.' if done else 'Hmm.'}</h1>
<p style="color:rgba(243,234,216,.75);line-height:1.6">{msg}</p>
<p><a href="{SITE}/community-feed.html" style="color:#ff8a3d">Back to the Coffee House</a></p></div></body></html>"""


# -------------------------------------------------
# ADMIN: who signed up
# -------------------------------------------------
def require_admin(x_admin_key: str = Header(default="")):
    key = os.getenv("ADMIN_KEY", "")
    if not key:
        raise HTTPException(503, "ADMIN_KEY is not set on the server")
    if not hmac.compare_digest(x_admin_key, key):
        raise HTTPException(401, "Wrong admin key")


def find_users_table(db: Session):
    insp = inspect(db.get_bind())
    names = insp.get_table_names()
    ordered = (["users"] if "users" in names else []) + [n for n in names if "user" in n.lower() and n != "users"]
    for n in ordered:
        cols = {c["name"] for c in insp.get_columns(n)}
        if "email" in cols:
            return n, cols
    return None, set()


@router.get("/admin/users", dependencies=[Depends(require_admin)])
def admin_users(db: Session = Depends(get_db)):
    ensure_tables(db)
    subs = {r[0]: r for r in db.execute(text(
        "SELECT email, topics, dna_type, status, created_at, source FROM pour_subscribers")).fetchall()}

    out, seen = [], set()
    table, cols = find_users_table(db)
    if table:
        want = [c for c in ("display_name", "email", "photo_url", "blendz_id", "created_at", "last_login", "updated_at") if c in cols]
        for r in db.execute(text(f'SELECT {", ".join(want)} FROM "{table}"')).mappings():
            u = dict(r)
            em = (u.get("email") or "").lower()
            s = subs.get(em)
            u = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in u.items()}
            u["kind"] = "google"
            u["todays_pour"] = bool(s and s[3] == "active") if subs else None
            if s:
                u["topics"] = json.loads(s[1] or "[]"); u["dna_type"] = s[2]
            out.append(u); seen.add(em)

    for em, s in subs.items():            # email-only sign-ups (card or quiz, no Google)
        if em in seen:
            continue
        out.append({"display_name": "", "email": em, "created_at": s[4], "kind": "email", "source": s[5],
                    "todays_pour": s[3] == "active", "topics": json.loads(s[1] or "[]"), "dna_type": s[2]})
    return out


# -------------------------------------------------
# COMMUNITY EVENTS (sent with navigator.sendBeacon as text/plain)
# -------------------------------------------------
@router.post("/community/events")
async def community_events(request: Request, db: Session = Depends(get_db)):
    try:
        ev = json.loads((await request.body())[:4000] or b"{}")
    except ValueError:
        return {"ok": False}
    ensure_tables(db)
    db.execute(text("INSERT INTO community_events (id, type, blend_id, page, data, created_at) VALUES (:id, :type, :blend, :page, :data, :t)"),
               {"id": uuid.uuid4().hex, "type": clip(ev.get("type"), 40), "blend": clip(ev.get("blend_id"), 64),
                "page": clip(ev.get("page"), 40), "data": json.dumps(ev)[:3800], "t": now()})
    db.commit()
    return {"ok": True}
