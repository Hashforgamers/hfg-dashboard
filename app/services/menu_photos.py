"""Photo suggestions for menu items, looked up by the item's name.

Packaged drinks and snacks come from Open Food Facts (real product photos, no key).
Cooked and generic food comes from Pixabay, which needs PIXABAY_API_KEY; without the key
only Open Food Facts is used. Google Images is not a source: most of it is copyrighted.

Both services limit how often we may search (Open Food Facts: 10 a minute per server,
Pixabay: 100 a minute, and it asks for answers to be kept 24 hours), so answers are cached
and searches past the limit are skipped.

When staff pick a photo the dashboard sends its link back as ``photo_url``. Only links on
the two photo hosts are accepted (``accepts``), and Cloudinary makes our own copy.
"""
from collections import OrderedDict, deque
import re
import threading
import time
from urllib.parse import urlsplit

from flask import current_app
import requests

MAX_PHOTOS = 6
ENOUGH = 4            # with this many good matches the second source is not asked
TIMEOUT = 5
CACHE_SECONDS = 24 * 3600
CACHE_ITEMS = 1000

FOOD_FACTS = 'openfoodfacts'
PIXABAY = 'pixabay'
HOSTS = {'images.openfoodfacts.org': FOOD_FACTS, 'pixabay.com': PIXABAY}
CREDITS = {FOOD_FACTS: 'Photo: Open Food Facts contributors, CC BY-SA', PIXABAY: 'Photo: Pixabay'}

# How people here write a name -> what the photo sites call it.
BRAND_NAMES = {
    'coke': 'coca cola', 'cocacola': 'coca cola', 'thumbs up': 'thums up', 'thumsup': 'thums up',
    '7up': '7 up', 'mtn dew': 'mountain dew', 'redbull': 'red bull', 'kitkat': 'kit kat',
    'dairymilk': 'dairy milk', 'maaza': 'maaza mango',
}
# Cooked or generic food, where a stock photo beats a packet -> the search that finds it.
DISHES = {
    'maggi': 'noodles', 'maggie': 'noodles', 'noodles': 'noodles', 'chowmein': 'chow mein',
    'fries': 'french fries', 'burger': 'burger', 'pizza': 'pizza', 'sandwich': 'sandwich', 'momo': 'dumplings',
    'momos': 'dumplings', 'pasta': 'pasta', 'roll': 'kathi roll', 'wrap': 'wrap', 'nuggets': 'chicken nuggets',
    'samosa': 'samosa', 'pakoda': 'pakora', 'pakora': 'pakora', 'vada': 'vada pav', 'bhaji': 'pav bhaji',
    'dosa': 'dosa', 'idli': 'idli', 'paneer': 'paneer', 'biryani': 'biryani', 'rice': 'fried rice', 'thali': 'indian thali',
    'chai': 'chai tea', 'tea': 'tea', 'coffee': 'coffee', 'shake': 'milkshake', 'milkshake': 'milkshake',
    'lassi': 'lassi', 'juice': 'fresh juice', 'mojito': 'mojito', 'lemonade': 'lemonade', 'popcorn': 'popcorn',
    'omelette': 'omelette', 'omelet': 'omelette', 'egg': 'egg', 'toast': 'toast', 'waffle': 'waffle',
    'brownie': 'brownie', 'cake': 'cake', 'nachos': 'nachos', 'soup': 'soup', 'salad': 'salad', 'hotdog': 'hot dog',
}
_SIZE = re.compile(r'\b\d+(?:\.\d+)?\s*(?:ml|l|ltr|litres?|liters?|g|gm|gms|kg|pcs?|pieces?|oz)\b', re.I)
_FILLER = {'pack', 'packet', 'bottle', 'can', 'tin', 'small', 'medium', 'large', 'regular', 'full', 'half', 'plate',
           'combo', 'special', 'the', 'with', 'and', 'of', 'a'}

_lock = threading.Lock()
_cache = OrderedDict()
_calls = {FOOD_FACTS: deque(), PIXABAY: deque()}
_LIMITS = {FOOD_FACTS: (8, 60), PIXABAY: (90, 60)}


class SourceBusy(Exception):
    """Over our own search limit, so the photo site was not asked."""


def _words(value):
    return re.findall(r'[^\W_]+', str(value or '').lower())


def clean_name(name):
    """'Sprite 250ml Can' -> 'sprite'."""
    words = _words(_SIZE.sub(' ', str(name or '')[:80]))
    useful = [w for w in words if w not in _FILLER] or words
    text = ' '.join(useful)
    return BRAND_NAMES.get(text, text)


def dish_query(name):
    """(full, plain) stock-photo searches for cooked food, or None when it looks like a packaged product."""
    words = name.split()
    for word in reversed(words):  # the dish is usually the last word: "cheese burger"
        if word in DISHES:
            rest = [w for w in words if w != word and w not in DISHES[word].split()]
            return ' '.join(rest + [DISHES[word]]), DISHES[word]
    return None


def _take_turn(source):
    limit, seconds = _LIMITS[source]
    now = time.monotonic()
    with _lock:
        calls = _calls[source]
        while calls and now - calls[0] > seconds:
            calls.popleft()
        if len(calls) >= limit:
            raise SourceBusy(source)
        calls.append(now)


def _text(value):
    if isinstance(value, (list, tuple)):
        value = ', '.join(re.sub(r'^[a-z]{2}:', '', str(v)) for v in value)  # "xx:Sprite"
    return str(value or '').strip()


def _food_facts(query):
    _take_turn(FOOD_FACTS)
    response = requests.get(
        'https://search.openfoodfacts.org/search', timeout=TIMEOUT,
        headers={'User-Agent': current_app.config.get('OPEN_FOOD_FACTS_USER_AGENT') or 'CafeMenuPhotos/1.0'},
        params={'q': query, 'page_size': 40,
                'fields': 'code,product_name,brands,image_front_url,image_front_small_url,countries,unique_scans_n'})
    response.raise_for_status()
    wanted, ranked, seen = _words(query), [], set()
    for index, hit in enumerate((response.json() or {}).get('hits') or []):
        url = hit.get('image_front_url')
        if not accepts(url) or url in seen:
            continue
        seen.add(url)
        title, brand = _text(hit.get('product_name')), _text(hit.get('brands'))
        have = _words(title) + _words(brand)
        # Every word must match; staff may still be typing the last one ("Sprit").
        if not all(any(h.startswith(w) for h in have) for w in wanted):
            continue
        code = str(hit.get('code') or '')
        in_india = code.startswith('890') or 'india' in _text(hit.get('countries')).lower()  # 890: Indian barcodes
        starts = _words(title)[:len(wanted)] == wanted
        ranked.append(((not in_india, not starts, -(hit.get('unique_scans_n') or 0), index), {
            'url': url, 'thumb_url': hit.get('image_front_small_url') or url, 'title': title or brand,
            'source': FOOD_FACTS, 'credit': 'Open Food Facts',
            'source_url': f"https://world.openfoodfacts.org/product/{code}"}))
    return [photo for _, photo in sorted(ranked, key=lambda row: row[0])][:MAX_PHOTOS]


def _pixabay(query, fallback=None):
    key = current_app.config.get('PIXABAY_API_KEY')
    if not key:
        return []
    _take_turn(PIXABAY)
    response = requests.get('https://pixabay.com/api/', timeout=TIMEOUT, params={
        'key': key, 'q': query[:100], 'image_type': 'photo', 'category': 'food', 'safesearch': 'true',
        'per_page': MAX_PHOTOS})
    response.raise_for_status()
    photos = []
    for item in (response.json() or {}).get('hits') or []:
        url = item.get('webformatURL')  # works for 24 hours; saving the item makes our own copy
        if accepts(url):
            photos.append({'url': url, 'thumb_url': item.get('previewURL') or url,
                           'title': _text(item.get('tags')) or query, 'source': PIXABAY,
                           'credit': f"{_text(item.get('user')) or 'Photographer'} on Pixabay",
                           'source_url': item.get('pageURL')})
    if len(photos) < ENOUGH and fallback and fallback != query:  # "peri peri fries" -> "french fries"
        have = {photo['source_url'] for photo in photos}
        photos += [photo for photo in _pixabay(fallback) if photo['source_url'] not in have]
    return photos[:MAX_PHOTOS]


def suggest(name):
    """Up to MAX_PHOTOS photos for an item name, best source first."""
    query = clean_name(name)
    if len(query) < 3:
        return []
    now = time.monotonic()
    with _lock:
        saved = _cache.get(query)
        if saved and now - saved[0] < CACHE_SECONDS:
            _cache.move_to_end(query)
            return saved[1]
    dish = dish_query(query)
    sources = [(_food_facts, (query,)), (_pixabay, (query,))]
    if dish:
        sources = [(_pixabay, dish), (_food_facts, (query,))]
    photos, complete = [], True
    # "Nescafe coffee" could be a cup or a jar, so a dish with more words in its name shows both.
    both = bool(dish) and len(query.split()) > 1
    for search, words in sources:
        if len(photos) >= ENOUGH and not both:
            break
        try:
            photos = photos[:ENOUGH if both else MAX_PHOTOS] + search(*words)
        except SourceBusy:
            complete = False
        except (requests.RequestException, ValueError, AttributeError, TypeError) as error:
            complete = False
            # The message can hold the full request, so only the kind of failure is logged.
            current_app.logger.warning('Menu photo search failed in %s: %s', search.__name__, type(error).__name__)
    photos = photos[:MAX_PHOTOS]
    if complete:  # a failed or skipped search is tried again next time
        with _lock:
            _cache[query] = (now, photos)
            _cache.move_to_end(query)
            while len(_cache) > CACHE_ITEMS:
                _cache.popitem(last=False)
    return photos


def _source(url):
    if not isinstance(url, str) or len(url) > 500:
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.port or parts.username or parts.password:
            return None
        if parts.hostname == 'pixabay.com' and not parts.path.startswith('/get/'):
            return None  # only its image links, not its pages
        return HOSTS.get(parts.hostname)
    except ValueError:
        return None


def accepts(url):
    """True only for a photo on one of the two sources, never an arbitrary link."""
    return _source(url) is not None


def credit_for(url):
    return CREDITS.get(_source(url))


def is_product_photo(url):
    """Tall bottles and packets: shown whole instead of cropped."""
    return _source(url) == FOOD_FACTS
