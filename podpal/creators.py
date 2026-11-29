"""
Creator signup, tied to the social handles table.

POST /creators/signup        the join page sends this: saves the signup, writes their
                             handles into creator_socials (so shares and clips @tag them)
                             and makes their private dashboard link
GET  /admin/signups          your list of signups, newest first
PUT  /admin/signups/{id}     change a signup's status, plan, creator name or notes
GET  /admin/creator-blends   the latest blendz each creator appears in
                             (for "You're featured" messages)
"""

import re
import secrets
import uuid
from datetime import datetime

from fastapi import APIRouter, Header, HTTPException

from podpal.analytics import (
    DASHBOARD_URL, SOCIAL_FIELDS, _admin, _blend_catalog, _clean, _handle, _save_socials,
)
from podpal.db.models import CreatorAccount, CreatorSignup
from podpal.db.session import SessionLocal

router = APIRouter()

AGREEMENT_VERSION = "2026-11-28"
PLANS = {"free", "starter", "growth", "network"}
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def slug(name):
    """'The Diary Of A CEO' -> 'the_diary_of_a_ceo' (same style as the pipeline's show names)"""
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return s[:80] or "show"


def _signup_out(s, account=None, socials=None):
    return {
        "id": s.id, "created_at": s.created_at.isoformat() if s.created_at else None,
        "show_name": s.show_name, "contact_name": s.contact_name, "email": s.email,
        "rss_url": s.rss_url, "creator_name": s.creator_name, "plan": s.plan,
        "status": s.status, "notes": s.notes,
        "agreement_version": s.agreement_version,
        "dashboard_link": f"{DASHBOARD_URL}?key={account.access_key}" if account else None,
        "socials": socials or {},
    }


@router.post("/creators/signup")
def signup(payload: dict):
    # a hidden field people never see; bots fill it in
    if (payload.get("website") or "").strip():
        return {"ok": True}

    show = _clean(payload.get("show_name"), 120)
    email = (_clean(payload.get("email"), 200) or "").lower()
    plan = (_clean(payload.get("plan"), 20) or "free").lower()
    rss = _clean(payload.get("rss_url"), 500)
    if not show:
        raise HTTPException(status_code=400, detail="Please enter your show's name.")
    if not EMAIL.match(email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if plan not in PLANS:
        plan = "free"
    if payload.get("agreed") is not True:
        raise HTTPException(status_code=400, detail="Please accept the creator agreement.")
    if rss and not rss.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Your RSS feed link should start with https://")

    creator_name = slug(show)
    db = SessionLocal()
    try:
        # one signup per show and email: a repeat updates the first one
        s = db.query(CreatorSignup).filter(CreatorSignup.email == email,
                                           CreatorSignup.creator_name == creator_name).first()
        now = datetime.utcnow()
        if not s:
            s = CreatorSignup(id=str(uuid.uuid4()), created_at=now, status="new")
            db.add(s)
        s.show_name, s.email, s.creator_name, s.plan = show, email, creator_name, plan
        s.contact_name = _clean(payload.get("contact_name"), 120)
        s.rss_url = rss
        s.agreement_version, s.agreed_at = AGREEMENT_VERSION, now

        # their handles go straight into the tag table
        handles = {f: payload.get(f) for f in SOCIAL_FIELDS if (payload.get(f) or "").strip()}
        row = _save_socials(db, creator_name, {"display_name": show, **handles})

        acct = db.query(CreatorAccount).filter(CreatorAccount.id == s.account_id).first() if s.account_id else None
        if not acct:
            acct = CreatorAccount(id=str(uuid.uuid4()), show_name=show, creator_names=creator_name,
                                  plan=plan, email=email, access_key=secrets.token_urlsafe(18), created_at=now)
            db.add(acct)
            s.account_id = acct.id
        else:
            acct.plan, acct.show_name = plan, show
        db.commit()
        return {
            "ok": True,
            "signup_id": s.id,
            "plan": plan,
            "dashboard_link": f"{DASHBOARD_URL}?key={acct.access_key}",
            "handles": {f: getattr(row, f) for f in SOCIAL_FIELDS},
        }
    finally:
        db.close()


@router.get("/admin/signups")
def admin_signups(x_admin_key: str = Header(default="")):
    _admin(x_admin_key)
    db = SessionLocal()
    try:
        from podpal.db.models import CreatorSocial
        rows = db.query(CreatorSignup).order_by(CreatorSignup.created_at.desc()).all()
        accts = {a.id: a for a in db.query(CreatorAccount).filter(
            CreatorAccount.id.in_([r.account_id for r in rows if r.account_id])).all()} if rows else {}
        socials = {c.creator_name: {f: getattr(c, f) for f in SOCIAL_FIELDS}
                   for c in db.query(CreatorSocial).filter(
                       CreatorSocial.creator_name.in_([r.creator_name for r in rows])).all()} if rows else {}
        return [_signup_out(r, accts.get(r.account_id), socials.get(r.creator_name)) for r in rows]
    finally:
        db.close()


@router.put("/admin/signups/{signup_id}")
def admin_update_signup(signup_id: str, payload: dict, x_admin_key: str = Header(default="")):
    """{"status": "paid"} · {"creator_name": "the_show_as_named_in_blends"} · {"notes": "..."}"""
    _admin(x_admin_key)
    db = SessionLocal()
    try:
        s = db.query(CreatorSignup).filter(CreatorSignup.id == signup_id).first()
        if not s:
            raise HTTPException(status_code=404, detail="No such signup")
        if "status" in payload and payload["status"] in {"new", "blended", "paid", "cancelled"}:
            s.status = payload["status"]
        if "plan" in payload and payload["plan"] in PLANS:
            s.plan = payload["plan"]
        if "notes" in payload:
            s.notes = (payload.get("notes") or "")[:2000]
        acct = db.query(CreatorAccount).filter(CreatorAccount.id == s.account_id).first() if s.account_id else None
        if "creator_name" in payload and _clean(payload.get("creator_name"), 120):
            # link the signup to the name their show has inside your blendz
            new = _clean(payload["creator_name"], 120)
            from podpal.db.models import CreatorSocial
            old = db.query(CreatorSocial).filter(CreatorSocial.creator_name == s.creator_name).first()
            if old and new != s.creator_name:
                _save_socials(db, new, {"display_name": old.display_name,
                                        **{f: getattr(old, f) for f in SOCIAL_FIELDS if getattr(old, f)}})
                db.delete(old)  # the handles now live under the blend name
            s.creator_name = new
            if acct:
                acct.creator_names = new
        if acct and "plan" in payload and payload["plan"] in PLANS:
            acct.plan = payload["plan"]
        db.commit()
        return _signup_out(s, acct)
    finally:
        db.close()


@router.get("/admin/creator-blends")
def admin_creator_blends(x_admin_key: str = Header(default=""), per: int = 3):
    """creator name -> their latest blendz, newest first"""
    _admin(x_admin_key)
    db = SessionLocal()
    try:
        blends, creators, _ = _blend_catalog(db)
        out = {}
        for blend_id, names in creators.items():
            b = blends.get(blend_id)
            if not b:
                continue
            item = {"id": blend_id, "title": b.title, "board": getattr(b, "board", "") or "",
                    "created_at": str(getattr(b, "created_at", "") or "")}
            for n in names:
                out.setdefault(n, []).append(item)
        for n in out:
            out[n] = sorted(out[n], key=lambda x: x["created_at"], reverse=True)[:max(1, min(per, 10))]
        return out
    finally:
        db.close()
