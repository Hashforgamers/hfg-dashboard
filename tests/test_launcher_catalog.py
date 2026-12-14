from unittest import mock

import pytest

from app.services import launcher_catalog as lc


@pytest.fixture
def ctx():
    from flask import Flask
    app = Flask(__name__)
    with app.app_context():
        yield


def test_every_launcher_lists_games(ctx):
    for store in lc.CATALOG:
        res = lc.search(store, '')
        assert res['items'], store
        for it in res['items']:
            assert lc.ID_OK.match(it['game_id']) and it['store'] == store


def test_aliases_and_ids(ctx):
    assert lc.search('riot', 'val')['items'][0]['game_id'] == 'valorant'
    assert lc.search('battlenet', 'warzone')['items'][0]['game_id'] == 'auks'
    assert lc.search('ubisoft', 'r6')['items'][0]['game_id'] == '635'
    assert lc.search('epic', 'rocket league')['items'][0]['game_id'] == 'Sugar'


def test_wrong_launcher_points_elsewhere(ctx):
    with mock.patch.object(lc, '_xbox', return_value=[]):
        res = lc.search('xbox', 'Fortnite')
    assert res['items'] == []
    assert res['elsewhere'][0]['store'] == 'epic' and res['elsewhere'][0]['game_id'] == 'Fortnite'


def test_open_launcher_stores_take_any_name(ctx):
    res = lc.search('ea_app', 'Skate')
    assert res['items'] == [{'store': 'ea_app', 'game_id': 'skate', 'name': 'Skate', 'image_url': None}]


def test_live_lookup_parses_and_survives_errors(ctx):
    class R:
        def raise_for_status(self): pass
        def json(self): return {'products': [{'id': 1207664663, 'title': 'Stardew Valley', 'image': '//images.gog.com/abc'}]}
    with mock.patch('requests.get', return_value=R()):
        res = lc.search('gog', 'stardew')
    assert res['items'][0] == {'store': 'gog', 'game_id': '1207664663', 'name': 'Stardew Valley',
                               'image_url': 'https://images.gog.com/abc_392.jpg'}
    with mock.patch('requests.get', side_effect=RuntimeError('down')):
        assert lc.search('xbox', 'zzz')['items'] == []
