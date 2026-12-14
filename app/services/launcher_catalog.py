"""Game search for "Install a game" on launchers other than Steam.

Each launcher installs from its own game id (kiosk spec 6): Riot product ids, Epic AppNames,
Battle.net game codes, Ubisoft Connect ids, Microsoft Store product ids, GOG product ids.
EA app and Rockstar have no install deep link, so the kiosk opens the launcher and any name works.

Search order per launcher:
  1. a live store lookup where the store has a public, keyless API that returns the id the
     launcher installs from: GOG (catalog.gog.com, falling back to embed.gog.com) and Microsoft Store,
  2. Hash's curated list of popular cafe titles with their launcher ids (always available, so
     search still works when a store is down; it is the only source for Riot, Epic, Battle.net
     and Ubisoft, which have no public search that returns their launcher's install id),
  3. for EA app and Rockstar, the typed name itself (the kiosk only opens the launcher).
When the picked launcher has nothing, `elsewhere` lists the same game on other launchers so
staff can switch (e.g. Fortnite searched on Xbox -> it is on Epic).
"""
import re

from flask import current_app

STEAM_IMG = 'https://cdn.cloudflare.steamstatic.com/steam/apps/{}/header.jpg'

# (game_id, name, extra search words, steam app id for the cover image or None)
CATALOG = {
    'riot': [
        ('valorant', 'VALORANT', 'val', None),
        ('league_of_legends', 'League of Legends', 'lol league tft teamfight tactics', None),
        ('bacon', 'Legends of Runeterra', 'lor runeterra', None),
    ],
    'epic': [
        ('Fortnite', 'Fortnite', 'fn', None),
        ('Sugar', 'Rocket League', 'rl', 252950),
        ('0a2d9f6403244d12969e11da6713137b', 'Fall Guys', '', 1097150),
        ('9d2d0eb64d5c44529cece33fe2a46482', 'Grand Theft Auto V', 'gta 5 gta v', 271590),
        ('41869934302e4b8cafac2d3c0e7c293d', 'Genshin Impact', 'genshin', None),
    ],
    'battlenet': [
        ('Pro', 'Overwatch 2', 'ow ow2 overwatch', 2357570),
        ('auks', 'Call of Duty', 'cod warzone black ops bo6 bo7 modern warfare mw3', 1938090),
        ('Fen', 'Diablo IV', 'diablo 4 d4', 2344520),
        ('WTCG', 'Hearthstone', 'hs', None),
        ('WoW', 'World of Warcraft', 'wow', None),
        ('Hero', 'Heroes of the Storm', 'hots', None),
        ('S2', 'StarCraft II', 'sc2 starcraft 2', None),
        ('S1', 'StarCraft Remastered', 'sc1 starcraft', None),
        ('D3', 'Diablo III', 'diablo 3 d3', None),
        ('OSI', 'Diablo II: Resurrected', 'diablo 2 d2r', None),
        ('W3', 'Warcraft III: Reforged', 'warcraft 3 wc3', None),
        ('ANBS', 'Diablo Immortal', '', None),
    ],
    'ubisoft': [
        ('635', "Tom Clancy's Rainbow Six Siege", 'r6 siege rainbow six x', 359550),
        ('569', 'For Honor', '', 304390),
        ('4932', "Tom Clancy's The Division 2", 'division 2 td2', 2221490),
        ('13504', "Assassin's Creed Valhalla", 'ac valhalla', 2208920),
        ('5059', "Assassin's Creed Odyssey", 'ac odyssey', 812140),
        ('3539', "Assassin's Creed Origins", 'ac origins', 582160),
        ('1771', "Tom Clancy's Ghost Recon Wildlands", 'grw wildlands', 460930),
        ('856', 'Far Cry 5', 'fc5', 552520),
    ],
    'xbox': [
        ('9NBLGGH2JHXJ', 'Minecraft for Windows', 'minecraft bedrock mc', None),
        ('9PGW18NPBZV5', 'Minecraft Launcher', 'minecraft java mc', None),
        ('9NKX70BBCDRN', 'Forza Horizon 5', 'fh5 forza', 1551360),
        ('9PP5G1F0C2B6', 'Halo Infinite', 'halo', 1240440),
        ('9P2N57MC619K', 'Sea of Thieves', 'sot', 1172620),
    ],
    'gog': [
        ('1495134320', 'The Witcher 3: Wild Hunt', 'witcher 3 w3', 292030),
        ('1423049311', 'Cyberpunk 2077', 'cp2077', 1091500),
    ],
    'ea_app': [
        ('ea-sports-fc', 'EA SPORTS FC', 'fifa fc football', None),
        ('apex-legends', 'Apex Legends', 'apex', 1172470),
        ('battlefield-6', 'Battlefield 6', 'bf6 battlefield', None),
        ('the-sims-4', 'The Sims 4', 'sims', 1222670),
        ('need-for-speed-unbound', 'Need for Speed Unbound', 'nfs', None),
        ('ea-sports-f1', 'EA SPORTS F1', 'f1 formula', None),
    ],
    'rockstar': [
        ('gta-v', 'Grand Theft Auto V', 'gta 5 gta v', 271590),
        ('red-dead-redemption-2', 'Red Dead Redemption 2', 'rdr2 red dead', 1174180),
        ('gta-iv', 'Grand Theft Auto IV', 'gta 4', None),
    ],
}
OPEN_LAUNCHER = {'ea_app', 'rockstar'}  # the kiosk opens the launcher; any name installs fine
LIVE = {'gog', 'xbox'}
ID_OK = re.compile(r'^[A-Za-z0-9._:\-]{1,200}$')
LIMIT = 24


def _norm(s):
    """Lowercase words only: "Sid Meier's Colonization" -> "sid meiers colonization"."""
    s = re.sub(r"['\u2019\u2018`]", '', (s or '').lower())
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()


def _item(store, gid, name, steam=None, image=None):
    return {'store': store, 'game_id': str(gid), 'name': name,
            'image_url': image or (STEAM_IMG.format(steam) if steam else None)}


def _curated(store, q):
    out = []
    for gid, name, words, steam in CATALOG.get(store, []):
        hay = f' {_norm(name)} {_norm(words)} {gid.lower()} '
        if not q or all(f' {w}' in hay for w in q.split()):
            out.append(_item(store, gid, name, steam))
    return out


def _slug(text):
    return re.sub(r'[^a-z0-9]+', '-', text.lower()).strip('-')[:80]


def _https(url):
    url = (url or '').strip()
    if url.startswith('//'):
        url = 'https:' + url
    return url if url.startswith('https://') else None


def _get(url, params):
    """GET a store API; on a bad status, log status + host (never query values) and raise."""
    import requests
    from urllib.parse import urlsplit
    r = requests.get(url, params=params, timeout=6, headers={'Accept': 'application/json'})
    if r.status_code != 200:
        current_app.logger.warning('Launcher store search HTTP %s host=%s', r.status_code, urlsplit(url).netloc)
        r.raise_for_status()
        raise RuntimeError(f'HTTP {r.status_code}')
    return r.json() or {}


def _gog_catalog(q):
    """GOG's current store search (catalog.gog.com v1)."""
    data = _get('https://catalog.gog.com/v1/catalog', {
        'query': f'like:{q}', 'limit': LIMIT, 'productType': 'in:game,pack', 'order': 'desc:score'})
    out = []
    for p in data.get('products') or []:
        gid, title = str(p.get('id') or ''), (p.get('title') or '').strip()
        if gid and title and ID_OK.match(gid):
            out.append(_item('gog', gid, title, image=_https(p.get('coverHorizontal') or p.get('coverVertical'))))
    return out


def _gog_embed(q):
    """GOG's older search (embed.gog.com); kept as the fallback."""
    data = _get('https://embed.gog.com/games/ajax/filtered', {'mediaType': 'game', 'search': q, 'limit': LIMIT})
    out = []
    for p in data.get('products') or []:
        gid, title, img = str(p.get('id') or ''), (p.get('title') or '').strip(), _https(p.get('image'))
        if gid and title and ID_OK.match(gid):
            out.append(_item('gog', gid, title, image=(img + '_392.jpg') if img else None))
    return out


def _gog(q):
    try:
        found = _gog_catalog(q)
    except Exception:
        current_app.logger.warning('GOG catalog search failed, trying embed.gog.com', exc_info=True)
        found = []
    return found or _gog_embed(q)


def _xbox(q):
    data = _get('https://displaycatalog.mp.microsoft.com/v7.0/productFamilies/autosuggest', {
        'market': 'IN', 'languages': 'en-IN', 'query': q,
        'productFamilyNames': 'Games', 'platformDependencyName': 'Windows.Desktop'})
    out = []
    for fam in data.get('Results') or []:
        for p in fam.get('Products') or []:
            gid, title = str(p.get('ProductId') or ''), (p.get('Title') or '').strip()
            if gid and title and ID_OK.match(gid):
                out.append(_item('xbox', gid, title, image=_https(p.get('Icon'))))
    return out


def _live(store, q):
    if not q or store not in LIVE:
        return []
    try:
        return (_gog if store == 'gog' else _xbox)(q)
    except Exception as exc:
        current_app.logger.warning('Launcher store search failed store=%s error=%s', store, type(exc).__name__)
        return []


def search(store, query=None):
    """{'items': [...], 'elsewhere': [...]} for the install dialog. Same item shape as Steam search."""
    q = _norm((query or '')[:80])
    items, seen = [], set()
    for it in _live(store, q) + _curated(store, q):  # live store first; curated fills in / covers outages
        key = it['game_id'].lower()
        if key not in seen:
            seen.add(key)
            items.append(it)
    raw = (query or '').strip()[:80]
    if store in OPEN_LAUNCHER and raw and not items:
        items.append({'store': store, 'game_id': _slug(raw) or 'game', 'name': raw, 'image_url': None})
    elsewhere = []
    if q and not items:
        for other in CATALOG:
            if other != store:
                elsewhere += _curated(other, q)
    return {'items': items[:LIMIT], 'elsewhere': elsewhere[:6]}
