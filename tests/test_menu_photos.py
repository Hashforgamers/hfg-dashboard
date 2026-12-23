"""Menu item photo suggestions: name clean-up, source choice, limits, and which links are accepted."""
import importlib.util
from pathlib import Path
import sys
import types

from flask import Flask
import pytest
import requests

ROOT = Path(__file__).parents[1]


def off(code, name, brands=(), **extra):
    base = f'https://images.openfoodfacts.org/images/products/{code}/front_en.1'
    return {'code': code, 'product_name': name, 'brands': [f'xx:{b}' for b in brands],
            'image_front_url': f'{base}.400.jpg', 'image_front_small_url': f'{base}.200.jpg', **extra}


def stock(n):
    return {'pageURL': f'https://pixabay.com/photos/{n}/', 'user': 'Asha', 'tags': 'fries, food',
            'webformatURL': f'https://pixabay.com/get/{n}_640.jpg',
            'previewURL': f'https://cdn.pixabay.com/photo/{n}_150.jpg'}


@pytest.fixture
def photos(monkeypatch):
    spec = importlib.util.spec_from_file_location('app.services.menu_photos', ROOT / 'app/services/menu_photos.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.asked, module.hits, module.stock = [], [], []

    def get(url, params=None, headers=None, timeout=None):
        module.asked.append((url, params, headers))
        food = 'openfoodfacts' in url
        rows = module.hits if food else module.stock
        if isinstance(rows, Exception):
            raise rows
        return types.SimpleNamespace(raise_for_status=lambda: None,
                                     json=lambda: {'hits': rows})
    monkeypatch.setattr(module.requests, 'get', get)
    module.app = Flask(__name__)
    with module.app.app_context():
        yield module


def test_names_are_cleaned_before_searching(photos):
    assert photos.clean_name('Sprite 250ml Can') == 'sprite'
    assert photos.clean_name('Coke (500 ml)') == 'coca cola'
    assert photos.clean_name('Cold Coffee') == 'cold coffee'
    assert photos.clean_name('Combo') == 'combo'
    assert photos.clean_name(None) == ''
    assert photos.dish_query('french fries') == ('french fries', 'french fries')
    assert photos.dish_query('cheese burger') == ('cheese burger', 'burger')
    assert photos.dish_query('sprite') is None


def test_products_match_every_word_and_put_indian_packs_first(photos):
    photos.hits = [off('500', 'Sprite', unique_scans_n=900), off('890176', 'Sprite'),
                   off('501', 'Lemon soda'), off('502', 'Zero', ['Sprite']),
                   off('503', 'Sprite') | {'image_front_url': None}]
    found = photos.suggest('Sprite')
    assert [p['source_url'].rsplit('/', 1)[1] for p in found] == ['890176', '500', '502']
    assert found[2]['title'] == 'Zero'


def test_dishes_use_pixabay_first_and_products_without_a_key(photos):
    photos.hits = [off('1', 'Fries')]
    photos.stock = [stock(n) for n in range(6)]
    assert [p['source'] for p in photos.suggest('Fries')] == ['openfoodfacts']
    photos._cache.clear(); photos.asked.clear()
    photos.app.config['PIXABAY_API_KEY'] = 'secret-key'
    found = photos.suggest('Fries')
    assert {p['source'] for p in found} == {'pixabay'} and len(found) == 6
    assert len(photos.asked) == 1 and photos.asked[0][1]['q'] == 'french fries'
    assert 'secret-key' not in repr(found)


def test_a_dish_with_few_photos_falls_back_to_its_plain_name(photos):
    photos.app.config['PIXABAY_API_KEY'] = 'secret-key'
    photos.stock = [stock(1)]
    found = photos.suggest('Peri Peri Fries')
    assert [params.get('q') for _, params, _ in photos.asked] == ['peri peri french fries', 'french fries', 'peri peri fries']
    assert len(found) == 1


def test_answers_are_cached_but_failures_are_retried(photos):
    photos.hits = requests.ConnectionError('down')
    assert photos.suggest('Sprite') == []
    photos.hits = [off('1', 'Sprite')]
    assert len(photos.suggest('Sprite')) == 1
    photos.suggest('SPRITE 250 ml')
    assert len(photos.asked) == 2


def test_open_food_facts_is_never_asked_more_than_its_limit(photos):
    for n in range(12):
        photos.suggest(f'drink number{n}')
    assert len(photos.asked) == 8


def test_short_names_are_not_searched(photos):
    assert photos.suggest('Sp') == [] and photos.suggest(None) == [] and photos.asked == []


@pytest.mark.parametrize('url', [
    'http://pixabay.com/get/a.jpg', 'https://pixabay.com.evil.test/get/a.jpg', 'https://evil.test/pixabay.com',
    'https://pixabay.com@evil.test/get/a.jpg', 'https://169.254.169.254/latest', 'file:///etc/passwd',
    'https://pixabay.com:8443/get/a.jpg', 'https://pixabay.com/photos/1/', 'https://[bad', '', None, 5])
def test_only_links_on_the_two_photo_sites_are_accepted(photos, url):
    assert not photos.accepts(url)


@pytest.fixture
def cloud(photos, monkeypatch):
    package = types.ModuleType('app'); package.__path__ = []
    services = types.ModuleType('app.services'); services.__path__ = []; services.menu_photos = photos
    monkeypatch.setitem(sys.modules, 'app', package)
    monkeypatch.setitem(sys.modules, 'app.services', services)
    spec = importlib.util.spec_from_file_location('cloud_under_test', ROOT / 'app/services/cloudinary_services.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    photos.app.config.update(CLOUDINARY_CLOUD_NAME='c', CLOUDINARY_API_KEY='k', CLOUDINARY_API_SECRET='s')
    module.sent = []

    def upload(source, **options):
        module.sent.append((source, options))
        return {'secure_url': 'https://res.cloudinary.com/c/x.jpg', 'public_id': 'x'}
    monkeypatch.setattr(module.cloudinary.uploader, 'upload', upload)
    return module


def test_picked_photo_is_copied_to_cloudinary_and_products_are_not_cropped(cloud):
    save = cloud.CloudinaryMenuImageService.upload_menu_item_image
    product = 'https://images.openfoodfacts.org/images/products/1/front.400.jpg'
    dish = 'https://pixabay.com/get/1_640.jpg'
    assert save(None, 1, 'Drinks', 'Sprite', photo_url=product)['success']
    assert save(None, 1, 'Food', 'Fries', photo_url=dish)['success']
    assert [(source, o['transformation'][0]['crop']) for source, o in cloud.sent] == [(product, 'pad'), (dish, 'fill')]
    assert not save(None, 1, 'Food', 'Fries', photo_url='https://evil.test/a.jpg')['success']
    assert not save(None, 1, 'Food', 'Fries')['success']
    assert len(cloud.sent) == 2


def test_uploaded_file_wins_over_a_picked_photo(cloud):
    file = types.SimpleNamespace(filename='mine.jpg')
    cloud.CloudinaryMenuImageService.upload_menu_item_image(file, 1, 'Drinks', 'Sprite', photo_url='https://evil.test/a.jpg')
    assert cloud.sent[0][0] is file and cloud.sent[0][1]['transformation'][0]['crop'] == 'fill'
