"""The cafe's about text and social links. Set CAFE_TEST_DATABASE_URL to a disposable PostgreSQL DB for the API part."""
import os
import sys
import time
import uuid
from pathlib import Path

import jwt
import pytest
from sqlalchemy import create_engine, text

from app.services import form_validation
from app.services.cafe_public_profile import clean_about, clean_link

URL = os.getenv('CAFE_TEST_DATABASE_URL', '')
SQL = Path(__file__).resolve().parents[1] / 'sql/20261229_cafe_public_profile.sql'


@pytest.mark.parametrize('platform, value, link', [
    ('instagram', '@ace.arena', 'https://www.instagram.com/ace.arena'),
    ('instagram', 'instagram.com/ace.arena/?igsh=abc', 'https://www.instagram.com/ace.arena'),
    ('whatsapp', '98200 12345', 'https://wa.me/919820012345'),
    ('whatsapp', '+91 98200-12345', 'https://wa.me/919820012345'),
    ('whatsapp', 'https://wa.me/919820012345?text=hi', 'https://wa.me/919820012345'),
    ('whatsapp', 'https://api.whatsapp.com/send?phone=919820012345', 'https://wa.me/919820012345'),
    ('whatsapp', 'https://chat.whatsapp.com/AbCdEf12345', 'https://chat.whatsapp.com/AbCdEf12345'),
    ('whatsapp', 'https://whatsapp.com/channel/0029VaAbCd', 'https://whatsapp.com/channel/0029VaAbCd'),
    ('youtube', '@AceArena', 'https://www.youtube.com/@AceArena'),
    ('youtube', 'https://m.youtube.com/channel/UC123-ab/videos', 'https://www.youtube.com/channel/UC123-ab'),
    ('facebook', 'https://m.facebook.com/acearena/', 'https://www.facebook.com/acearena'),
    ('facebook', 'https://www.facebook.com/profile.php?id=1000123', 'https://www.facebook.com/profile.php?id=1000123'),
    ('facebook', 'https://www.facebook.com/share/1AbC/', 'https://www.facebook.com/share/1AbC'),
    ('discord', 'https://discord.com/invite/aceArena', 'https://discord.gg/aceArena'),
    ('x', 'https://twitter.com/ace_arena?s=20', 'https://x.com/ace_arena'),
    ('google', 'maps.app.goo.gl/AbC123', 'https://maps.app.goo.gl/AbC123'),
    ('google', 'https://www.google.com/maps/place/Ace+Arena/@19.1,72.8,17z', 'https://www.google.com/maps/place/Ace+Arena/@19.1,72.8,17z'),
    ('instagram', '  ', ''), ('x', None, ''),
])
def test_links_are_cleaned(platform, value, link):
    assert clean_link(platform, value) == link


@pytest.mark.parametrize('platform, value', [
    ('instagram', 'https://evil.example/ace'), ('instagram', 'https://instagram.com.evil.example/ace'),
    ('instagram', 'https://instagram.com@evil.example/ace'), ('instagram', 'https://www.instagram.com/p/AbC123/'),
    ('instagram', 'javascript:alert(1)'), ('instagram', 'ace arena'), ('instagram', 42), ('instagram', 'a' * 501),
    ('whatsapp', '12345'), ('whatsapp', 'https://wa.me/message/ABC'), ('youtube', 'https://youtu.be/dQw4w9WgXcQ'),
    ('youtube', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'), ('discord', 'https://discord.com/channels/1/2'),
    ('google', 'https://www.google.com/search?q=ace'), ('google', 'Ace Arena'), ('google', 'https://goo.gl/maps/a"onload=x'),
    ('facebook', 'https://www.facebook.com/sharer.php?u=x'), ('x', 'http://[bad'),
])
def test_other_links_are_refused(platform, value):
    with pytest.raises(form_validation.FieldInvalid):
        clean_link(platform, value)


def test_about():
    assert clean_about('  RTX  PCs\r\n\r\n\r\n\r\nand PS5 ') == 'RTX PCs\n\nand PS5'
    for bad in ('x' * 401, '<b>hi</b>', 5):
        with pytest.raises(form_validation.FieldInvalid):
            clean_about(bad)


@pytest.fixture
def cafe(monkeypatch):
    if not URL.startswith('postgresql'):
        pytest.skip('needs CAFE_TEST_DATABASE_URL')
    schema = 'profile_' + uuid.uuid4().hex
    base = URL.replace('postgresql://', 'postgresql+psycopg2://')
    admin = create_engine(base)
    with admin.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    url = base + ('&' if '?' in base else '?') + f'options=-csearch_path%3D{schema}'
    for key, value in dict(DATABASE_URI=url, JWT_SECRET_KEY='j' * 48, SECRET_KEY='s' * 48, BOOKING_SOCKET_URL='',
                           KIOSK_EXPIRY_ENABLED='false', CAFE_RECONCILER_ENABLED='false').items():
        monkeypatch.setenv(key, value)
    saved = {k: v for k, v in sys.modules.items() if k == 'app' or k.startswith('app.')}
    for name in saved:
        del sys.modules[name]
    import app.services.websocket_service as ws
    monkeypatch.setattr(ws, 'start_upstream_bridge', lambda *_: None)
    from app import create_app
    app = create_app()
    engine = create_engine(url)
    with engine.begin() as c:
        c.execute(text('CREATE TABLE vendors(id integer PRIMARY KEY, cafe_name text)'))
        c.execute(text("INSERT INTO vendors VALUES (1,'One'),(2,'Two')"))

    def call(method, body=None, vendor=1, signed_in=1):
        claims = {'sub': {'id': signed_in, 'type': 'vendor'}, 'exp': int(time.time()) + 600}
        headers = {'Authorization': 'Bearer ' + jwt.encode(claims, 'j' * 48, algorithm='HS256')} if signed_in else {}
        return app.test_client().open(f'/api/vendor/{vendor}/public-profile', method=method, json=body, headers=headers)
    yield call, engine
    from app.extension.extensions import db
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    engine.dispose()
    with admin.begin() as c:
        c.execute(text(f'DROP SCHEMA {schema} CASCADE'))
    for name in [k for k in sys.modules if k == 'app' or k.startswith('app.')]:
        del sys.modules[name]
    sys.modules.update(saved)


def test_save_and_read(cafe):
    call, engine = cafe
    assert call('GET').json == {'about': '', 'social_links': {}, 'suggested': {}}    # before the migration
    assert call('PUT', {'about': 'Hi'}).status_code == 503
    for _ in range(2):
        with engine.begin() as c:
            c.exec_driver_sql(SQL.read_text().replace('%', '%%'))
            c.execute(text('CREATE TABLE IF NOT EXISTS instagram_accounts(vendor_id integer PRIMARY KEY, username text)'))
    with engine.begin() as c:
        c.execute(text("INSERT INTO instagram_accounts VALUES (1,'ace.arena')"))
    assert call('GET').json['suggested'] == {'instagram': 'https://www.instagram.com/ace.arena'}

    saved = call('PUT', {'about': 'RTX PCs', 'social_links': {'instagram': '@ace.arena', 'whatsapp': '9820012345'}})
    assert saved.status_code == 200, saved.json
    assert saved.json == {'about': 'RTX PCs', 'suggested': {}, 'social_links': {
        'instagram': 'https://www.instagram.com/ace.arena', 'whatsapp': 'https://wa.me/919820012345'}}
    changed = call('PUT', {'social_links': {'whatsapp': '', 'x': 'ace_arena'}})
    assert changed.json['about'] == 'RTX PCs'                                          # not sent, not changed
    assert set(changed.json['social_links']) == {'instagram', 'x'}
    assert call('PUT', {'about': ''}).json['about'] == ''

    refused = call('PUT', {'about': 'New', 'social_links': {'instagram': 'https://evil.example/a'}})
    assert refused.status_code == 400 and refused.json['message'].startswith('Instagram')
    assert call('GET').json['about'] == ''                                             # nothing half saved
    for body in ({}, None, {'social_links': {'tiktok': 'a'}}, {'social_links': []}):
        assert call('PUT', body).status_code == 400
    assert call('GET', vendor=2).status_code == call('PUT', {'about': 'x'}, vendor=2).status_code == 403
    assert call('GET', signed_in=None).status_code == call('PUT', {'about': 'x'}, signed_in=None).status_code == 401
