"""Accounts of esports organizers: sign-in with an emailed code, the profile Hash verifies, and the team.

Organizer sessions are separate from cafe sessions. The key is derived from JWT_SECRET_KEY, so a cafe token never
works here and an organizer token never works on a cafe or player endpoint.
"""
import hashlib
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import jwt
from flask import current_app
from sqlalchemy import text

from app.extension.extensions import db
from app.models.event import Event
from app.models.organizer import Organizer, OrganizerActivity, OrganizerLoginCode, OrganizerMember
from app.services import hash_mail
from app.services.event_service import EventError, _web_address
from app.services.tournament_entries import _phone, _text

CODE_MINUTES, CODE_ATTEMPTS = 10, 5
RESEND_SECONDS, CODES_PER_EMAIL_HOUR, CODES_PER_IP_HOUR = 45, 5, 30
SESSION_DAYS = 7
TERMS = "2026-12-25"  # version of the host and college terms in hash-tournament (app/terms); change it when they change
MAX_MEMBERS = 30
KINDS = {"community", "college", "company", "esports_org", "creator"}
# What each role may do. "view" opens tournaments and entries, "gate" only the entrance,
# "fees" marks entry fees as received and pays Hash, "money" also sees where prizes go.
ROLES = {
    "owner": {"owner", "view", "run", "results", "gate", "money", "fees", "sponsors", "disputes"},
    "manager": {"view", "run", "results", "gate", "fees", "sponsors", "disputes"},
    "referee": {"view", "results", "gate", "disputes"},
    "gate": {"gate"},
    "finance": {"view", "money", "fees", "sponsors"},
}
EMAIL = re.compile(r"[^@\s<>\",;:]+@[^@\s<>\",;:]+\.[^@\s<>\",;:.]{2,}")
URLS = {"logo_url": "The logo", "website_url": "The website", "instagram_url": "The Instagram link",
        "discord_url": "The Discord link", "youtube_url": "The YouTube link"}


def _now():
    return datetime.now(timezone.utc)


def _key(purpose):
    return hmac.new(current_app.config["JWT_SECRET_KEY"].encode(), purpose, hashlib.sha256).hexdigest()


def _hash(email, code):
    return hmac.new(_key(b"organizer-code-v1").encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


def clean_email(value):
    email = str(value or "").strip().lower()
    if len(email) > 254 or not email.isascii() or not EMAIL.fullmatch(email):
        raise EventError("Enter a valid email address", "email")
    return email


def web_address(value, field, label):
    try:
        return _web_address(value, label) or None
    except EventError as error:
        error.field = field
        raise


def _send(key, recipient, context, template, **kwargs):
    override = None if hash_mail.load_template(key) else template
    return hash_mail.send_template(key, [recipient], context, override=override, **kwargs)


def request_code(email, ip):
    """Emails a code. A new address gets one too: the account is made when the code is entered."""
    email = clean_email(email)
    now, hour_ago = _now(), _now() - timedelta(hours=1)
    for lock in sorted({f"organizer-code:{email}", f"organizer-code:{ip}"}):
        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": lock})
    recent = OrganizerLoginCode.query.filter(OrganizerLoginCode.created_at > hour_ago)
    mine = recent.filter_by(email=email).order_by(OrganizerLoginCode.created_at.desc()).all()
    if mine and mine[0].created_at > now - timedelta(seconds=RESEND_SECONDS):
        raise EventError("A code was just sent. Wait a moment before asking for another.", "email", "too_soon", 429)
    # The people at a venue share one address, so only emails without an account count against it.
    known = OrganizerMember.query.filter_by(email=email).first() is not None
    if len(mine) >= CODES_PER_EMAIL_HOUR or (not known and recent.filter_by(ip=ip).count() >= CODES_PER_IP_HOUR):
        raise EventError("Too many codes were requested. Try again in an hour.", "email", "too_many", 429)
    OrganizerLoginCode.query.filter(OrganizerLoginCode.created_at < now - timedelta(days=2)).delete()
    code = f"{secrets.randbelow(10 ** 6):06d}"
    row = OrganizerLoginCode(email=email, code_hash=_hash(email, code), ip=ip, created_at=now,
                             expires_at=now + timedelta(minutes=CODE_MINUTES))
    db.session.add(row)
    db.session.commit()
    row_id = row.id
    sent = _send("organizer.login_code", email, {"code": code, "minutes": CODE_MINUTES}, {
        "name": "Sign-in code (tournament host)", "category": "transactional",
        "subject": "{{code}} is your Hash sign-in code", "preheader": "It works for {{minutes}} minutes.",
        "blocks": [
            {"type": "heading", "text": "Your sign-in code", "level": 1},
            {"type": "details", "rows": [{"label": "Code", "value": "{{code}}", "highlight": True}]},
            {"type": "text", "text": "Enter it on the Hash tournament host page within {{minutes}} minutes.\n\n"
                                     "If you did not ask for it, ignore this email. Never share the code: "
                                     "Hash staff will not ask for it."}]})
    if not sent:
        OrganizerLoginCode.query.filter_by(id=row_id).delete()
        db.session.commit()
        raise EventError("The email could not be sent. Try again in a minute.", "email", "mail_failed", 502)


def verify_code(email, code):
    """Returns the member. The first sign-in of a new address makes a draft organizer that it owns."""
    email = clean_email(email)
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"organizer-code:{email}"})
    row = (OrganizerLoginCode.query.filter_by(email=email, used_at=None)
           .order_by(OrganizerLoginCode.created_at.desc()).first())
    wrong = EventError("This code is wrong or has expired. Ask for a new one if it keeps failing.", "code", "bad_code")
    if not row or row.expires_at <= _now() or row.attempts >= CODE_ATTEMPTS:
        raise wrong
    row.attempts += 1
    if not hmac.compare_digest(row.code_hash, _hash(email, re.sub(r"\s", "", str(code or "")))):
        db.session.commit()
        raise wrong
    OrganizerLoginCode.query.filter_by(email=email, used_at=None).update({"used_at": _now()})
    member = OrganizerMember.query.filter_by(email=email).first()
    if not member:
        organizer = Organizer()
        db.session.add(organizer)
        db.session.flush()
        member = OrganizerMember(organizer_id=organizer.id, email=email, role="owner", session_version=1)
        db.session.add(member)
        db.session.flush()
        log(organizer.id, email, "Created the account")
    member.last_login_at = _now()
    db.session.commit()
    return member


def issue_token(member):
    now = int(time.time())
    return jwt.encode({"sub": str(member.id), "sv": member.session_version, "aud": "organizer", "iat": now,
                       "exp": now + SESSION_DAYS * 86400}, _key(b"organizer-session-v1"), algorithm="HS256")


def member_from_token(token):
    """The member and organizer as they are now, or None. A removed member or changed role counts at once."""
    try:
        claims = jwt.decode(token or "", _key(b"organizer-session-v1"), algorithms=["HS256"], audience="organizer")
        member = db.session.get(OrganizerMember, int(claims["sub"]))
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        return None
    if not member or member.session_version != claims.get("sv"):
        return None
    return member, db.session.get(Organizer, member.organizer_id)


def sign_out_everywhere(member):
    member.session_version += 1
    db.session.commit()


def log(organizer_id, actor, action, event_id=None):
    db.session.add(OrganizerActivity(organizer_id=organizer_id, actor=actor, action=action[:300], event_id=event_id))


# ─── Profile ──────────────────────────────────────────────────────────────────

def _iso(value):
    return value.isoformat() if value else None


def member_payload(member):
    return {"id": member.id, "email": member.email, "name": member.name, "role": member.role,
            "can": sorted(ROLES[member.role]), "last_login_at": _iso(member.last_login_at)}


def missing(organizer):
    """What the organizer still has to fill in before Hash can check it."""
    out = [field for field in ("name", "contact_name", "phone", "city", "about") if not getattr(organizer, field)]
    if not organizer.games:
        out.append("games")
    if not any((organizer.website_url, organizer.instagram_url, organizer.discord_url, organizer.youtube_url)):
        out.append("links")
    from app.services.host_verification import steps_left
    return out + steps_left(organizer)


def organizer_payload(organizer):
    fields = ("id", "name", "slug", "kind", "contact_name", "phone", "city", "about", *URLS, "experience",
              "registration_number", "status", "review_note")
    return {**{f: getattr(organizer, f) for f in fields}, "games": organizer.games or [],
            "submitted_at": _iso(organizer.submitted_at), "verified_at": _iso(organizer.verified_at),
            "missing": missing(organizer), "terms_at": _iso(organizer.terms_at),
            "fee_free": organizer.fee_free, "can_charge": bool(organizer.kind == "college" and organizer.payment_set_at)}


def update_profile(organizer, patch, by_hash=False):
    organizer = Organizer.query.filter_by(id=organizer.id).populate_existing().with_for_update().one()
    if not isinstance(patch, dict):
        raise EventError("A JSON object is required")
    values = {}
    for field, limit, label in (("name", 120, "Name"), ("contact_name", 120, "Contact name"), ("city", 80, "City"),
                                ("registration_number", 40, "Registration number")):
        if field in patch:
            values[field] = _text(patch[field], limit, field, label)
    for field, limit, label in (("about", 1500, "About"), ("experience", 2000, "Experience")):
        if field in patch:
            value = str(patch[field] or "").strip()
            if len(value) > limit:
                raise EventError(f"{label} can have at most {limit} characters", field)
            values[field] = value or None
    if "phone" in patch:
        try:
            values["phone"] = _phone(patch["phone"])
        except EventError as error:
            error.field = "phone"
            raise
    for field, label in URLS.items():
        if field in patch:
            values[field] = web_address(patch[field], field, label)
    if "kind" in patch:
        if patch["kind"] not in KINDS:
            raise EventError("Choose what kind of organizer you are", "kind")
        if not by_hash and organizer.status not in {"draft", "rejected"} and patch["kind"] != organizer.kind:
            raise EventError("Hash checked this. Ask Hash support to change it.", "kind", "kind_locked", 409)
        values["kind"] = patch["kind"]
    if by_hash and "fee_free" in patch:
        values["fee_free"] = bool(patch["fee_free"])
    if "games" in patch:
        games = patch["games"]
        if not isinstance(games, list) or len(games) > 20:
            raise EventError("Choose the games you run", "games")
        values["games"] = [g for g in dict.fromkeys(_text(g, 64, "games", "Game") for g in games) if g]
    values["name"] = values.get("name", organizer.name) or ""
    if not by_hash and organizer.verified_at and values["name"] != organizer.name:
        # A verified badge belongs to the name Hash checked.
        raise EventError("The name was verified. Ask Hash support to change it.", "name", "name_locked", 409)
    for field, value in values.items():
        setattr(organizer, field, value)
    db.session.commit()
    return organizer


def _slug(name, organizer_id):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "organizer"
    taken = Organizer.query.filter(Organizer.slug == base, Organizer.id != organizer_id).first()
    return f"{base}-{organizer_id}" if taken or base.isdigit() else base


def apply(organizer, accepted_terms, by):
    organizer = Organizer.query.filter_by(id=organizer.id).populate_existing().with_for_update().one()
    if organizer.status not in {"draft", "rejected"}:
        raise EventError("You already applied", code="already_applied", status=409)
    gaps = missing(organizer)
    if gaps:
        raise EventError("Fill in the missing details first", gaps[0], "incomplete")
    if not accepted_terms:
        raise EventError("Accept the host terms first", "accept_terms")
    organizer.terms, organizer.terms_by, organizer.terms_at = TERMS, by, _now()
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('organizer-slug'))"))
    organizer.slug = _slug(organizer.name, organizer.id)
    organizer.status, organizer.submitted_at = "submitted", _now()
    db.session.commit()
    alert = os.getenv("ORGANIZER_ALERT_EMAIL", "").strip()
    if alert:
        _send("organizer.application_alert", alert, {"organizer": organizer.name, "city": organizer.city}, {
            "name": "Host application (Hash team)", "category": "transactional",
            "subject": "{{organizer}} wants to host tournaments on Hash", "preheader": "Check it in the super admin.",
            "blocks": [{"type": "heading", "text": "New tournament host to verify", "level": 1},
                       {"type": "text", "text": "{{organizer}} from {{city}} applied. Open Tournament hosts in the super "
                                                "admin to check and verify them."}]}, background=True)
    return organizer


DECISIONS = {
    # action: (allowed from, new status, email subject, email text)
    "verify": ({"draft", "submitted", "rejected"}, "verified", "{{organizer}} is now verified on Hash",
               "You can create tournaments now. Players see the verified badge next to your name."),
    "reject": ({"submitted"}, "rejected", "Your Hash host application needs changes",
               "We could not verify {{organizer}} yet. Fix the points below and apply again."),
    "suspend": ({"verified"}, "suspended", "Your Hash host account is suspended",
                "New entries to the tournaments of {{organizer}} are closed. You can still cancel a tournament and record prizes."),
    "restore": ({"suspended"}, "verified", "Your Hash host account is active again",
                "{{organizer}} can publish tournaments and take entries again."),
}


def decide(organizer, action, note, actor, waive=None):
    """Hash staff verify, reject, suspend or restore an organizer. The owners get an email, and `email_sent` on the
    returned organizer says whether it went out."""
    if action not in DECISIONS:
        raise EventError("Unknown action", "action")
    organizer = Organizer.query.filter_by(id=organizer.id).populate_existing().with_for_update().one()
    allowed, status, subject, message = DECISIONS[action]
    if organizer.status not in allowed:
        raise EventError(f"This host is {organizer.status}, so it cannot be changed this way", code="wrong_status", status=409)
    note = str(note or "").strip()[:1000] or None
    if action in {"reject", "suspend"} and not note:
        raise EventError("Write a reason. The host sees it.", "note")
    if action == "verify":
        if not organizer.name:
            raise EventError("The host needs a name first", "name")
        from app.services.host_verification import open_checks
        checks, waive = open_checks(organizer), str(waive or "").strip()[:200]
        if checks and not waive:
            raise EventError(f"{checks[0]}. Finish the checks, or write why you verify without them.", "waive", "checks_open", 409)
        if checks:
            log(organizer.id, "Hash", f"Verified without all checks: {waive}")
        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext('organizer-slug'))"))
        organizer.slug = organizer.slug or _slug(organizer.name, organizer.id)
        organizer.verified_at = _now()
    organizer.status, organizer.review_note = status, note
    organizer.reviewed_at, organizer.reviewed_by = _now(), actor[:160]
    log(organizer.id, "Hash", {"verify": "Verified the account", "reject": "Asked for changes to the application",
                               "suspend": "Suspended the account", "restore": "Restored the account"}[action])
    db.session.commit()
    organizer.email_sent = True
    owners = OrganizerMember.query.filter_by(organizer_id=organizer.id, role="owner").order_by(OrganizerMember.id).all()
    for index, owner in enumerate(owners):
        # Wait only for the first one, so a mail server that does not answer cannot hold the request for each owner.
        sent = _send(f"organizer.{action}", owner.email, {"organizer": organizer.name, "note": note or "", "url": workspace_url()}, {
            "name": f"Tournament host: {action}", "category": "transactional", "subject": subject, "preheader": message,
            "blocks": [{"type": "heading", "text": subject, "level": 1}, {"type": "text", "text": message},
                       {"type": "details", "rows": [{"label": "Note from Hash", "value": "{{note}}", "show_if": "note"}]},
                       {"type": "button", "label": "Open your workspace", "url": "{{url}}"}]}, background=index > 0)
        organizer.email_sent = organizer.email_sent and sent
    return organizer


# ─── Team ─────────────────────────────────────────────────────────────────────

def _role(value):
    if value not in ROLES:
        raise EventError("Choose a role", "role")
    return value


def workspace_url():
    return os.getenv("ORGANIZER_URL", "https://hash-tournament.vercel.app").rstrip("/")


def _free_email(email):
    """An account that signed in once and never filled anything in gives way to an invite."""
    existing = OrganizerMember.query.filter_by(email=email).first()
    if not existing:
        return
    other = db.session.get(Organizer, existing.organizer_id)
    unused = (other.status == "draft" and not other.name and not Event.query.filter_by(organizer_id=other.id).first()
              and OrganizerMember.query.filter_by(organizer_id=other.id).count() == 1)
    if not unused:
        raise EventError("This email already belongs to another host account", "email", "email_taken", 409)
    db.session.delete(other)
    db.session.flush()
    db.session.expire_all()


def create_by_hash(payload, actor):
    """Hash staff open the account for a partner. The owner signs in with their email."""
    email = clean_email(payload.get("email"))
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"organizer-code:{email}"})
    _free_email(email)
    if not str(payload.get("name") or "").strip():
        raise EventError("Enter the name of the host", "name")
    if payload.get("verified") and not str(payload.get("waive") or "").strip():
        raise EventError("Write why you verify this host without documents and the fee", "waive")
    organizer = Organizer()
    db.session.add(organizer)
    db.session.flush()
    db.session.add(OrganizerMember(organizer_id=organizer.id, email=email, role="owner", session_version=1,
                                   name=_text(payload.get("contact_name"), 120, "contact_name", "Contact name")))
    log(organizer.id, "Hash", "Opened the account")
    db.session.flush()
    update_profile(organizer, {k: v for k, v in payload.items() if v not in (None, "")}, by_hash=True)
    if payload.get("verified"):
        return decide(organizer, "verify", None, actor, payload.get("waive"))
    organizer.email_sent = _invite(organizer, email, "owner", "The Hash team")
    return organizer


def add_member(organizer, inviter_name, payload):
    email, role = clean_email(payload.get("email")), _role(payload.get("role") or "referee")
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"organizer-code:{email}"})
    if OrganizerMember.query.filter_by(organizer_id=organizer.id).count() >= MAX_MEMBERS:
        raise EventError(f"A team can have at most {MAX_MEMBERS} people", "email")
    if OrganizerMember.query.filter_by(email=email, organizer_id=organizer.id).first():
        raise EventError("This person is already in this team", "email", "already_member", 409)
    _free_email(email)
    member = OrganizerMember(organizer_id=organizer.id, email=email, role=role, session_version=1,
                             name=_text(payload.get("name"), 120, "name", "Name"))
    db.session.add(member)
    db.session.commit()
    member.email_sent = _invite(organizer, email, role, inviter_name)
    return member


def _invite(organizer, email, role, inviter_name):
    return _send("organizer.team_invite", email, {
        "organizer": organizer.name or "A tournament host", "role": role, "inviter": inviter_name,
        "url": f"{workspace_url()}/login"}, {
        "name": "Team invite (tournament host)", "category": "transactional",
        "subject": "{{organizer}} added you to their tournament team",
        "preheader": "Sign in with this email address.",
        "blocks": [
            {"type": "heading", "text": "You can now help run tournaments", "level": 1},
            {"type": "text", "text": "{{inviter}} added you to {{organizer}} on Hash as {{role}}. Sign in with this email "
                                     "address. You get a code each time, so there is no password."},
            {"type": "button", "label": "Sign in", "url": "{{url}}"}]})


def _keep_an_owner(member):
    owners = (OrganizerMember.query.filter_by(organizer_id=member.organizer_id, role="owner").with_for_update().all())
    if member.role == "owner" and len(owners) < 2:
        raise EventError("The team needs at least one owner", "role", "last_owner", 409)


def update_member(organizer, member_id, patch):
    member = OrganizerMember.query.filter_by(id=member_id, organizer_id=organizer.id).with_for_update().first_or_404()
    if "role" in patch and _role(patch["role"]) != member.role:
        _keep_an_owner(member)
        member.role = patch["role"]
    if "name" in patch:
        member.name = _text(patch["name"], 120, "name", "Name")
    db.session.commit()
    return member


def remove_member(organizer, member_id):
    member = OrganizerMember.query.filter_by(id=member_id, organizer_id=organizer.id).with_for_update().first_or_404()
    _keep_an_owner(member)
    email = member.email
    db.session.delete(member)
    db.session.commit()
    return email
