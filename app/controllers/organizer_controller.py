"""/api/organizer: the workspace of an esports organizer in hash-dashboard (app/organizer)."""
from functools import wraps

from flask import Blueprint, g, jsonify, request

from app.controllers.event_controller import _entry_counts, _event_payload, _registration_payloads
from app.extension.extensions import db
from app.models.registration import Registration
from app.services import host_billing, host_settings, tournament_disputes, tournament_passes, tournament_sponsors
from app.services import event_service, organizer_accounts as accounts, organizer_tournaments as tournaments
from app.services import tournament_entries, tournament_notify, tournament_stages as stages
from app.services.cloudinary_event_service import CloudinaryEventImageService
from app.services.demo_mode import client_ip
from app.services.event_service import EventError, has_winners, sync_event_status
from app.services.kiosk_security import bearer_token
from app.services.tournament_engine_service import (
    clear_bracket, close_check_in, generate_single_elimination_bracket, locked_match, open_check_in, start_match,
)

bp_organizer = Blueprint("organizer", __name__, url_prefix="/api/organizer")
MAX_UPLOAD = 5 * 1024 * 1024


@bp_organizer.after_request
def private(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@bp_organizer.errorhandler(ValueError)
def bad_request(error):
    db.session.rollback()
    if isinstance(error, EventError):
        return jsonify(error.payload()), error.status
    return jsonify(error=str(error), field=None, code="invalid"), 400


DENIED = {"owner": "Only the owner can do this", "run": "Only an owner or manager can do this", "money": "Only the owner or finance can do this",
          "sponsors": "Only an owner, manager or finance can do this", "fees": "Only an owner, manager or finance can do this"}


def access(need="view", suspended_ok=False):
    """Signed in with a role that can do ``need`` (accounts.ROLES), or anyone in the team for need=None.
    A suspended organizer can still look, pay prizes and cancel."""
    def wrap(view):
        @wraps(view)
        def run(*args, **kwargs):
            try:
                found = accounts.member_from_token(bearer_token())
            except Exception:
                found = None
            if not found:
                return jsonify(error="Sign in again", field=None, code="signed_out"), 401
            g.member, g.organizer = found
            if need and need not in accounts.ROLES[g.member.role]:
                return jsonify(error=DENIED.get(need, "Your role cannot do this"), field=None, code="role"), 403
            if g.organizer.status == "suspended" and request.method != "GET" and not suspended_ok:
                return jsonify(error="Hash suspended this account. Contact Hash support.", field=None, code="suspended"), 403
            return view(*args, **kwargs)
        return run
    return wrap


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def note(action, event_id=None):
    accounts.log(g.organizer.id, g.member.name or g.member.email, action, event_id)
    db.session.commit()


def ok(status=200, **data):
    return jsonify(ok=True, **data), status


# ─── Account ──────────────────────────────────────────────────────────────────

@bp_organizer.post("/auth/code")
def auth_code():
    accounts.request_code(body().get("email"), client_ip())
    return ok(expires_in=accounts.CODE_MINUTES * 60, resend_in=accounts.RESEND_SECONDS)


@bp_organizer.post("/auth/verify")
def auth_verify():
    member = accounts.verify_code(body().get("email"), body().get("code"))
    return ok(token=accounts.issue_token(member))


@bp_organizer.post("/auth/sign-out-everywhere")
@access(None, suspended_ok=True)
def auth_sign_out():
    accounts.sign_out_everywhere(g.member)
    return ok()


def _me():
    return {"member": accounts.member_payload(g.member), "organizer": accounts.organizer_payload(g.organizer),
            "rules": host_settings.for_hosts()}


@bp_organizer.get("/me")
@access(None)
def me():
    return jsonify(_me()), 200


@bp_organizer.patch("/me")
@access(None, suspended_ok=True)
def patch_me():
    g.member.name = tournament_entries._text(body().get("name"), 120, "name", "Name")
    db.session.commit()
    return jsonify(_me()), 200


@bp_organizer.patch("/profile")
@access("owner")
def patch_profile():
    accounts.update_profile(g.organizer, request.get_json(silent=True))
    note("Changed the profile")
    return jsonify(_me()), 200


@bp_organizer.post("/apply")
@access("owner")
def post_apply():
    accounts.apply(g.organizer, bool(body().get("accept_terms")), g.member.email)
    note("Asked Hash to verify the account")
    return jsonify(_me()), 200


@bp_organizer.post("/upload")
@access("run")
def upload():
    """multipart: image, kind = banner | logo. Returns {url, public_id}."""
    image = request.files.get("image")
    if not image or not image.filename:
        raise EventError("Choose a picture", "image")
    image.stream.seek(0, 2)
    size = image.stream.tell()
    image.stream.seek(0)
    if size > MAX_UPLOAD:
        raise EventError("The picture can be at most 5 MB", "image")
    head = image.stream.read(12)
    image.stream.seek(0)
    if not (head.startswith((b"\xff\xd8\xff", b"\x89PNG")) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")):
        raise EventError("Use a JPG, PNG or WebP picture", "image")
    kind = request.form.get("kind", "banner")
    result = CloudinaryEventImageService.upload_event_banner(
        image, g.organizer.id, kind if kind in {"banner", "logo"} else "banner", logo=kind != "banner",
        owner="organizer")
    if not result["success"]:
        raise EventError("The picture could not be saved. Try again.", "image", "upload_failed", 502)
    return jsonify(url=result["url"], public_id=result["public_id"]), 200


@bp_organizer.get("/team")
@access()
def get_team():
    members = accounts.OrganizerMember.query.filter_by(organizer_id=g.organizer.id).order_by(
        accounts.OrganizerMember.created_at.asc()).all()
    return jsonify([accounts.member_payload(m) for m in members]), 200


@bp_organizer.post("/team")
@access("owner")
def post_team():
    member = accounts.add_member(g.organizer, g.member.name or g.member.email, body())
    note(f"Added {member.email} as {member.role}")
    return jsonify({**accounts.member_payload(member), "email_sent": member.email_sent}), 201


@bp_organizer.patch("/team/<int:member_id>")
@access("owner")
def patch_team(member_id):
    member = accounts.update_member(g.organizer, member_id, body())
    note(f"Changed {member.email} to {member.role}")
    return jsonify(accounts.member_payload(member)), 200


@bp_organizer.delete("/team/<int:member_id>")
@access("owner")
def delete_team(member_id):
    actor, organizer_id = g.member.name or g.member.email, g.organizer.id
    email = accounts.remove_member(g.organizer, member_id)
    accounts.log(organizer_id, actor, f"Removed {email}")
    db.session.commit()
    return ok()


@bp_organizer.get("/activity")
@access()
def get_activity():
    return jsonify(tournaments.activity_payload(g.organizer.id)), 200


# ─── Tournaments ──────────────────────────────────────────────────────────────

def _payload(event, counts=None):
    return {**_event_payload(event, counts), **tournaments.extra_payload(event)}


@bp_organizer.get("/tournaments")
@access(None)
def list_tournaments():
    items = event_service.list_events(tournaments.owned(g.organizer))
    counts, needs = _entry_counts([e.id for e in items]), tournaments.attention(items)
    return jsonify([{**_payload(e, counts), "attention": needs[e.id]} for e in items]), 200


@bp_organizer.post("/tournaments")
@access("run")
def post_tournament():
    event = tournaments.create(g.organizer, request.get_json(silent=True))
    note("Published the tournament" if event.status != "draft" else "Created the tournament", event.id)
    return jsonify(id=str(event.id)), 201


T = "/tournaments/<uuid:event_id>"


@bp_organizer.get(T)
@access()
def get_tournament(event_id):
    event = tournaments.find(g.organizer, event_id)
    if sync_event_status(event):
        db.session.commit()
    if event.status == "draft":
        host_billing.check_open_orders(event_id=event.id)
    return jsonify({
        "event": _payload(event),
        "registrations": _registration_payloads(event_id),
        "matches": tournaments.matches_payload(event),
        "stages": stages.stages_payload(event),
        "standings": tournament_entries.standings(event),
        "winners": tournaments.prizes_payload(event, "money" in accounts.ROLES[g.member.role]),
        "announcements": tournaments.announcements_payload(event),
        "disputes": tournament_disputes.of_event(event_id),
        "sponsors": tournament_sponsors.of_event(event_id) if "sponsors" in accounts.ROLES[g.member.role] else [],
        "platform": host_billing.platform_payload(g.organizer, event),
        "activity": tournaments.activity_payload(g.organizer.id, event_id),
    }), 200


@bp_organizer.patch(T)
@access("run")
def patch_tournament(event_id):
    before = tournaments.find(g.organizer, event_id).status
    event = tournaments.update(g.organizer, event_id, request.get_json(silent=True))
    note("Published the tournament" if before == "draft" and event.status != "draft" else "Changed the tournament", event.id)
    return jsonify(_payload(event)), 200


@bp_organizer.post(T + "/duplicate")
@access("run")
def post_duplicate(event_id):
    event = tournaments.duplicate(g.organizer, event_id)
    note(f"Copied {event.title}", event.id)
    return jsonify(id=str(event.id)), 201


@bp_organizer.post(T + "/cancel")
@access("run", suspended_ok=True)
def post_cancel(event_id):
    event, changed = event_service.cancel_event(tournaments.owned(g.organizer), event_id, body().get("reason"))
    if changed:
        tournament_notify.canceled(event)
        note("Canceled the tournament", event.id)
    return ok()


@bp_organizer.delete(T)
@access("run")
def delete_tournament(event_id):
    title = tournaments.find(g.organizer, event_id).title
    event_service.delete_draft(tournaments.owned(g.organizer), event_id)
    note(f"Deleted the draft {title}")
    return ok()


@bp_organizer.post(T + "/announcements")
@access("run")
def post_announcement(event_id):
    event = tournaments.find(g.organizer, event_id)
    message = tournaments.announce(event, body().get("body"))
    tournament_notify.announcement(event, message)
    note("Sent a message to all teams", event.id)
    return ok(201)


# ─── Entries ──────────────────────────────────────────────────────────────────

@bp_organizer.post(T + "/registrations")
@access("run")
def post_registration(event_id):
    event = tournaments.find(g.organizer, event_id)
    reg = tournament_entries.add_walk_in(event, body())
    if reg.status == "confirmed" and reg.contact_email:
        tournament_passes.send(event, [reg])
    note("Added a team", event_id)
    return jsonify(id=str(reg.id)), 201


@bp_organizer.post(T + "/registrations/decide")
@access("run")
def decide_registrations(event_id):
    event = tournaments.find(g.organizer, event_id)
    accept = bool(body().get("accept"))
    teams = tournaments.decide(event, body().get("registration_ids"), accept)
    regs = Registration.query.filter(Registration.event_id == event.id, Registration.team_id.in_(teams)).all()
    if accept:
        tournament_passes.send(event, regs)
    for team_id in teams:
        tournament_notify.entry_decided(event, team_id, accept)
    if teams:
        note(f"{'Accepted' if accept else 'Refused'} {len(teams)} entr{'ies' if len(teams) > 1 else 'y'}", event_id)
    return ok(changed=len(teams))


@bp_organizer.patch(T + "/registrations/<uuid:registration_id>")
@access("results")
def patch_registration(event_id, registration_id):
    patch = body()
    if "run" not in accounts.ROLES[g.member.role] and set(patch) - {"checked_in", "notes"}:
        raise EventError("Only an owner or manager can do this", code="role", status=403)
    event = tournaments.find(g.organizer, event_id)
    if patch.get("status") == "canceled" and has_winners(event.id):
        raise EventError("The results are published, so entries can no longer change", code="completed", status=409)
    reg = tournament_entries.update_entry(event, registration_id, patch)
    if patch.get("status") == "canceled":
        tournament_notify.entry_decided(event, reg.team_id, False)
        note("Removed a team", event_id)
    return ok()


@bp_organizer.patch(T + "/registrations/<uuid:registration_id>/payment")
@access("fees")
def patch_payment(event_id, registration_id):
    event, status = tournaments.find(g.organizer, event_id), body().get("payment_status")
    reg = tournament_entries.set_payment(event, registration_id, status)
    if status == "paid":
        tournament_passes.send(event, [reg])
    note(f"Marked an entry fee as {status}", event_id)
    return ok()


@bp_organizer.post(T + "/check-in/<any(open,close):action>")
@access("results")
def post_check_in(event_id, action):
    event = tournaments.find(g.organizer, event_id)
    (open_check_in if action == "open" else close_check_in)(event)
    note(f"{'Opened' if action == 'open' else 'Closed'} check-in", event_id)
    return ok()


# ─── Knockout ─────────────────────────────────────────────────────────────────

@bp_organizer.post(T + "/bracket")
@access("run")
def post_bracket(event_id):
    event, options = tournaments.find(g.organizer, event_id), body()
    bracket = generate_single_elimination_bracket(event, **{
        k: bool(options.get(k)) for k in ("require_check_in", "force", "shuffle")})
    tournament_notify.bracket_ready(event, [m for r in bracket["rounds"] for m in r["matches"]])
    note("Made the bracket", event_id)
    return ok(201)


@bp_organizer.delete(T + "/bracket")
@access("run")
def delete_bracket(event_id):
    clear_bracket(tournament_entries.lock_event(tournaments.find(g.organizer, event_id)))
    note("Cleared the bracket", event_id)
    return ok()


@bp_organizer.post(T + "/rounds/<int:round_number>/schedule")
@access("run")
def post_schedule(event_id, round_number):
    tournaments.schedule_round(tournaments.find(g.organizer, event_id), round_number, body())
    note(f"Scheduled round {round_number}", event_id)
    return ok()


@bp_organizer.patch(T + "/matches/<uuid:match_id>")
@access("results")
def patch_match(event_id, match_id):
    event = tournaments.find(g.organizer, event_id)
    tournaments.update_match(event, locked_match(event_id, match_id), body())
    return ok()


@bp_organizer.post(T + "/matches/<uuid:match_id>/room")
@access("results")
def release_match_room(event_id, match_id):
    event = tournaments.find(g.organizer, event_id)
    match = locked_match(event_id, match_id)
    tournaments.release_match(event, match)
    tournament_notify.room_open(event, [match.team_a_id, match.team_b_id],
                                f"round {match.round_number} match {match.match_number}", match.room_id, match.room_password)
    note(f"Opened the room of round {match.round_number} match {match.match_number}", event_id)
    return ok()


@bp_organizer.post(T + "/matches/<uuid:match_id>/start")
@access("results")
def post_start(event_id, match_id):
    start_match(tournaments.find(g.organizer, event_id), locked_match(event_id, match_id))
    return ok()


@bp_organizer.post(T + "/matches/<uuid:match_id>/result")
@access("results")
def post_result(event_id, match_id):
    """Also settles an open dispute of this match."""
    event = tournaments.find(g.organizer, event_id)
    match = locked_match(event_id, match_id)
    tournaments.match_result(event, match, body())
    note(f"Entered the result of round {match.round_number} match {match.match_number}", event_id)
    return ok()


# ─── Groups and lobbies ───────────────────────────────────────────────────────

@bp_organizer.post(T + "/stages")
@access("run")
def post_stage(event_id):
    stage = stages.create_stage(tournaments.find(g.organizer, event_id), body())
    note(f"Drew the teams for {stage.name}", event_id)
    return jsonify(id=str(stage.id)), 201


@bp_organizer.delete(T + "/stages/<uuid:stage_id>")
@access("run")
def delete_stage(event_id, stage_id):
    stages.delete_stage(tournaments.find(g.organizer, event_id), stage_id, request.args.get("force") == "1")
    note("Removed a stage", event_id)
    return ok()


@bp_organizer.patch(T + "/stages/<uuid:stage_id>/teams/<uuid:registration_id>")
@access("run")
def patch_stage_team(event_id, stage_id, registration_id):
    stages.move_team(tournaments.find(g.organizer, event_id), stage_id, registration_id, body().get("group_number"))
    note("Moved a team to another group", event_id)
    return ok()


@bp_organizer.post(T + "/stages/<uuid:stage_id>/lobbies")
@access("run")
def post_lobbies(event_id, stage_id):
    stages.add_lobbies(tournaments.find(g.organizer, event_id), stage_id, body())
    note("Added matches", event_id)
    return ok(201)


@bp_organizer.patch(T + "/lobbies/<uuid:lobby_id>")
@access("results")
def patch_lobby(event_id, lobby_id):
    stages.update_lobby(tournaments.find(g.organizer, event_id), lobby_id, body())
    return ok()


@bp_organizer.delete(T + "/lobbies/<uuid:lobby_id>")
@access("run")
def delete_lobby(event_id, lobby_id):
    stages.delete_lobby(tournaments.find(g.organizer, event_id), lobby_id)
    note("Removed a match", event_id)
    return ok()


@bp_organizer.post(T + "/lobbies/<uuid:lobby_id>/room")
@access("results")
def release_lobby_room(event_id, lobby_id):
    event = tournaments.find(g.organizer, event_id)
    lobby, teams, label = stages.release_lobby(event, lobby_id)
    tournament_notify.room_open(event, teams, label, lobby.room_id, lobby.room_password)
    note(f"Opened the room of {label}", event_id)
    return ok()


@bp_organizer.put(T + "/lobbies/<uuid:lobby_id>/results")
@access("results")
def put_lobby_results(event_id, lobby_id):
    lobby = stages.save_lobby_results(tournaments.find(g.organizer, event_id), lobby_id, body().get("results"),
                                      bool(body().get("force")))
    note(f"{'Entered' if lobby.results_at else 'Cleared'} the results of "
         f"{stages.group_name(lobby.group_number)} match {lobby.match_number}", event_id)
    return ok()


# ─── Results and prizes ───────────────────────────────────────────────────────

@bp_organizer.post(T + "/winners")
@access("run")
def post_winners(event_id):
    event = tournaments.find(g.organizer, event_id)
    first_time, winners = not has_winners(event.id), body().get("winners")
    event = tournaments.publish(event, winners)
    if first_time:
        tournament_notify.results(event, {str(w["team_id"]).lower(): int(w["rank"]) for w in winners})
    note("Published the results" if first_time else "Corrected the results", event_id)
    return ok(201)


@bp_organizer.patch(T + "/prizes/<int:rank>")
@access("fees", suspended_ok=True)
def patch_prize(event_id, rank):
    winner = tournaments.set_prize_paid(tournaments.find(g.organizer, event_id), rank, body())
    note(f"Marked the prize for #{rank} as {'paid' if winner.prize_paid_at else 'not paid'}", event_id)
    return ok()
