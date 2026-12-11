"""
Send a friend a cup: short links with a personal preview card.

POST /cups                  the site makes a cup: {blend_id, from, to, mode, note} -> {code, url}
GET  /c/{code}              the link people send. Text apps, iMessage, WhatsApp, Slack and
                            email read its preview tags ("Carl poured you a cup ☕"),
                            then the friend is sent on to the blend on podblendz.com
GET  /og/c/{code}.png       that preview image (1200x630, Coffee House colors)
GET  /cups/{code}           what the landing page shows: names and note (counts an open)
POST /cups/{code}/played    the friend pressed play
POST /cups/{code}/joined    the friend signed up for Today's Pour
GET  /admin/cups            who pours the most cups and how many friends came, sat and joined
                            (header X-Admin-Key)

The cup is sent from the reader's own phone or email; PodBlendz never emails the friend.
No email addresses are stored here. Opens are counted only when the page itself loads,
so link-preview robots don't inflate them.
"""
import html
import io
import json
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from PIL import Image, ImageDraw, ImageFilter
from sqlalchemy import text
from sqlalchemy.orm import Session

from podpal.share import _blend, _font, _wrap, BLEND_PAGE
from podpal.subscribers import get_db, require_admin

router = APIRouter()

MODES = {"like", "table"}
ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no look-alikes (l/1, o/0)
CREAM, ORANGE, ESPRESSO = (243, 234, 216), (255, 106, 0), (18, 14, 11)

_ready = set()
_img_cache = {}
_hits = defaultdict(deque)   # ip -> recent cup creation times


def now():
    return datetime.now(timezone.utc).isoformat()


def clean(v, n):
    v = " ".join(str(v or "").replace("<", "").replace(">", "").split())
    return v[:n]


def ensure_table(db: Session):
    if "cups" in _ready:
        return
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS cups (
            code        TEXT PRIMARY KEY,
            blend_id    TEXT,
            from_name   TEXT,
            to_name     TEXT,
            mode        TEXT,
            note        TEXT,
            opens       INTEGER DEFAULT 0,
            plays       INTEGER DEFAULT 0,
            joins       INTEGER DEFAULT 0,
            created_at  TEXT,
            opened_at   TEXT
        )"""))
    db.commit()
    _ready.add("cups")


def public_base(request: Request) -> str:
    base = os.environ.get("CUP_URL") or os.environ.get("PUBLIC_URL") or str(request.base_url)
    base = base.rstrip("/")
    if base.startswith("http://") and not any(h in base for h in ("localhost", "127.0.0.1", "testserver")):
        base = "https://" + base[len("http://"):]
    return base


def get_cup(db: Session, code: str):
    ensure_table(db)
    row = db.execute(text("""SELECT code, blend_id, from_name, to_name, mode, note
                             FROM cups WHERE code = :c"""), {"c": code[:16].lower()}).fetchone()
    if not row:
        return None
    return dict(zip(("code", "blend_id", "from", "to", "mode", "note"), row))


def first(name):
    return (name or "").split(" ")[0]


def headline(cup):
    who = cup["from"] or "A friend"
    return f"{who} saved you a seat ☕" if cup["mode"] == "table" else f"{who} poured you a cup ☕"


# -------------------------------------------------
# make a cup
# -------------------------------------------------
@router.post("/cups")
async def make_cup(request: Request, db: Session = Depends(get_db)):
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    q = _hits[ip]
    t = time.time()
    while q and t - q[0] > 3600:
        q.popleft()
    if len(q) >= 60:
        raise HTTPException(429, "That's a lot of cups. Try again in a little while.")
    q.append(t)

    try:
        p = await request.json()
    except Exception:
        raise HTTPException(400, "Bad request")
    blend_id = clean(p.get("blend_id"), 64)
    if not blend_id:
        raise HTTPException(400, "Missing blend")
    mode = p.get("mode") if p.get("mode") in MODES else "like"

    ensure_table(db)
    for _ in range(6):
        code = "".join(secrets.choice(ALPHABET) for _ in range(7))
        if not db.execute(text("SELECT 1 FROM cups WHERE code = :c"), {"c": code}).fetchone():
            break
    db.execute(text("""INSERT INTO cups (code, blend_id, from_name, to_name, mode, note, created_at)
                       VALUES (:c, :b, :f, :t, :m, :n, :at)"""),
               {"c": code, "b": blend_id, "f": clean(p.get("from"), 40), "t": clean(p.get("to"), 40),
                "m": mode, "n": clean(p.get("note"), 160), "at": now()})
    db.commit()
    return {"code": code, "url": f"{public_base(request)}/c/{code}"}


# -------------------------------------------------
# the link people send
# -------------------------------------------------
@router.get("/c/{code}", response_class=HTMLResponse)
def cup_page(code: str, request: Request, db: Session = Depends(get_db)):
    cup = get_cup(db, code)
    if not cup:
        return HTMLResponse(f'<meta http-equiv="refresh" content="0; url={BLEND_PAGE}">', status_code=404)
    info = _blend(cup["blend_id"]) or {"title": "A PodBlendz blend", "board": "", "shows": []}
    params = {"blend": cup["blend_id"], "cup": cup["mode"], "c": cup["code"]}
    if cup["from"]:
        params["from"] = cup["from"]
    if cup["to"]:
        params["to"] = cup["to"]
    target = BLEND_PAGE + "?" + urlencode(params)
    base = public_base(request)

    title = headline(cup)
    desc = (f"“{cup['note']}” " if cup["note"] else "") + f"{info['title']} · Listen free on PodBlendz."
    t, d, i, u, go = (html.escape(x, quote=True) for x in
                      (title, desc, f"{base}/og/c/{cup['code']}.png", f"{base}/c/{cup['code']}", target))
    js_target = json.dumps(target).replace("</", "<\\/")
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t} · PodBlendz</title>
<meta name="description" content="{d}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="PodBlendz · The Coffee House">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{d}">
<meta property="og:image" content="{i}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:url" content="{u}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{t}">
<meta name="twitter:description" content="{d}">
<meta name="twitter:image" content="{i}">
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="0; url={go}">
<style>body{{background:#120e0b;color:#f3ead8;font-family:system-ui,sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}}a{{color:#ff8a3d}}</style>
</head><body>
<p>☕ Pouring your cup… <a href="{go}">Tap here if it doesn't open</a></p>
<script>location.replace({js_target});</script>
</body></html>""", headers={"Cache-Control": "public, max-age=600"})


def render_cup_card(cup, title, board):
    W, H = 1200, 630
    img = Image.new("RGB", (W, H), ESPRESSO)
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    ImageDraw.Draw(glow).ellipse((760, -220, 1480, 520), fill=(130, 52, 0))
    img = Image.blend(img, glow.filter(ImageFilter.GaussianBlur(150)), 0.8)
    d = ImageDraw.Draw(img)

    # a cup with steam, right side
    cx, cy = 985, 330
    d.rounded_rectangle((cx - 120, cy - 40, cx + 100, cy + 130), 40, fill=(74, 42, 22), outline=(255, 138, 61), width=8)
    d.rectangle((cx - 112, cy - 40, cx + 92, cy - 10), fill=(74, 42, 22))
    d.line((cx - 120, cy - 40, cx + 100, cy - 40), fill=(255, 138, 61), width=8)
    d.arc((cx + 70, cy - 10, cx + 160, cy + 80), -90, 90, fill=(255, 138, 61), width=8)
    d.ellipse((cx - 170, cy + 140, cx + 160, cy + 170), outline=(255, 138, 61), width=6)
    for k, x in enumerate((cx - 60, cx - 10, cx + 40)):
        y0 = cy - 70 - (k % 2) * 14
        for j in range(3):
            d.arc((x - 18, y0 - 40 * j - 40, x + 18, y0 - 40 * j), 90 if j % 2 else 270, 270 if j % 2 else 90,
                  fill=(243, 234, 216), width=5)

    # brand
    d.text((64, 52), "PodBlendz", font=_font("Inter-ExtraBold.otf", 36), fill=CREAM)
    d.text((64 + d.textlength("PodBlendz", font=_font("Inter-ExtraBold.otf", 36)) + 16, 62),
           "THE COFFEE HOUSE", font=_font("Inter-Bold.otf", 20), fill=(168, 154, 133))

    # who sent it
    y = 136
    f = _font("Inter-Bold.otf", 34)
    who = (cup["from"] or "A friend")
    line = f"{who} saved you a seat" if cup["mode"] == "table" else f"{who} poured you a cup"
    while d.textlength(line, font=f) > 700 and len(line) > 12:
        line = line[:-2]
    d.text((64, y), line, font=f, fill=ORANGE)
    y += 62

    # the question
    for size in (56, 50, 44):
        f = _font("Inter-ExtraBold.otf", size)
        lines = _wrap(d, title, f, 700, 3)
        if not lines[-1].endswith("…"):
            break
    for ln in lines:
        d.text((64, y), ln, font=f, fill=CREAM)
        y += int(size * 1.18)

    # their note
    if cup["note"]:
        f = _font("Inter-Medium.otf", 28)
        nl = _wrap(d, f"“{cup['note']}”", f, 700, 2)
        y += 14
        for ln in nl:
            d.text((64, y), ln, font=f, fill=(214, 200, 180))
            y += 38

    f = _font("Inter-Bold.otf", 28)
    label = "▶  Pull up a chair at podblendz.com"
    tw = d.textlength(label, font=f)
    d.rounded_rectangle((64, 540, 64 + tw + 48, 594), 27, fill=ORANGE)
    d.text((88, 550), label, font=f, fill=(26, 14, 5))

    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


@router.get("/og/c/{code}.png")
def cup_image(code: str, db: Session = Depends(get_db)):
    code = code[:16].lower()
    hit = _img_cache.get(code)
    if hit:
        return Response(hit, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})
    cup = get_cup(db, code)
    if not cup:
        raise HTTPException(404, "No such cup")
    info = _blend(cup["blend_id"]) or {"title": "One question. Many voices.", "board": ""}
    png = render_cup_card(cup, info["title"], info["board"])
    if len(_img_cache) > 300:
        _img_cache.clear()
    _img_cache[code] = png
    return Response(png, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


# -------------------------------------------------
# the friend's visit
# -------------------------------------------------
@router.get("/cups/{code}")
def cup_info(code: str, db: Session = Depends(get_db)):
    cup = get_cup(db, code)
    if not cup:
        raise HTTPException(404, "No such cup")
    db.execute(text("UPDATE cups SET opens = COALESCE(opens, 0) + 1, opened_at = :t WHERE code = :c"),
               {"t": now(), "c": cup["code"]})
    db.commit()
    return {k: cup[k] for k in ("blend_id", "from", "to", "mode", "note")}


def bump(db, code, col):
    ensure_table(db)
    db.execute(text(f"UPDATE cups SET {col} = COALESCE({col}, 0) + 1 WHERE code = :c"), {"c": code[:16].lower()})
    db.commit()
    return {"ok": True}


@router.post("/cups/{code}/played")
def cup_played(code: str, db: Session = Depends(get_db)):
    return bump(db, code, "plays")


@router.post("/cups/{code}/joined")
def cup_joined(code: str, db: Session = Depends(get_db)):
    return bump(db, code, "joins")


# -------------------------------------------------
# admin: the best pourers
# -------------------------------------------------
@router.get("/admin/cups", dependencies=[Depends(require_admin)])
def admin_cups(db: Session = Depends(get_db)):
    ensure_table(db)
    rows = db.execute(text("""SELECT COALESCE(NULLIF(from_name, ''), '(no name)') AS who,
                                     COUNT(*), SUM(CASE WHEN opens > 0 THEN 1 ELSE 0 END),
                                     SUM(CASE WHEN plays > 0 THEN 1 ELSE 0 END), SUM(COALESCE(joins, 0)),
                                     MAX(created_at)
                              FROM cups GROUP BY who ORDER BY 5 DESC, 3 DESC, 2 DESC""")).fetchall()
    return [{"from": r[0], "cups": r[1], "opened": r[2] or 0, "played": r[3] or 0,
             "joined": r[4] or 0, "last_cup": r[5]} for r in rows]
