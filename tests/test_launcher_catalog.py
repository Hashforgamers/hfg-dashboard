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


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self.data


# Trimmed copies of what the stores returned on 2026-12-14.
GOG_V1 = {'pages': 1, 'productCount': 1, 'products': [{
    'id': '1207659051', 'slug': 'sid_meiers_colonization', 'title': "Sid Meier's Colonization", 'productType': 'game',
    'coverHorizontal': 'https://images.gog-statics.com/1833a4832ae0.png',
    'coverVertical': 'https://images.gog-statics.com/d8edd9583150.jpg'}]}
GOG_EMBED = {'products': [{'id': 1207664663, 'title': 'Stardew Valley', 'image': '//images.gog.com/abc'}],
             'totalResults': 1}
GOG_EMBED_EMPTY = {'products': [], 'ts': None, 'page': 1, 'totalPages': 0, 'totalResults': 0}
MS_STORE = {'Results': [{'ProductFamilyName': 'Games', 'Products': [{
    'Icon': '//store-images.s-microsoft.com/image/apps.32557.1', 'ProductId': '9P8PGC771MLP', 'Type': 'Game',
    'Title': 'Forza Motorsport Premium Edition'}]}]}


def test_gog_uses_the_current_catalog_and_ignores_punctuation(ctx):
    with mock.patch('requests.get', return_value=Resp(GOG_V1)) as get:
        res = lc.search('gog', "Sid Meier's Colonization")
    url, kw = get.call_args[0][0], get.call_args[1]
    assert url == 'https://catalog.gog.com/v1/catalog' and kw['params']['query'] == 'like:sid meiers colonization'
    assert res['items'][0] == {'store': 'gog', 'game_id': '1207659051', 'name': "Sid Meier's Colonization",
                               'image_url': 'https://images.gog-statics.com/1833a4832ae0.png'}


def test_live_results_come_first_then_curated_without_duplicates(ctx):
    witcher = dict(GOG_V1, products=[{'id': '1495134320', 'title': 'The Witcher 3: Wild Hunt'},
                                     {'id': '1207658924', 'title': 'The Witcher: Enhanced Edition'}])
    with mock.patch('requests.get', return_value=Resp(witcher)):
        items = lc.search('gog', 'witcher')['items']
    assert [i['game_id'] for i in items] == ['1495134320', '1207658924']


def test_gog_falls_back_to_embed_then_curated(ctx):
    with mock.patch('requests.get', side_effect=[Resp({}, 503), Resp(GOG_EMBED)]) as get:
        res = lc.search('gog', 'stardew')
    assert get.call_args[0][0] == 'https://embed.gog.com/games/ajax/filtered'
    assert res['items'][0] == {'store': 'gog', 'game_id': '1207664663', 'name': 'Stardew Valley',
                               'image_url': 'https://images.gog.com/abc_392.jpg'}
    with mock.patch('requests.get', side_effect=[RuntimeError('down'), Resp(GOG_EMBED_EMPTY)]):
        assert [i['game_id'] for i in lc.search('gog', 'cyberpunk')['items']] == ['1423049311']


def test_microsoft_store_lookup_and_outage(ctx):
    with mock.patch('requests.get', return_value=Resp(MS_STORE)):
        item = lc.search('xbox', 'forza motorsport')['items'][0]
    assert item == {'store': 'xbox', 'game_id': '9P8PGC771MLP', 'name': 'Forza Motorsport Premium Edition',
                    'image_url': 'https://store-images.s-microsoft.com/image/apps.32557.1'}
    with mock.patch('requests.get', return_value=Resp({}, 500)):
        assert [i['game_id'] for i in lc.search('xbox', 'halo')['items']] == ['9PP5G1F0C2B6']
    with mock.patch('requests.get', side_effect=RuntimeError('down')):
        assert lc.search('xbox', 'zzz')['items'] == []
