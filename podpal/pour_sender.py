"""
Today's Pour: the morning email.

Routes (all need header X-Admin-Key matching the ADMIN_KEY env var)
  GET  /admin/pour/preview?email=       today's email as that subscriber will see it (HTML)
  POST /admin/pour/send?dry_run=1       who would get it and which blend, nothing sent
  POST /admin/pour/send?to=you@x.com    send today's pour to one address only (testing)
  POST /admin/pour/send                 send to every active subscriber (the daily job)

The blend is picked the same way as the Today's Pour card on community-feed.html:
a pinned blend for today (POUR_PINS on that page) if there is one, otherwise the
daily rotation through fact-checked blends. Each address gets at most one pour a
day, so a retried job never double-sends.

Below the pour, every email also carries
  - From our partners: the newest blendz featuring signed-up partner shows
    (Growth and Network plans first, the rest take turns day by day), and
  - Your Blendz DNA: the reader's listening type and top tables, plus one more
    blend from their top table. Readers without a DNA get a link to the quiz.
Partner shows are also labeled "Partner" in the tasting notes.

Env vars
  SMTP_USER             the mailbox to send from, e.g. hello@podblendz.com   (required)
  SMTP_PASS             that mailbox's password                              (required)
  POUR_MAILING_ADDRESS  postal address for the email footer (required by US
                        anti-spam law, CAN-SPAM)                             (required)
  SMTP_HOST             default smtp.ionos.com
  SMTP_PORT             default 587 (STARTTLS)
  POUR_FROM_NAME        default "PodBlendz Today's Pour"
"""
import html
import json
import os
import re
import smtplib
import ssl
import urllib.request
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from podpal.subscribers import ensure_tables, get_db, require_admin

router = APIRouter()

SITE = "https://www.podblendz.com"
BACKEND = "https://podblendz-backend.onrender.com"
BLENDS_API = "https://api.podblendz.com/blends"
TZ = ZoneInfo("America/New_York")

KNOWN_CREATORS = {
    "huberman_lab": "Huberman Lab",
    "lex_fridman_podcast": "Lex Fridman Podcast",
    "science_vs": "Science Vs",
    "short_wave": "NPR Short Wave",
    "diary_of_a_ceo": "The Diary of a CEO",
    "dna_today": "DNA Today",
    "creating_a_life_worth_living": "Creating a Life Worth Living",
    "as_a_man_readeth": "As A Man Readeth",
    "startalk": "StarTalk",
    "how_i_built_this": "How I Built This",
    "ted_talks_daily": "TED Talks Daily",
}


# -------------------------------------------------
# picking today's blend (mirrors pickPour() on community-feed.html)
# -------------------------------------------------
def today_ny() -> date:
    return datetime.now(TZ).date()


def fetch(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "PodBlendz-Pour/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def load_blends() -> list:
    raw = json.loads(fetch(BLENDS_API))
    out = []
    for b in raw if isinstance(raw, list) else []:
        if not b or b.get("id") is None:
            continue
        out.append({
            "id": str(b["id"]),
            "title": b.get("title") or "",
            "board": b.get("board") or "",
            "clips": b.get("clip_count") or b.get("clips") or 0,
            "sources": b.get("creators") or b.get("sources") or [],
            "duration_ms": b.get("duration_ms"),
            "confidence_label": b.get("confidence_label") or "",
            "created_at": str(b.get("created_at") or ""),
        })
    return out


def load_pins() -> dict:
    """Read POUR_PINS from the live community page so there is one place to pin."""
    try:
        page = fetch(f"{SITE}/community-feed.html")
        m = re.search(r"const\s+POUR_PINS\s*=\s*\{(.*?)\};", page, re.S)
        if not m:
            return {}
        body = re.sub(r"//[^\n]*", "", m.group(1))
        return dict(re.findall(r'"(\d{4}-\d{2}-\d{2})"\s*:\s*"([^"]+)"', body))
    except Exception as e:  # pins are a nice-to-have; fall back to the rotation
        print(f"⚠️ POUR: could not read pins: {e}")
        return {}


def is_checked(b) -> bool:
    label = str(b.get("confidence_label") or "").lower()
    return bool(label) and label != "pending"


def pick_pour(blends: list, day: date, pins: dict):
    pin = pins.get(day.isoformat())
    if pin:
        hit = next((b for b in blends if b["id"] == pin), None)
        if hit:
            return hit
    checked = [b for b in blends if is_checked(b)]
    pool = sorted(checked or blends, key=lambda b: b["id"])
    if not pool:
        return None
    return pool[day_number(day) % len(pool)]


DNA_NAMES = {"researcher": "The Researcher", "debater": "The Debater",
             "storyteller": "The Storyteller", "builder": "The Builder"}
PRIORITY_PLANS = {"growth", "network"}   # their plans include featured placement


def day_number(day: date) -> int:
    return day.toordinal() - date(1970, 1, 1).toordinal()


def load_partners(db: Session) -> dict:
    """creator name used in blendz -> {"show": display name, "plan": plan} for signed partners"""
    try:
        rows = db.execute(text("""SELECT creator_name, show_name, plan FROM creator_signups
                                  WHERE COALESCE(status, 'new') <> 'cancelled'""")).fetchall()
    except Exception as e:
        db.rollback()
        print(f"⚠️ POUR: could not read partners: {e}")
        return {}
    out = {}
    for name, show, plan in rows:
        if name:
            plan = (plan or "free").lower()
            if name not in out or plan in PRIORITY_PLANS:
                out[name] = {"show": show or creator_name(name), "plan": plan}
    return out


def partner_picks(blends: list, partners: dict, exclude: set, day: date, limit: int = 2, in_pour=()) -> list:
    """[(partner info, blend)] newest blend per partner; Growth/Network first, others rotate daily"""
    newest = {}
    for name in partners:
        if name in in_pour:
            continue  # already featured (and labeled) in today's pour
        mine = [b for b in blends if name in b["sources"] and b["id"] not in exclude]
        if mine:
            mine.sort(key=lambda b: (is_checked(b), b["created_at"]), reverse=True)
            newest[name] = mine[0]
    if not newest:
        return []
    top = sorted(n for n in newest if partners[n]["plan"] in PRIORITY_PLANS)
    rest = sorted(n for n in newest if n not in top)
    if top:
        k = day_number(day) % len(top); top = top[k:] + top[:k]
    if rest:
        k = day_number(day) % len(rest); rest = rest[k:] + rest[:k]
    picks, used = [], set(exclude)
    for n in top + rest:
        b = newest[n]
        if b["id"] in used:
            continue
        picks.append((partners[n], b)); used.add(b["id"])
        if len(picks) >= limit:
            break
    return picks


def personal_pick(blends: list, topics: list, exclude: set, day: date):
    """one more checked blend from the reader's top table that isn't already in the email"""
    for board in topics or []:
        pool = sorted((b for b in blends if b["board"] == board and is_checked(b) and b["id"] not in exclude),
                      key=lambda b: b["id"])
        if pool:
            return board, pool[day_number(day) % len(pool)]
    return None, None


def parse_topics(raw) -> list:
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or [])
        return [str(t) for t in v if t][:3]
    except Exception:
        return []


# -------------------------------------------------
# the email
# -------------------------------------------------
def creator_name(c) -> str:
    c = str(c)
    return KNOWN_CREATORS.get(c) or re.sub(r"\b\w", lambda m: m.group().upper(), c.replace("_", " "))


def minutes_of(b):
    ms = b.get("duration_ms")
    try:
        return max(1, round(float(ms) / 60000)) if ms else None
    except (TypeError, ValueError):
        return None


def build_email(b: dict, day: date, unsubscribe_url: str, address: str,
                partners: dict = None, partner_items: list = None,
                dna_type: str = "", topics: list = None, mine=(None, None)):
    partners = partners or {}
    partner_items = partner_items or []
    e = html.escape
    title = b["title"].strip()
    board = "" if (not b["board"] or b["board"] == "Uncategorized") else b["board"]
    shows = [creator_name(s) for s in b["sources"]]
    shows_html = ", ".join(
        e(partners[s]["show"]) + ' <span style="color:#ff8a3d;font-size:11px;font-weight:bold;letter-spacing:1px;">PARTNER</span>'
        if s in partners else e(creator_name(s)) for s in b["sources"])
    n_shows = len(shows)
    mins = minutes_of(b)
    meta = f'{b["clips"] or 0} clips &middot; {n_shows} show{"" if n_shows == 1 else "s"}'
    if mins:
        meta += f" &middot; about {mins} minute{'' if mins == 1 else 's'}"
    kicker = "Today's pour" + (f" &middot; {e(board)} table" if board else "")
    link = f"{SITE}/community-feed.html?blend={b['id']}"
    voices = f"{n_shows} podcasts" if n_shows > 1 else "a podcast"
    preview = f"{voices[0].upper() + voices[1:]}, one question{f', about {mins} minutes' if mins else ''}. Then pull up a chair."
    subject = f"Today's pour: {title}"
    weekday = day.strftime("%A")
    lede = (f"Today's blend puts one question to {n_shows} podcasts and lets you hear how each one answers it, side by side."
            if n_shows > 1 else "Today's blend takes one question and plays the best answers back to back.")

    # ---- From our partners ----
    def blend_row(kicker, bb):
        n = len(bb["sources"]); m = minutes_of(bb)
        info = f'{bb["clips"] or 0} clips &middot; {n} show{"" if n == 1 else "s"}' + (f" &middot; about {m} min" if m else "")
        url = f"{SITE}/community-feed.html?blend={bb['id']}"
        return (f'<tr><td style="padding:14px 0;border-top:1px solid #3a2c22;font-family:Arial,Helvetica,sans-serif;">'
                f'<div style="font-size:11px;font-weight:bold;letter-spacing:1.5px;text-transform:uppercase;color:#ff8a3d;padding-bottom:4px;">{kicker}</div>'
                f'<a href="{url}" target="_blank" style="font-family:Georgia,\'Times New Roman\',serif;font-size:18px;line-height:24px;color:#f3ead8;text-decoration:none;font-weight:bold;">{e(bb["title"])}</a>'
                f'<div style="font-size:13px;color:#a89a85;padding-top:4px;">{info} &middot; <a href="{url}" target="_blank" style="color:#ff8a3d;text-decoration:none;">Listen &rarr;</a></div>'
                f'</td></tr>')

    def card(label, rows_html, note=""):
        return (f'<tr><td style="padding:16px 0 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                f'<td bgcolor="#1c1612" style="background:#1c1612;border:1px solid #3a2c22;border-radius:20px;padding:24px 30px 10px;font-family:Arial,Helvetica,sans-serif;">'
                f'<div style="font-size:12px;font-weight:bold;letter-spacing:2px;text-transform:uppercase;color:#ff8a3d;padding-bottom:6px;">{label}</div>'
                f'{note}<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">{rows_html}</table>'
                f'</td></tr></table></td></tr>')

    extras_html = ""
    plain_extra = ""
    if partner_items:
        extras_html += card("From our partners", "".join(
            blend_row(f'{e(p["show"])} &middot; Partner', bb) for p, bb in partner_items))
        plain_extra += "\nFrom our partners:\n" + "".join(
            f'- {p["show"]}: {bb["title"]} {SITE}/community-feed.html?blend={bb["id"]}\n' for p, bb in partner_items)

    dna_name = DNA_NAMES.get((dna_type or "").lower(), "")
    tables = [t for t in (topics or []) if t]
    my_board, extra = mine
    if dna_name or tables:
        who = " &middot; ".join(x for x in [e(dna_name), e(", ".join(tables))] if x)
        note = (f'<div style="font-family:Georgia,\'Times New Roman\',serif;font-size:20px;line-height:27px;color:#f3ead8;padding-bottom:12px;">{who}</div>')
        rows_html = blend_row(f"Also brewing at your {e(my_board)} table", extra) if extra else ""
        if not rows_html:
            note += '<div style="font-size:14px;color:#a89a85;padding-bottom:16px;">Nothing new at your tables today. Today\'s pour is a good place to wander.</div>'
        extras_html += card("Your Blendz DNA", rows_html, note)
        plain_extra += f"\nYour Blendz DNA: {' · '.join(x for x in [dna_name, ', '.join(tables)] if x)}\n" + (
            f"Also brewing at your {my_board} table: {extra['title']} {SITE}/community-feed.html?blend={extra['id']}\n" if extra else "")
    else:
        extras_html += (f'<tr><td style="padding:16px 0 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                        f'<td style="border:1px dashed #5a3214;border-radius:20px;padding:20px 30px;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:22px;color:#e6dccb;">'
                        f'<b style="color:#f3ead8;">What kind of listener are you?</b> Take the 60-second Blendz DNA quiz and your pour comes with picks from your own tables. '
                        f'<a href="{SITE}/dna.html" target="_blank" style="color:#ff8a3d;font-weight:bold;text-decoration:none;">Find your DNA &rarr;</a></td></tr></table></td></tr>')
        plain_extra += f"\nFind your Blendz DNA (60 seconds): {SITE}/dna.html\n"

    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark"><title>{e(subject)}</title></head>
<body style="margin:0;padding:0;background:#120e0b;">
<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;color:#120e0b;font-size:1px;line-height:1px;">{e(preview)}&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;&#8199;&#847;</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#120e0b" style="background:#120e0b;">
<tr><td align="center" style="padding:28px 12px;">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;">

<tr><td style="padding:0 8px 18px;font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td style="font-size:20px;font-weight:bold;color:#f3ead8;">Pod<span style="color:#ff6a00;">Blendz</span></td>
    <td align="right" style="font-size:12px;color:#a89a85;letter-spacing:1px;text-transform:uppercase;">The Coffee House</td>
  </tr></table>
</td></tr>

<tr><td bgcolor="#1c1612" style="background:#1c1612;border:1px solid #5a3214;border-radius:20px;padding:32px 30px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
  <tr><td align="center" style="padding-bottom:18px;">
    <img src="{SITE}/assets/logo/podblendz-seal-email.gif" width="120" height="120" alt="PodBlendz, The Coffee House" style="display:block;border:0;width:120px;height:120px;">
  </td></tr>
  <tr><td align="center" style="font-family:Arial,Helvetica,sans-serif;font-size:12px;font-weight:bold;letter-spacing:2px;text-transform:uppercase;color:#ff8a3d;padding-bottom:6px;">{kicker}</td></tr>
  <tr><td align="center" style="font-family:Georgia,'Times New Roman',serif;font-size:28px;line-height:34px;font-weight:bold;color:#f3ead8;padding-bottom:14px;">{e(title)}</td></tr>
  <tr><td align="center" style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#a89a85;padding-bottom:22px;">{meta}</td></tr>
  <tr><td style="font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:25px;color:#e6dccb;padding-bottom:22px;">
    Good {weekday} morning. {lede} Pour a cup, press play, and see which voice you'd pull a chair up next to.
  </td></tr>
  <tr><td align="center" style="padding-bottom:24px;">
    <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td bgcolor="#ff6a00" style="border-radius:999px;">
      <a href="{link}" target="_blank" style="display:inline-block;padding:15px 34px;font-family:Arial,Helvetica,sans-serif;font-size:17px;font-weight:bold;color:#1a0e05;text-decoration:none;border-radius:999px;">&#9654;&nbsp; Play with your coffee</a>
    </td></tr></table>
  </td></tr>
  {f'''<tr><td style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:22px;color:#a89a85;border-top:1px solid #3a2c22;padding-top:18px;">
    <b style="color:#f3ead8;">Tasting notes:</b> {shows_html}
  </td></tr>''' if shows else ""}
</table>
</td></tr>

{extras_html}
<tr><td style="padding:16px 0 0;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
    <td bgcolor="#2a1c12" style="background:#2a1c12;border-radius:20px;padding:26px 30px;font-family:Arial,Helvetica,sans-serif;">
      <div style="font-size:12px;font-weight:bold;letter-spacing:2px;text-transform:uppercase;color:#ff8a3d;padding-bottom:8px;">At the table today</div>
      <div style="font-family:Georgia,'Times New Roman',serif;font-size:21px;line-height:28px;color:#f3ead8;padding-bottom:16px;">Which voice in today's blend changed your mind, even a little?</div>
      <a href="{link}#compose" target="_blank" style="font-size:15px;font-weight:bold;color:#ff8a3d;text-decoration:none;">Pull up a chair &rarr;</a>
      <span style="color:#5a4636;">&nbsp;&middot;&nbsp;</span>
      <a href="{link}&amp;send=1" target="_blank" style="font-size:15px;font-weight:bold;color:#ff8a3d;text-decoration:none;">&#9749; Send a friend a cup</a>
    </td>
  </tr></table>
</td></tr>

<tr><td style="padding:24px 8px 0;font-family:Arial,Helvetica,sans-serif;font-size:12px;line-height:19px;color:#7d7060;">
  You're getting Today's Pour because you joined the PodBlendz Coffee House. Every clip links back to its full episode, so go give the shows a listen.<br><br>
  <a href="{e(unsubscribe_url)}" style="color:#a89a85;">Unsubscribe</a> &middot; <a href="{SITE}" style="color:#a89a85;">podblendz.com</a><br>
  PodBlendz &middot; {e(address)}
</td></tr>

</table>
</td></tr></table>
</body></html>"""

    plain = (
        f"Today's pour{f' · {board} table' if board else ''}\n\n{title}\n"
        f"{re.sub('&middot;', '·', meta)}\n\n"
        f"Play with your coffee: {link}\n"
        + (f"Tasting notes: {', '.join(partners[x]['show'] + ' (Partner)' if x in partners else creator_name(x) for x in b['sources'])}\n" if shows else "")
        + plain_extra
        + f"\nAt the table today: Which voice in today's blend changed your mind, even a little?\n{link}#compose\nSend a friend a cup: {link}&send=1\n\n"
        f"Unsubscribe: {unsubscribe_url}\nPodBlendz · {address}\n"
    )
    return subject, body, plain


# -------------------------------------------------
# sending
# -------------------------------------------------
def smtp_settings():
    s = {
        "host": os.getenv("SMTP_HOST", "smtp.ionos.com"),
        "port": int(os.getenv("SMTP_PORT", "587")),
        "user": os.getenv("SMTP_USER", ""),
        "pass": os.getenv("SMTP_PASS", ""),
        "from_name": os.getenv("POUR_FROM_NAME", "PodBlendz Today's Pour"),
        "address": os.getenv("POUR_MAILING_ADDRESS", ""),
    }
    missing = [k for k, v in (("SMTP_USER", s["user"]), ("SMTP_PASS", s["pass"]),
                              ("POUR_MAILING_ADDRESS", s["address"])) if not v]
    return s, missing


def ensure_send_table(db: Session):
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS pour_sends (
            send_date  TEXT,
            email      TEXT,
            blend_id   TEXT,
            status     TEXT,
            detail     TEXT,
            created_at TEXT,
            PRIMARY KEY (send_date, email)
        )"""))
    db.commit()


def todays_pick():
    day = today_ny()
    try:
        blends = load_blends()
    except Exception as e:
        raise HTTPException(502, f"Could not load blends from {BLENDS_API}: {e}")
    b = pick_pour(blends, day, load_pins())
    if not b:
        raise HTTPException(404, "No blends available to pour today")
    return day, b, blends


def todays_extras(db: Session, day: date, b: dict, blends: list):
    partners = load_partners(db)
    items = partner_picks(blends, partners, {b["id"]}, day, in_pour=set(b["sources"]))
    used = {b["id"]} | {bb["id"] for _, bb in items}
    return partners, items, used


@router.get("/admin/pour/preview", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def preview(email: str = "", db: Session = Depends(get_db)):
    ensure_tables(db)
    day, b, blends = todays_pick()
    partners, items, used = todays_extras(db, day, b, blends)
    dna, topics = "", []
    if email:
        row = db.execute(text("SELECT dna_type, topics FROM pour_subscribers WHERE email = :e"),
                         {"e": email.strip().lower()}).fetchone()
        if row:
            dna, topics = row[0] or "", parse_topics(row[1])
    s, _ = smtp_settings()
    _, body, _ = build_email(b, day, f"{BACKEND}/subscribers/unsubscribe?token=PREVIEW",
                             s["address"] or "[set POUR_MAILING_ADDRESS]", partners, items,
                             dna, topics, personal_pick(blends, topics, used, day))
    return body


@router.post("/admin/pour/send", dependencies=[Depends(require_admin)])
def send_pour(dry_run: bool = False, to: str = "", db: Session = Depends(get_db)):
    ensure_tables(db)
    ensure_send_table(db)
    day, b, blends = todays_pick()
    key = day.isoformat()
    partners, items, used = todays_extras(db, day, b, blends)

    rows = db.execute(text("""SELECT email, unsubscribe_token, dna_type, topics FROM pour_subscribers
                              WHERE COALESCE(status, 'active') <> 'unsubscribed'""")).fetchall()
    already = {r[0] for r in db.execute(text("SELECT email FROM pour_sends WHERE send_date = :d AND status = 'sent'"),
                                        {"d": key}).fetchall()}
    if to:
        to = to.strip().lower()
        rows = [r for r in rows if r[0] == to] or [(to, None, "", "[]")]
        already = set()  # test sends can repeat
    todo = [r for r in rows if r[0] not in already]

    summary = {"date": key, "blend_id": b["id"], "title": b["title"],
               "partner_blends": [{"partner": p["show"], "blend_id": bb["id"], "title": bb["title"]} for p, bb in items],
               "recipients": len(todo), "already_sent_today": len(already)}
    if dry_run:
        return {**summary, "dry_run": True, "emails": [r[0] for r in todo]}

    s, missing = smtp_settings()
    if missing:
        raise HTTPException(503, f"Set these on Render first: {', '.join(missing)}")

    sent, failed = 0, []
    ctx = ssl.create_default_context()
    with smtplib.SMTP(s["host"], s["port"], timeout=30) as smtp:
        smtp.starttls(context=ctx)
        smtp.login(s["user"], s["pass"])
        for email, token, dna, raw_topics in todo:
            topics = parse_topics(raw_topics)
            unsub = f"{BACKEND}/subscribers/unsubscribe?token={token}" if token else f"mailto:{s['user']}?subject=unsubscribe"
            subject, body, plain = build_email(b, day, unsub, s["address"], partners, items,
                                               dna or "", topics, personal_pick(blends, topics, used, day))
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = formataddr((s["from_name"], s["user"]))
            msg["To"] = email
            msg["Reply-To"] = s["user"]
            msg["Message-ID"] = make_msgid(domain="podblendz.com")
            msg["List-Unsubscribe"] = f"<{unsub}>, <mailto:{s['user']}?subject=unsubscribe>"
            msg.set_content(plain)
            msg.add_alternative(body, subtype="html")
            try:
                smtp.send_message(msg)
                status, detail = "sent", ""
                sent += 1
            except Exception as e:
                status, detail = "failed", str(e)[:300]
                failed.append({"email": email, "error": detail})
            if not to:
                db.execute(text("DELETE FROM pour_sends WHERE send_date = :d AND email = :e"), {"d": key, "e": email})
                db.execute(text("""INSERT INTO pour_sends (send_date, email, blend_id, status, detail, created_at)
                                   VALUES (:d, :e, :b, :s, :x, :t)"""),
                           {"d": key, "e": email, "b": b["id"], "s": status, "x": detail,
                            "t": datetime.now(timezone.utc).isoformat()})
                db.commit()

    print(f"☕ POUR {key}: {b['id']} sent={sent} failed={len(failed)}")
    return {**summary, "sent": sent, "failed": failed}
