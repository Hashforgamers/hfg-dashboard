"""What an organizer proves to Hash before it can publish: a paid fee, PAN, an ID proof and, for a college, its committee.

Aadhaar is never required and never stored in full. UIDAI lets a private company keep only the last 4 digits, asks for
consent and wants another ID to be accepted instead. Every file is removed as soon as Hash has checked it.
"""
import base64
import os
import re
import secrets
from datetime import timedelta

from app.extension.extensions import db
from app.models.host_platform import OrganizerDocument, TournamentPayment
from app.models.organizer import Organizer, OrganizerMember
from app.services import host_billing, host_secrets, host_settings
from app.services.event_service import EventError
from app.services.tournament_entries import _now, _text

MAX_FILE = 5 * 1024 * 1024
KINDS = {"pan": "PAN", "id_proof": "ID proof", "committee_letter": "committee letter"}
ID_TYPES = {"aadhaar", "passport", "driving_licence", "voter_id"}
OPEN = {"draft", "rejected"}
PAN = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")
IFSC = re.compile(r"[A-Z]{4}0[A-Z0-9]{6}")
UPI = re.compile(r"[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9.]{1,63}")
# Anyone can open an address here, so it proves nothing about a college.
FREE_MAIL = re.compile(r"@(gmail|googlemail|yahoo|ymail|outlook|hotmail|live|msn|icloud|me|aol|proton|protonmail|zoho|zohomail|"
                       r"rediffmail|mail|gmx|yandex|tutanota|fastmail)\.[a-z.]+$")


def _iso(value):
    return value.isoformat() if value else None


def _mime(head):
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    raise EventError("Use a PDF, JPG or PNG file", "file")


def _number(kind, id_type, value):
    value = re.sub(r"\s", "", str(value or "")).upper()
    if kind == "pan":
        if not PAN.fullmatch(value):
            raise EventError("Enter the PAN, like ABCDE1234F", "number")
    elif kind == "id_proof" and id_type == "aadhaar":
        if not re.fullmatch(r"\d{4}", value):
            raise EventError("Enter only the last 4 digits of the Aadhaar number", "number")
    elif kind == "id_proof":
        if not re.fullmatch(r"[A-Z0-9/-]{5,24}", value):
            raise EventError("Enter the number on the document", "number")
    else:
        return None
    return host_secrets.seal_json(value)


def clean_account(value):
    """{name, upi} or {name, account, ifsc} of whoever receives money."""
    value = value if isinstance(value, dict) else {}
    out = {"name": _text(value.get("name"), 120, "name", "Name on the account", required=True)}
    upi = str(value.get("upi") or "").strip()
    account, ifsc = re.sub(r"[\s-]", "", str(value.get("account") or "")), str(value.get("ifsc") or "").strip().upper()
    if not (upi or account or ifsc):
        raise EventError("Enter a UPI ID or a bank account", "upi")
    if upi:
        if not UPI.fullmatch(upi):
            raise EventError("Enter a UPI ID like name@bank", "upi")
        out["upi"] = upi
    if account or ifsc:
        if not re.fullmatch(r"\d{9,18}", account):
            raise EventError("An account number has 9 to 18 digits", "account")
        if not IFSC.fullmatch(ifsc):
            raise EventError("Enter the 11 character IFSC code", "ifsc")
        out.update(account=account, ifsc=ifsc)
    return out


def payment_details(organizer):
    """Where players pay this college, once Hash accepted it."""
    return host_secrets.unseal_json(organizer.payment_details) if organizer.payment_set_at else None


def fee_paid(organizer_id):
    return TournamentPayment.query.filter_by(organizer_id=organizer_id, purpose="verification", status="paid").first()


def documents(organizer_id):
    return {d.kind: d for d in OrganizerDocument.query.filter_by(organizer_id=organizer_id)}


def needed(organizer):
    return ["pan", "id_proof"] + (["committee_letter"] if organizer.kind == "college" else [])


def _fee(organizer):
    return 0 if organizer.fee_free else host_settings.get()["verification_fee"]


def steps_left(organizer):
    """Machine names of what is open before the organizer can ask Hash to verify it."""
    docs = documents(organizer.id)
    out = [k for k in needed(organizer) if k not in docs or docs[k].status == "rejected"]
    if organizer.kind == "college" and not organizer.committee_confirmed_at:
        out.append("committee")
    if _fee(organizer) and not fee_paid(organizer.id):
        out.append("fee")
    return out


def payload(organizer, for_hash=False):
    paid = fee_paid(organizer.id)
    docs = []
    for kind, d in documents(organizer.id).items():
        docs.append({"id": str(d.id), "kind": kind, "id_type": d.id_type, "file_name": d.file_name, "status": d.status,
                     "note": d.note, "uploaded_at": _iso(d.created_at), "has_file": d.content is not None,
                     **({"reviewed_by": d.reviewed_by, "reviewed_at": _iso(d.reviewed_at)} if for_hash else {})})
    return {"fee": _fee(organizer), "fee_paid_at": _iso(paid.paid_at) if paid else None,
            "documents": docs, "needed": needed(organizer), "left": steps_left(organizer),
            "committee": {"name": organizer.committee_name, "role": organizer.committee_role, "email": organizer.committee_email,
                          "asked_at": _iso(organizer.committee_asked_at), "confirmed_at": _iso(organizer.committee_confirmed_at), "terms": organizer.committee_terms},
            "payment": {"details": host_secrets.unseal_json(organizer.payment_details), "set_at": _iso(organizer.payment_set_at),
                        **({"set_by": organizer.payment_set_by} if for_hash else {})}}


def _open(organizer, also=()):
    organizer = Organizer.query.filter_by(id=organizer.id).populate_existing().with_for_update().one()
    if organizer.status not in OPEN and organizer.status not in also:
        raise EventError("Hash is checking these details or has already verified them", code="locked", status=409)
    return organizer


def upload(organizer, kind, file, id_type, number, consent):
    if kind not in KINDS:
        raise EventError("Choose which document this is", "kind")
    id_type = str(id_type or "") if kind == "id_proof" else None
    if kind == "id_proof" and id_type not in ID_TYPES:
        raise EventError("Choose the kind of ID", "id_type")
    if not consent:
        raise EventError("Allow Hash to use this document for the check", "consent")
    number = _number(kind, id_type, number)
    content = file.stream.read(MAX_FILE + 1) if file and file.filename else b""
    if not content:
        raise EventError("Choose a file", "file")
    if len(content) > MAX_FILE:
        raise EventError("The file can be at most 5 MB", "file")
    mime = _mime(content[:8])
    organizer = _open(organizer)
    OrganizerDocument.query.filter_by(organizer_id=organizer.id, kind=kind).delete()
    db.session.add(OrganizerDocument(organizer_id=organizer.id, kind=kind, id_type=id_type, number=number, mime=mime,
                                     file_name=_text(file.filename, 1000, "file", "File name")[-160:],
                                     content=host_secrets.seal(content)))
    db.session.commit()


def start_fee(organizer):
    fee = _fee(organizer)
    host_billing.check_open_orders(organizer_id=organizer.id, purpose="verification")
    if not fee or fee_paid(organizer.id):
        raise EventError("The fee is already paid", code="already_paid", status=409)
    return host_billing.start("verification", fee, organizer, description="Host verification")


# ─── College committee ────────────────────────────────────────────────────────

def ask_committee(organizer, value):
    """Emails a faculty member a link to confirm that the college knows about its tournaments."""
    from app.services.organizer_accounts import _send, clean_email, workspace_url
    name = _text(value.get("name"), 120, "name", "Name", required=True)
    role = _text(value.get("role"), 120, "role", "Position", required=True)
    try:
        email = clean_email(value.get("email"))
    except EventError as error:
        error.field = "email"
        raise
    if FREE_MAIL.search(email) and os.getenv("COLLEGE_ANY_EMAIL") != "1":
        raise EventError("Use the official email of the college, not a personal one like Gmail", "email", "not_official")
    # A college that was verified before this step existed asks for it later, when it wants to charge for entry.
    organizer = _open(organizer, also=() if organizer.committee_confirmed_at else ("verified",))
    if organizer.kind != "college":
        raise EventError("Only a college needs this", code="not_college", status=409)
    if OrganizerMember.query.filter_by(email=email).first():
        raise EventError("Use the email of a faculty member who is not in your team here", "email")
    if organizer.committee_asked_at and organizer.committee_asked_at > _now() - timedelta(minutes=2):
        raise EventError("An email was just sent. Wait 2 minutes before sending another.", "email", "too_soon", 429)
    organizer.committee_name, organizer.committee_role, organizer.committee_email = name, role, email
    organizer.committee_token, organizer.committee_confirmed_at = secrets.token_urlsafe(32), None
    organizer.committee_asked_at = _now()
    db.session.commit()
    sent = _send("organizer.committee", email, {
        "name": name, "college": organizer.name or "Your college", "person": organizer.contact_name or "A student",
        "url": f"{workspace_url()}/approval/{organizer.committee_token}"}, {
        "name": "College approval (tournament host)", "category": "transactional",
        "subject": "Please confirm: {{college}} wants to host esports tournaments",
        "preheader": "{{person}} named you as the committee contact.",
        "blocks": [
            {"type": "heading", "text": "Does the college approve this?", "level": 1},
            {"type": "text", "text": "Hello {{name}},\n\n{{person}} asked to host esports tournaments on Hash in the name of "
                                     "{{college}} and named you as the person who can approve it.\n\nOn the page you read "
                                     "the terms for colleges and enter the college account that players pay entry fees to. "
                                     "Hash never receives that money.\n\nIf you did not expect this, open the page and refuse, or ignore this email."},
            {"type": "button", "label": "Read and decide", "url": "{{url}}"}]})
    if not sent:
        organizer.committee_asked_at = None
        db.session.commit()
        raise EventError("The email could not be sent. Try again in a minute.", "email", "mail_failed", 502)


def find_approval(token):
    return Organizer.query.filter(Organizer.committee_token == str(token or ""), Organizer.committee_token.isnot(None)).first_or_404()


def answer_approval(token, value):
    """{accept, terms, payment}. The terms and the account come from the committee, never from the student team."""
    from app.services.organizer_accounts import TERMS, log
    organizer = Organizer.query.filter_by(id=find_approval(token).id).populate_existing().with_for_update().one()
    if organizer.committee_confirmed_at:
        return organizer
    if value.get("accept"):
        if not value.get("terms"):
            raise EventError("Accept the terms for colleges", "terms")
        if value.get("payment"):
            organizer.payment_details = host_secrets.seal_json(clean_account(value["payment"]))
            organizer.payment_set_at = organizer.payment_set_by = None
        organizer.committee_confirmed_at, organizer.committee_terms = _now(), TERMS
        log(organizer.id, organizer.committee_email, "Confirmed for the college and accepted the terms")
    else:
        log(organizer.id, organizer.committee_email, "Said that the college does not approve")
        organizer.committee_token = organizer.committee_asked_at = None
    db.session.commit()
    return organizer


# ─── Hash staff ───────────────────────────────────────────────────────────────

def set_payment_details(organizer_id, value, actor):
    """Hash checks what the committee entered, or types what it sent from the college email. Empty takes them away."""
    organizer = Organizer.query.filter_by(id=organizer_id).with_for_update().first_or_404()
    if not value:
        organizer.payment_details = organizer.payment_set_at = organizer.payment_set_by = None
    else:
        if organizer.kind != "college":
            raise EventError("Only a college can take entry fees", code="not_college", status=409)
        if not organizer.committee_confirmed_at:
            raise EventError("The college committee has to accept the terms first", code="not_confirmed", status=409)
        organizer.payment_details = host_secrets.seal_json(clean_account(value))
        organizer.payment_set_at, organizer.payment_set_by = _now(), actor[:160]
    db.session.commit()
    return organizer


def read_document(organizer_id, document_id):
    d = OrganizerDocument.query.filter_by(id=document_id, organizer_id=organizer_id).first_or_404()
    content = host_secrets.unseal(d.content)
    if content is None and d.content is not None:
        raise EventError("This file cannot be opened with the current key", code="no_file", status=410)
    return {"mime": d.mime, "file_name": d.file_name, "number": host_secrets.unseal_json(d.number),
            "content": base64.b64encode(content).decode() if content else None}


def review_document(organizer_id, document_id, accept, note, actor):
    d = OrganizerDocument.query.filter_by(id=document_id, organizer_id=organizer_id).with_for_update().first_or_404()
    note = _text(note, 500, "note", "Reason")
    if not accept and not note:
        raise EventError("Write what is wrong. The host sees it.", "note")
    d.status, d.note = "accepted" if accept else "rejected", None if accept else note
    d.reviewed_by, d.reviewed_at = actor[:160], _now()
    d.content = None  # checked, so there is no reason to keep a copy of anyone's papers
    db.session.commit()
    return d


def open_checks(organizer):
    """Sentences for Hash staff: why this organizer cannot be verified yet."""
    docs = documents(organizer.id)
    out = [f"The {KINDS[k]} is missing" if k not in docs else f"The {KINDS[k]} is not accepted yet"
           for k in needed(organizer) if k not in docs or docs[k].status != "accepted"]
    if organizer.kind == "college" and not organizer.committee_confirmed_at:
        out.append("The college has not confirmed from its official email")
    if _fee(organizer) and not fee_paid(organizer.id):
        out.append("The verification fee is not paid")
    return out
