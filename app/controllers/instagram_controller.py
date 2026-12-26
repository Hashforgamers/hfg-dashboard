"""Instagram for cafes: connect, overview, posts, comments and DMs.

Cafe owner token, or a staff access token holding `account.manage`, for that cafe only.
"""
import click
import jwt
from flask import Blueprint, current_app, jsonify, request
from flask.cli import with_appcontext

from app.services import instagram_growth as growth
from app.services import instagram_service as ig
from app.services.kiosk_security import KioskError, bearer_token, check_scope, vendor_identity

bp_instagram = Blueprint('instagram', __name__, url_prefix='/api/vendors/<int:vendor_id>/instagram')
PERMISSION = 'account.manage'
UPLOAD_LIMIT = 110 * 1024 * 1024


def _actor(vendor_id):
    token = bearer_token()
    identity = vendor_identity(token, permission=PERMISSION)
    check_scope(identity, vendor_id)
    claims = jwt.decode(token, current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                        options={'verify_sub': False, 'require': ['exp', 'sub']})
    staff = claims.get('staff') or {}
    return str(staff.get('name') or staff.get('id') or 'Owner')[:80]


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _ok(payload, status=200):
    response = jsonify(payload)
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Authorization')
    return response, status


@bp_instagram.errorhandler(ig.InstagramError)
def _instagram_error(error):
    return _ok({'error': error.message, 'code': error.code}, error.status)


@bp_instagram.errorhandler(KioskError)
def _auth_error(error):
    messages = {'token_expired': 'Your session expired. Please sign in again.',
                'permission_denied': 'Ask the cafe owner for Settings access to manage Instagram.'}
    return _ok({'error': messages.get(error.error_code, 'Please sign in again.'), 'code': error.error_code}, error.code)


@bp_instagram.get('')
def get_status(vendor_id):
    _actor(vendor_id)
    return _ok(ig.status(vendor_id))


@bp_instagram.post('/connect-url')
def post_connect_url(vendor_id):
    actor = _actor(vendor_id)
    return _ok({'url': ig.connect_url(vendor_id, actor)})


def _state_purpose(state):
    try:
        return jwt.decode(state or '', current_app.config['JWT_SECRET_KEY'], algorithms=['HS256'],
                          options={'verify_exp': False}).get('purpose')
    except jwt.InvalidTokenError:
        return None


@bp_instagram.post('/connect')
def post_connect(vendor_id):
    actor = _actor(vendor_id)
    body = _body()
    # Meta ads sign in with Facebook but come back to the same Instagram page.
    if _state_purpose(body.get('state')) == 'meta_ads_connect':
        from app.services import meta_ads_service
        return _ok({'ads': meta_ads_service.connect(vendor_id, actor, body.get('code'), body.get('state'))})
    try:
        return _ok(ig.connect(vendor_id, actor, body.get('code'), body.get('state')))
    except ig.InstagramError as error:
        current_app.logger.warning('Instagram connect failed vendor=%s code=%s: %s', vendor_id, error.code, error.message)
        raise


@bp_instagram.delete('')
def delete_connection(vendor_id):
    _actor(vendor_id)
    ig.disconnect(vendor_id)
    return _ok({'connected': False})


@bp_instagram.get('/insights')
def get_insights(vendor_id):
    _actor(vendor_id)
    return _ok(ig.insights(vendor_id, request.args.get('days', 7, type=int)))


@bp_instagram.get('/growth')
def get_growth(vendor_id):
    _actor(vendor_id)
    return _ok(growth.growth(vendor_id, request.args.get('days', 7, type=int)))


@bp_instagram.get('/media')
def get_media(vendor_id):
    _actor(vendor_id)
    return _ok(ig.media(vendor_id, request.args.get('after'), request.args.get('limit', 24, type=int)))


@bp_instagram.get('/media/<media_id>/insights')
def get_media_insights(vendor_id, media_id):
    _actor(vendor_id)
    return _ok(ig.media_insights(vendor_id, media_id))


@bp_instagram.get('/content')
def get_content(vendor_id):
    _actor(vendor_id)
    return _ok({'items': ig.content_performance(vendor_id, request.args.get('limit', 12, type=int))})


@bp_instagram.get('/stories')
def get_stories(vendor_id):
    _actor(vendor_id)
    return _ok({'items': ig.stories(vendor_id)})


@bp_instagram.get('/media/<media_id>/comments')
def get_media_comments(vendor_id, media_id):
    _actor(vendor_id)
    return _ok({'items': ig.comments(vendor_id, media_id)})


@bp_instagram.get('/comments')
def get_recent_comments(vendor_id):
    _actor(vendor_id)
    return _ok({'items': ig.recent_comments(vendor_id)})


@bp_instagram.post('/comments/<comment_id>/replies')
def post_reply(vendor_id, comment_id):
    _actor(vendor_id)
    return _ok(ig.reply_comment(vendor_id, comment_id, _body().get('message')), 201)


@bp_instagram.post('/comments/<comment_id>/hide')
def post_hide(vendor_id, comment_id):
    _actor(vendor_id)
    return _ok(ig.hide_comment(vendor_id, comment_id, bool(_body().get('hide', True))))


@bp_instagram.delete('/comments/<comment_id>')
def delete_comment(vendor_id, comment_id):
    _actor(vendor_id)
    return _ok(ig.delete_comment(vendor_id, comment_id))


@bp_instagram.get('/conversations')
def get_conversations(vendor_id):
    _actor(vendor_id)
    return _ok({'items': ig.conversations(vendor_id)})


@bp_instagram.get('/conversations/<conversation_id>')
def get_conversation(vendor_id, conversation_id):
    _actor(vendor_id)
    return _ok(ig.conversation(vendor_id, conversation_id))


@bp_instagram.post('/conversations/<conversation_id>/messages')
def post_message(vendor_id, conversation_id):
    _actor(vendor_id)
    body = _body()
    thread = ig.conversation(vendor_id, conversation_id)
    recipient = (thread.get('customer') or {}).get('id')
    if not recipient:
        raise ig.InstagramError('This conversation has no customer to reply to.', 409, 'no_recipient')
    if not thread['can_reply']:
        raise ig.InstagramError('Instagram only allows a reply within 24 hours of the customer\'s last message.', 409, 'outside_window')
    return _ok(ig.send_message(vendor_id, recipient, body.get('message')), 201)


@bp_instagram.get('/posts')
def get_posts(vendor_id):
    _actor(vendor_id)
    return _ok({'items': ig.recent_posts(vendor_id)})


@bp_instagram.post('/posts')
def post_create(vendor_id):
    actor = _actor(vendor_id)
    if (request.content_length or 0) > UPLOAD_LIMIT:
        raise ig.InstagramError('Keep the upload under 100 MB.', 413, 'too_big')
    result = ig.create_post(vendor_id, actor, request.form.get('kind', 'image'), request.form.get('caption', ''),
                            request.files.getlist('files'), request.form.get('client_id'))
    return _ok(result, 201 if result['status'] == 'published' else 202)


@bp_instagram.get('/posts/<post_id>')
def get_post(vendor_id, post_id):
    _actor(vendor_id)
    result = ig.advance_post(vendor_id, post_id)
    if result['status'] == 'published':
        growth.forget(vendor_id)
    return _ok(result)


@bp_instagram.get('/quota')
def get_quota(vendor_id):
    _actor(vendor_id)
    return _ok(ig.publishing_quota(vendor_id))


@click.command('instagram-refresh-tokens')
@with_appcontext
def refresh_tokens_command():
    """Renew cafe Instagram tokens now. The service also does this by itself every 6 hours."""
    click.echo(ig.refresh_due_tokens())


# Anyone can tap a cafe's Instagram link, so this one route takes no login. It only adds to that
# cafe's tap count (once per visitor a day, capped) and answers the same whether or not it counted.
bp_instagram_link = Blueprint('instagram_link', __name__)


@bp_instagram_link.post('/api/public/instagram-link/<int:vendor_id>/taps')
def post_link_tap(vendor_id):
    body = _body()
    try:
        growth.record_tap(vendor_id, body.get('source'), body.get('visitor'))
    except Exception:  # noqa: BLE001 - counting must never get in a customer's way
        growth.db.session.rollback()
        current_app.logger.warning('Instagram link tap not counted for vendor %s', vendor_id)
    return '', 204


def register_instagram(app):
    app.register_blueprint(bp_instagram)
    app.register_blueprint(bp_instagram_link)
    app.cli.add_command(refresh_tokens_command)
    ig.start_refresh_worker(app)
