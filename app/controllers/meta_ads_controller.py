"""Meta ads for cafes: connect a Facebook ad account, boost Instagram posts, follow campaigns.

Same access as the Instagram page: the cafe owner, or staff holding `account.manage`, for that
cafe only. Lives under the Instagram URL because ads boost the cafe's Instagram posts.
"""
from flask import Blueprint, request

from app.controllers.instagram_controller import _actor, _auth_error, _body, _instagram_error, _ok
from app.services import meta_ads_service as ads
from app.services.instagram_service import InstagramError
from app.services.kiosk_security import KioskError

bp_meta_ads = Blueprint('meta_ads', __name__, url_prefix='/api/vendors/<int:vendor_id>/instagram/ads')
bp_meta_ads.register_error_handler(InstagramError, _instagram_error)
bp_meta_ads.register_error_handler(KioskError, _auth_error)


@bp_meta_ads.get('')
def get_status(vendor_id):
    _actor(vendor_id)
    return _ok(ads.status(vendor_id))


@bp_meta_ads.post('/connect-url')
def post_connect_url(vendor_id):
    actor = _actor(vendor_id)
    return _ok({'url': ads.connect_url(vendor_id, actor)})


@bp_meta_ads.post('/connect')
def post_connect(vendor_id):
    actor = _actor(vendor_id)
    body = _body()
    return _ok(ads.connect(vendor_id, actor, body.get('code'), body.get('state')))


@bp_meta_ads.put('/settings')
def put_settings(vendor_id):
    _actor(vendor_id)
    body = _body()
    return _ok(ads.save_settings(vendor_id, body.get('ad_account_id'), body.get('page_id')))


@bp_meta_ads.delete('')
def delete_connection(vendor_id):
    _actor(vendor_id)
    ads.disconnect(vendor_id)
    return _ok({'connected': False})


@bp_meta_ads.get('/campaigns')
def get_campaigns(vendor_id):
    _actor(vendor_id)
    return _ok(ads.campaigns(vendor_id, request.args.get('days', 7, type=int)))


@bp_meta_ads.post('/campaigns/<campaign_id>/status')
def post_campaign_status(vendor_id, campaign_id):
    _actor(vendor_id)
    return _ok(ads.set_campaign_status(vendor_id, campaign_id, _body().get('status')))


@bp_meta_ads.get('/boost-options')
def get_boost_options(vendor_id):
    _actor(vendor_id)
    return _ok(ads.boost_options(vendor_id, request.args.get('media_id')))


@bp_meta_ads.post('/boosts')
def post_boost(vendor_id):
    actor = _actor(vendor_id)
    return _ok(ads.create_boost(vendor_id, actor, _body()), 201)


def register_meta_ads(app):
    app.register_blueprint(bp_meta_ads)
