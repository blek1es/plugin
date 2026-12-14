#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Бэкенд для плагина v5.1_collaps.js (Lampa).

Источники: Collaps, Kodik, Rezka (HDRezka) - один сервер на порту 7860.

Rezka перенесена из rezka_server.py (проект 2):
  - поиск по названию с учётом оригинала, года и типа (choose_result);
  - обход проверки Anubis (proof-of-work, fast/slow, base_prefix);
  - расшифровка потоков decode_trash (base64 + мусорные токены //​_​//);
  - ленивый резолв потока: /api/rezka/stream вызывается при нажатии
    на серию/фильм, а не для всех серий сразу;
  - переводы с флагами camrip/ads/director, смена перевода через
    /api/rezka/season;
  - прокси с Referer (параметр ref), ref пробрасывается и в
    переписанные сегменты плейлиста;
  - кэширование: библиотека 10 мин, сезоны 15 мин, потоки 6 мин.

Запуск:
    pip install requests
    python v5.1.server.py                              # порт 7860
    REZKA_DOMAIN=https://rezka.fi python v5.1.server.py # другое зеркало
    KODIK_TOKEN=... python v5.1.server.py

Маршруты:
    GET /api/collaps        kp=, imdb=
    GET /api/kodik          kp=, imdb=, title=, voice=, season=
    GET /api/rezka          title=, original_title=, year=, is_series=, url=, domain=
    GET /api/rezka/season   url=, translator=, domain=
    GET /api/rezka/stream   url=, translator=, season=, episode=, action=,
                            quality=, domain=, camrip=, ads=, director=, film_id=, favs=
    GET /play               те же параметры, что и у /api/rezka/stream, но 302 на поток
    GET /proxy              url=, audio= (Collaps), ref= (Rezka)
    GET /proxy_dash         base=, file=
    GET /v5.1_collaps.js    файл плагина
"""

import base64
import binascii
import hashlib
import html
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import requests


# --- Collaps -----------------------------------------------------------------
COLLAPS_EMBED_HOST = "https://api.delivembd.ws"
FAKE_REFERER = "https://kinogo.biz"
STREAM_REFERER = "https://api.delivembd.ws/"


# --- Kodik -------------------------------------------------------------------
KODIK_API = "https://kodik-api.com"
KODIK_REFERER = "https://kodikplayer.com/"
KODIK_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# Свои токены (переменная окружения KODIK_TOKEN, через запятую) идут первыми,
# публичный токен оставлен как запасной
KODIK_TOKENS = [t.strip() for t in os.environ.get("KODIK_TOKEN", "").split(",") if t.strip()]
KODIK_TOKENS += ["41dd95f84c21719b09d6c71182237a25"]

KODIK_LINK_RE = re.compile(
    r"^(?:https?:)?//([a-z0-9-]+\.[a-z0-9.-]+)/([a-z]+)/(\d+)/([0-9a-fA-F]+)/(\d+p)"
)
KODIK_LOCK = threading.Lock()
KODIK_LINK_CACHE = {}
KODIK_CACHE_TTL = 1800


# --- Rezka (HDRezka), перенесено из rezka_server.py --------------------------
REZKA_DOMAIN = os.environ.get('REZKA_DOMAIN', 'https://rezka.ag').rstrip('/')
REZKA_MIRRORS = [
    'rezka.ag', 'rezka.fi', 'hdrezka.ag', 'standby-rezka.tv',
    'hdrezka-home.tv', 'rezka.life', 'rezka.website',
]
USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)
LIBRARY_TTL = 10 * 60
SEASON_TTL = 15 * 60
STREAM_TTL = 6 * 60

TRASH_TOKENS = [
    '$$!!@$$@^!@#$$@',
    '@@@@@!##!^^^',
    '####^!!##!@@',
    '^^^!@##!!##',
    '$$#!!@#!@##',
]

_sessions = {}
_sessions_lock = threading.Lock()
_library_cache = {}
_season_cache = {}
_stream_cache = {}
_cache_lock = threading.Lock()


class RezkaError(Exception):
    pass


def cache_get(store, key):
    with _cache_lock:
        item = store.get(key)
        if item and item[0] > time.time():
            return item[1]
        if item:
            store.pop(key, None)
    return None


def cache_set(store, key, value, ttl):
    with _cache_lock:
        store[key] = (time.time() + ttl, value)


def clean_domain(value):
    value = (value or '').strip()
    if not value:
        return REZKA_DOMAIN
    if not value.startswith('http'):
        value = 'https://' + value
    parsed = urllib.parse.urlparse(value)
    if parsed.netloc.lower() not in REZKA_MIRRORS:
        raise RezkaError('Домен Rezka не разрешён: %s' % parsed.netloc)
    return '%s://%s' % (parsed.scheme, parsed.netloc)


def get_session(domain):
    with _sessions_lock:
        session = _sessions.get(domain)
        if session is None:
            session = requests.Session()
            session.headers.update({
                'User-Agent': USER_AGENT,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'ru-RU,ru;q=0.9,en;q=0.8',
            })
            _sessions[domain] = session
        return session


def solve_anubis(session, origin, page_html, requested_url):
    """Anubis proof-of-work: sha256(randomData + decimal nonce) has N zero hex chars."""
    match = re.search(
        r'<script id="anubis_challenge" type="application/json">(.*?)</script>',
        page_html, re.S,
    )
    if not match:
        raise RezkaError('Rezka требует проверку браузера, но параметры проверки не найдены')

    try:
        payload = json.loads(match.group(1))
        challenge = payload.get('challenge') or {}
        rules = payload.get('rules') or {}
    except ValueError:
        raise RezkaError('Не удалось разобрать проверку Rezka')

    method = str(challenge.get('method') or rules.get('algorithm') or 'fast').lower()
    if method not in ('fast', 'slow'):
        raise RezkaError(
            'Rezka включила защиту «%s». Сервер умеет проходить только fast/slow, '
            'включите зеркало или подождите.' % method
        )

    random_data = challenge.get('randomData') or ''
    try:
        difficulty = int(challenge.get('difficulty') or rules.get('difficulty') or 2)
    except (TypeError, ValueError):
        difficulty = 2
    difficulty = max(1, min(difficulty, 6))

    prefix = '0' * difficulty
    started = time.time()
    nonce = 0
    digest = ''
    while True:
        digest = hashlib.sha256((random_data + str(nonce)).encode()).hexdigest()
        if digest.startswith(prefix):
            break
        nonce += 1
        if nonce > 30000000:
            raise RezkaError('Проверка Rezka оказалась слишком сложной')

    elapsed = int((time.time() - started) * 1000)
    base_prefix = ''
    prefix_match = re.search(
        r'<script id="anubis_base_prefix" type="application/json">(.*?)</script>',
        page_html, re.S,
    )
    if prefix_match:
        try:
            base_prefix = json.loads(prefix_match.group(1)) or ''
        except ValueError:
            base_prefix = ''

    pass_url = origin + str(base_prefix) + '/.within.website/x/cmd/anubis/api/pass-challenge'
    try:
        response = session.get(
            pass_url,
            params={
                'id': challenge.get('id', ''),
                'response': digest,
                'nonce': nonce,
                'redir': requested_url,
                'elapsedTime': elapsed,
            },
            timeout=25,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        raise RezkaError('Проверка Rezka не прошла: %s' % exc)

    if response.status_code >= 400:
        raise RezkaError('Проверка Rezka вернула HTTP %s' % response.status_code)

    return response.text


# ---------------------------------------------------------------------------
# Anubis на IP хостинга (Render, VPS, дата-центры)
#
# С домашнего IP Rezka пускает без проверки, а с сервера отдаёт страницу
# «Проверяем, что вы не бот!» (Anubis). Проверка может включиться на любой
# странице и на любом запросе, поэтому ниже единый helper: он замечает
# challenge, решает proof-of-work и повторяет запрос. Раньше проверка
# обрабатывалась только в fetch_page и только один раз, а поиск и AJAX
# (сезоны, потоки) её вообще не умели проходить.
# ---------------------------------------------------------------------------

REZKA_TRACE = []
REZKA_DIAG_MODE = False


def _trace(entry):
    if REZKA_DIAG_MODE and len(REZKA_TRACE) < 120:
        entry = dict(entry)
        entry['t'] = round(time.time(), 3)
        REZKA_TRACE.append(entry)


def page_title(page_html):
    match = re.search(r'<title>(.*?)</title>', page_html or '', re.S)
    return strip_tags(match.group(1))[:160] if match else ''


def is_anubis_page(text):
    if not text:
        return False
    if 'anubis_challenge' in text:
        return True
    return 'Проверяем, что вы не бот' in text and '/.within.website/' in text


class RezkaAnswer:
    # Готовый HTML, полученный сразу из pass-challenge (без лишнего запроса)
    def __init__(self, text, url='', status_code=200):
        self.text = text or ''
        self.url = url
        self.status_code = status_code

    def json(self):
        return json.loads(self.text)


def rezka_http(domain, session, method, url, headers=None, params=None, data=None,
               timeout=25, use_solved=False, attempts=4):
    # GET/POST к Rezka, который сам проходит проверку Anubis.
    # use_solved=True — можно вернуть HTML прямо из pass-challenge (экономит
    # запрос и помогает, когда cookie не успевает примениться). Для AJAX/POST
    # всегда повторяем исходный запрос.
    last_error = ''
    last_title = ''
    for attempt in range(attempts):
        started = time.time()
        try:
            if method == 'GET':
                response = session.get(url, headers=headers, params=params, timeout=timeout, allow_redirects=True)
            else:
                response = session.post(url, headers=headers, params=params, data=data, timeout=timeout, allow_redirects=True)
        except requests.RequestException as exc:
            last_error = str(exc)
            _trace({'step': 'http', 'method': method, 'url': url, 'attempt': attempt + 1, 'error': str(exc)})
            time.sleep(0.4)
            continue

        text = response.text or ''
        challenged = is_anubis_page(text)
        _trace({'step': 'http', 'method': method, 'url': url, 'attempt': attempt + 1,
                'status': response.status_code, 'bytes': len(text), 'title': page_title(text),
                'anubis': challenged, 'ms': int((time.time() - started) * 1000)})
        if not challenged:
            return response

        last_title = page_title(text)
        try:
            solved = solve_anubis(session, domain, text, url)
        except RezkaError as exc:
            last_error = str(exc)
            _trace({'step': 'solve', 'attempt': attempt + 1, 'error': str(exc)})
            time.sleep(0.3)
            continue

        _trace({'step': 'solve', 'attempt': attempt + 1, 'bytes': len(solved or ''),
                'title': page_title(solved), 'anubis': is_anubis_page(solved),
                'cookies': list(session.cookies.keys())})
        if use_solved and solved and not is_anubis_page(solved) and len(solved) > 1500:
            return RezkaAnswer(solved, url, 200)
        last_error = 'Rezka вернула проверочную страницу Anubis «%s» после решения задачи' % (last_title or 'без заголовка')
        time.sleep(0.3)

    raise RezkaError(last_error or 'Rezka не отвечает')


def fetch_page(domain, path_or_url, referer=None, attempts=2):
    session = get_session(domain)
    url = path_or_url
    if url.startswith('/'):
        url = domain + url
    if not url.startswith('http'):
        url = domain + '/' + url

    # Ссылка могла быть получена с другого зеркала — переносим путь
    # на выбранный домен, иначе сессия Anubis и Referer не совпадут
    parsed_url = urllib.parse.urlparse(url)
    parsed_domain = urllib.parse.urlparse(domain)
    if parsed_url.netloc and parsed_url.netloc != parsed_domain.netloc:
        url = '%s://%s%s' % (parsed_domain.scheme, parsed_domain.netloc, parsed_url.path)
        if parsed_url.query:
            url += '?' + parsed_url.query

    last_error = ''
    for attempt in range(attempts):
        try:
            response = rezka_http(
                domain, session, 'GET', url,
                headers={
                    'Referer': referer or domain + '/',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                },
                timeout=25, use_solved=True,
            )
            if is_anubis_page(response.text):
                raise RezkaError('Rezka вернула проверочную страницу Anubis вместо «%s»' % page_title(response.text))
            return response.text, url
        except RezkaError as exc:
            last_error = str(exc)

    raise RezkaError(last_error or 'Rezka не отвечает')


def search_items(domain, query):
    if not query:
        return []
    session = get_session(domain)
    try:
        # поиск тоже может получить Anubis-заглушку — проходим её и повторяем
        response = rezka_http(
            domain, session, 'GET', domain + '/engine/ajax/search.php',
            params={'q': query},
            headers={'Referer': domain + '/', 'X-Requested-With': 'XMLHttpRequest'},
            timeout=20,
        )
    except (requests.RequestException, RezkaError):
        return []

    if is_anubis_page(response.text):
        return []

    text = html.unescape(response.text or '')
    items = []
    for match in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', text, re.S):
        link, inner = match.group(1), match.group(2)
        title_match = re.search(r'<span[^>]*class="enty"[^>]*>(.*?)</span>', inner, re.S)
        title = title_match.group(1) if title_match else inner
        title = re.sub(r'<[^>]+>', '', title).strip()
        full = re.sub(r'<[^>]+>', ' ', inner)
        full = re.sub(r'\s+', ' ', html.unescape(full)).strip()
        year_match = re.search(r'\b(19|20)\d{2}\b', full)
        absolute_url = link if link.startswith('http') else domain + link
        # В Anubis-заглушке есть ссылки-ловушки (honeypot) и ссылки на сайт
        # Anubis. Раньше search_items принимал их за результаты поиска и
        # затем падал на разборе страницы. Такие ссылки пропускаем.
        if '/.within.website/' in absolute_url or 'honeypot' in absolute_url:
            continue
        if urllib.parse.urlparse(absolute_url).netloc.lower() != urllib.parse.urlparse(domain).netloc.lower():
            continue
        items.append({
            'url': absolute_url,
            'title': title,
            'full': full,
            'year': year_match.group(0) if year_match else '',
        })
    return items


def normalize(text):
    text = re.sub(r'\[[^\]]*\]|\([^)]*\)', ' ', (text or '').lower())
    text = re.sub(r'[^0-9a-zа-яё]+', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def choose_result(items, title, original_title, year, is_series):
    if not items:
        return None
    titles = [normalize(title), normalize(original_title)]
    titles = [t for t in titles if t]
    best, best_score = None, -1

    for item in items:
        full = normalize(item['full'])
        item_title = normalize(item['title'])
        score = 0
        for wanted in titles:
            if not wanted:
                continue
            if item_title == wanted:
                score = max(score, 60)
            elif item_title.startswith(wanted) or wanted.startswith(item_title):
                score = max(score, 42)
            elif wanted in full or wanted in item_title:
                score = max(score, 28)
        if year and item['year'] == str(year):
            score += 25
        if is_series and re.search(r'сериал|мультсериал', item['full'], re.I):
            score += 12
        if not is_series and re.search(r'сериал|мультсериал', item['full'], re.I):
            score -= 6
        if score > best_score:
            best, best_score = item, score

    return best


def strip_tags(value):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', html.unescape(value or ''))).strip()


def parse_page(page_html, page_url):
    init = re.search(r'initCDN(Series|Movies)Events\(\s*(\d+)\s*,\s*(\d+)', page_html)
    if not init:
        title = page_title(page_html)
        lowered = (page_html or '').lower()
        if 'loginform' in lowered or 'вход на hdrezka' in title.lower():
            raise RezkaError('Rezka требует вход в аккаунт с этого IP сервера (страница «%s»)' % (title or 'вход'))
        raise RezkaError('Rezka не отдала данные плеера: пришла страница «%s», %d байт. Если это Anubis, вход или блокировка — проблема в IP сервера, а не в разметке' % (title or 'без заголовка', len(page_html or '')))

    is_series = init.group(1) == 'Series'
    film_id = init.group(2)
    default_translator = init.group(3)
    favs_match = re.search(r'id="ctrl_favs"\s+value="([^"]*)"', page_html)
    favs = favs_match.group(1) if favs_match else ''
    title_match = re.search(r'<title>(.*?)</title>', page_html, re.S)
    title = strip_tags(title_match.group(1)) if title_match else ''
    title = re.sub(r'^(Смотреть|Сериал|Фильм|Мультсериал|Мультфильм|Аниме)\s+', '', title, flags=re.I)
    title = re.split(r'\s+онлайн\s+', title, flags=re.I)[0].strip()

    translators = []
    seen = set()
    for tag_match in re.finditer(r'<(a|li)\b[^>]*b-translator__item[^>]*>.*?</\1>', page_html, re.S):
        tag = tag_match.group(0)
        id_match = re.search(r'data-translator_id="(\d+)"', tag)
        if not id_match:
            continue
        translator_id = id_match.group(1)
        if translator_id in seen:
            continue
        seen.add(translator_id)
        name_match = re.search(r'title="([^"]*)"', tag) or re.search(r'>([^<]+)<', tag)
        name = html.unescape(name_match.group(1)).strip() if name_match else ('Перевод %s' % translator_id)
        flag = lambda key: 1 if re.search(r'data-%s="1"' % key, tag) else 0
        translators.append({
            'id': translator_id,
            'name': name,
            'camrip': flag('camrip'),
            'ads': flag('ads'),
            'director': flag('director'),
            'subtitles': bool(re.search(r'субтитр', name, re.I)) and not re.search(r'озвуч|дубляж', name, re.I),
        })

    if not translators:
        translators = [{'id': default_translator, 'name': 'По умолчанию', 'camrip': 0, 'ads': 0, 'director': 0, 'subtitles': False}]

    # Озвучки — первыми, чисто субтитровые — в конце
    translators.sort(key=lambda item: (item['subtitles'], item['name'].lower()))

    return {
        'film_id': film_id,
        'is_series': is_series,
        'favs': favs,
        'default_translator': default_translator,
        'title': title or 'Rezka',
        'page_url': page_url,
        'translators': translators,
        'region_blocked': bool(re.search(r'не доступно в вашем регионе', page_html, re.I)),
    }


def parse_episodes(episodes_html):
    seasons = {}
    for tag_match in re.finditer(r'<(a|li)\b[^>]*b-simple_episode__item[^>]*>.*?</\1>', episodes_html or '', re.S):
        tag = tag_match.group(0)
        season_match = re.search(r'data-season_id="(\d+)"', tag)
        episode_match = re.search(r'data-episode_id="(\d+)"', tag)
        if not season_match or not episode_match:
            continue
        name = strip_tags(tag)
        try:
            season = int(season_match.group(1))
            episode = int(episode_match.group(1))
        except ValueError:
            continue
        seasons.setdefault(season, {})[episode] = name or ('Серия %s' % episode)
    return seasons


def fetch_episodes(domain, page, translator_id):
    session = get_session(domain)
    data = {
        'id': page['film_id'],
        'translator_id': translator_id,
        'action': 'get_episodes',
        'favs': page.get('favs') or '',
    }
    try:
        response = rezka_http(
            domain, session, 'POST', domain + '/ajax/get_cdn_series/',
            params={'t': int(time.time() * 1000)},
            data=data,
            headers={
                'Referer': page['page_url'],
                'Origin': domain,
                'X-Requested-With': 'XMLHttpRequest',
            },
            timeout=30,
        )
        payload = response.json()
    except (requests.RequestException, RezkaError, ValueError) as exc:
        raise RezkaError('Rezka не отдала список серий: %s' % exc)

    if not isinstance(payload, dict) or not payload.get('success'):
        message = payload.get('message') if isinstance(payload, dict) else ''
        raise RezkaError(message or 'Rezka не отдала список серий')

    raw = parse_episodes(payload.get('episodes') or '')
    if not raw:
        raise RezkaError('У Rezka нет серий для этой озвучки')

    result = []
    for season in sorted(raw, key=lambda number: (number == 0, number)):
        episodes = [
            {'episode': episode, 'title': raw[season][episode] or ('Серия %s' % episode)}
            for episode in sorted(raw[season])
        ]
        result.append({'season': season, 'episodes': episodes})

    return result


def decode_trash(value):
    if not isinstance(value, str) or not value:
        return ''
    if not value.startswith('#'):
        return html.unescape(value)

    payload = value[2:]
    for token in TRASH_TOKENS:
        encoded = base64.b64encode(token.encode()).decode()
        payload = payload.replace('//_//' + encoded, '')

    payload += '=' * (-len(payload) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(payload.encode()).decode('utf-8', 'ignore').strip()
            if decoded:
                return decoded
        except (binascii.Error, ValueError):
            continue
    return ''


def parse_playlist(decoded):
    result = []
    for part in re.split(r',(?=\[)', decoded):
        label_match = re.search(r'\[([^\]]+)\]', part)
        label = label_match.group(1).strip() if label_match else ''
        body = part[label_match.end():] if label_match else part
        urls = [url.strip() for url in body.split(' or ') if url.strip().startswith(('http', '//'))]
        if not urls:
            continue
        hls = [url for url in urls if '.m3u8' in url.lower()]
        chosen = hls[0] if hls else urls[-1]
        digits = re.match(r'(\d{3,4})', label)
        result.append({
            'label': label or 'Авто',
            'height': int(digits.group(1)) if digits else 0,
            'url': ('https:' + chosen) if chosen.startswith('//') else chosen,
        })

    if not result and decoded.startswith(('http', '//')):
        url = ('https:' + decoded) if decoded.startswith('//') else decoded
        result.append({'label': 'Авто', 'height': 0, 'url': url})

    result.sort(key=lambda item: item['height'])
    return result


def choose_stream(variants, quality):
    if not variants:
        raise RezkaError('Rezka вернула пустой список потоков')
    requested = str(quality or 'auto')
    if requested.isdigit():
        wanted = int(requested)
        exact = [item for item in variants if item['height'] == wanted]
        if exact:
            return exact[-1]
        lower = [item for item in variants if 0 < item['height'] <= wanted]
        if lower:
            return max(lower, key=lambda item: item['height'])
        # Запрошено качество ниже минимального — отдаём минимальное,
        # а не максимальное: иначе «480p» на слабом канале давал 1080p
        measured = [item for item in variants if item['height'] > 0]
        if measured:
            return min(measured, key=lambda item: item['height'])
    return variants[-1]


def resolve_stream(domain, page_url, film_id, favs, translator_id, action,
                   season='', episode='', quality='auto', flags=None):
    key = (domain, film_id, translator_id, action, str(season), str(episode), str(quality), tuple(sorted((flags or {}).items())))
    cached = cache_get(_stream_cache, key)
    if cached is not None:
        return cached

    session = get_session(domain)
    data = {
        'id': film_id,
        'translator_id': translator_id,
        'action': 'get_stream' if action == 'get_stream' else 'get_movie',
        'favs': favs or '',
    }
    if action == 'get_stream':
        data.update({'season': season, 'episode': episode})
    elif flags:
        data.update({'is_camrip': flags.get('camrip', 0), 'is_ads': flags.get('ads', 0), 'is_director': flags.get('director', 0)})

    try:
        response = rezka_http(
            domain, session, 'POST', domain + '/ajax/get_cdn_series/',
            params={'t': int(time.time() * 1000)},
            data=data,
            headers={
                'Referer': page_url,
                'Origin': domain,
                'X-Requested-With': 'XMLHttpRequest',
            },
            timeout=30,
        )
        payload = response.json()
    except (requests.RequestException, RezkaError, ValueError) as exc:
        raise RezkaError('Rezka не отдала поток: %s' % exc)

    if not isinstance(payload, dict) or not payload.get('success'):
        message = payload.get('message') if isinstance(payload, dict) else ''
        raise RezkaError(message or 'Rezka не отдала поток')

    raw_url = payload.get('url')
    if not raw_url:
        hint = ' Rezka вернула пустой поток. Обычно это гео-блокировка, Premium-контент или недоступное зеркало.'
        raise RezkaError((payload.get('message') or 'Поток недоступен.') + hint)

    decoded = decode_trash(raw_url)
    variants = parse_playlist(decoded)
    chosen = choose_stream(variants, quality)

    result = {
        'url': chosen['url'],
        'quality': chosen['height'] or chosen['label'],
        'label': chosen['label'],
        'variants': [{'label': item['label'], 'height': item['height'], 'url': item['url']} for item in variants],
        'subtitles': [],
    }

    subtitle = payload.get('subtitle')
    if subtitle:
        result['subtitles'] = [{'label': 'Субтитры Rezka', 'url': normalize_url(subtitle, domain)}]

    cache_set(_stream_cache, key, result, STREAM_TTL)
    return result


def normalize_url(value, domain=''):
    value = html.unescape((value or '').strip())
    if value.startswith('//'):
        return 'https:' + value
    if value.startswith('/'):
        return domain + value
    return value


def get_library(domain, title, original_title, year, is_series, page_url=''):
    key = (domain, page_url or '', normalize(title), normalize(original_title), str(year), bool(is_series))
    cached = cache_get(_library_cache, key)
    if cached is not None:
        return cached

    if page_url:
        page_html, final_url = fetch_page(domain, page_url)
        page = parse_page(page_html, final_url)
        found_title = page['title']
    else:
        candidates = []
        for query in (title, original_title):
            candidates.extend(search_items(domain, query))
        item = choose_result(candidates, title, original_title, year, is_series)
        if not item:
            raise RezkaError('Rezka не нашла этот фильм по названию')
        page_html, final_url = fetch_page(domain, item['url'])
        page = parse_page(page_html, final_url)
        found_title = item['title'] or page['title']

    default_translator = page['default_translator']
    translator = next((item for item in page['translators'] if item['id'] == default_translator), page['translators'][0])
    seasons = []
    warning = ''

    if page['is_series']:
        try:
            seasons = fetch_episodes(domain, page, translator['id'])
        except RezkaError as exc:
            warning = str(exc)
            try:
                seasons = fetch_episodes(domain, page, page['translators'][0]['id'])
                translator = page['translators'][0]
            except RezkaError:
                seasons = []

    library = {
        'success': True,
        'service': 'rezka',
        'type': 'serial' if page['is_series'] else 'movie',
        'title': found_title,
        'page_url': page['page_url'],
        'film_id': page['film_id'],
        'favs': page['favs'],
        'domain': domain,
        'translators': page['translators'],
        'translator': translator['id'],
        'seasons': seasons,
        'region_blocked': page['region_blocked'],
        'warning': warning,
    }
    cache_set(_library_cache, key, library, LIBRARY_TTL)
    return library


def get_seasons(domain, page_url, translator_id):
    key = (domain, page_url, str(translator_id))
    cached = cache_get(_season_cache, key)
    if cached is not None:
        return cached

    page_html, final_url = fetch_page(domain, page_url)
    page = parse_page(page_html, final_url)
    seasons = fetch_episodes(domain, page, translator_id)
    result = {
        'success': True,
        'service': 'rezka',
        'page_url': final_url,
        'film_id': page['film_id'],
        'favs': page['favs'],
        'translator': str(translator_id),
        'seasons': seasons,
        'translators': page['translators'],
        'region_blocked': page['region_blocked'],
    }
    cache_set(_season_cache, key, result, SEASON_TTL)
    return result


def is_forbidden_target(url):
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return True
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return True
    hostname = parsed.hostname.lower()
    if hostname in ('localhost', '127.0.0.1', '::1') or hostname.endswith('.local'):
        return True
    try:
        address = ipaddress.ip_address(hostname)
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            return True
    except ValueError:
        pass
    return False


def rezka_diag(domain, title, year, is_series):
    # Диагностика: что именно приходит с IP сервера. Вызывать так:
    # /api/rezka/diag?title=...&year=...&is_series=1&domain=https://rezka.ag
    global REZKA_DIAG_MODE
    del REZKA_TRACE[:]
    REZKA_DIAG_MODE = True
    started = time.time()
    result = {'ok': False, 'domain': domain, 'server_time': time.strftime('%Y-%m-%d %H:%M:%S')}
    try:
        for store in (_library_cache, _stream_cache, _season_cache):
            with _cache_lock:
                store.clear()
        library = get_library(domain, title, '', year, is_series)
        result['ok'] = True
        result['result'] = {
            'type': library.get('type'),
            'title': library.get('title'),
            'page_url': library.get('page_url'),
            'translators': len(library.get('translators') or []),
            'seasons': len(library.get('seasons') or []),
        }
    except Exception as exc:
        result['error'] = str(exc)
    finally:
        REZKA_DIAG_MODE = False
    result['ms'] = int((time.time() - started) * 1000)
    result['trace'] = list(REZKA_TRACE)
    try:
        result['cookies'] = list(get_session(domain).cookies.keys())
    except Exception:
        pass
    return result


class CollapsBackendHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges, Location')
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def get_base_url(self):
        host = self.headers.get('Host', 'localhost:7860')
        proto = self.headers.get('X-Forwarded-Proto', 'http')
        return f"{proto}://{host}"

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        base_url = self.get_base_url()

        if parsed.path == '/v5.1_collaps.js':
            base_dir = os.path.dirname(os.path.abspath(__file__))
            file_path = os.path.join(base_dir, 'v5.1_collaps.js')
            print(f"[DEBUG] Ищу плагин по пути: {file_path} | Существует: {os.path.exists(file_path)}")
            if os.path.exists(file_path):
                self.send_response(200)
                self.send_header('Content-Type', 'application/javascript; charset=utf-8')
                self.end_headers()
                with open(file_path, 'rb') as f:
                    self.wfile.write(f.read())
            else:
                print(f"[DEBUG] Файлы в папке: {os.listdir(base_dir)}")
                self.send_error(404, 'Not found')
            return

        # Домен Rezka (зеркало) проверяем по списку разрешённых
        try:
            domain = clean_domain(params.get('domain', [''])[0]) if params.get('domain') else REZKA_DOMAIN
        except RezkaError as exc:
            self.send_json({'error': str(exc)}, 502)
            return

        if parsed.path == '/api/rezka/diag':
            try:
                self.send_json(rezka_diag(
                    domain,
                    params.get('title', [''])[0],
                    params.get('year', [''])[0],
                    params.get('is_series', ['0'])[0] in ('1', 'true', 'yes'),
                ))
            except Exception as exc:
                self.send_json({'error': str(exc)}, 502)
            return

        if parsed.path == '/api/collaps':
            kp_id = params.get('kp', [''])[0]
            imdb_id = params.get('imdb', [''])[0]
            result = self.parse_collaps(kp_id, imdb_id, base_url)
            self.send_json(result)

        elif parsed.path == '/api/kodik':
            result = self.parse_kodik(
                params.get('kp', [''])[0],
                params.get('imdb', [''])[0],
                params.get('title', [''])[0],
                params.get('voice', [''])[0],
                params.get('season', [''])[0],
            )
            self.send_json(result)

        elif parsed.path == '/api/rezka':
            try:
                library = get_library(
                    domain,
                    params.get('title', [''])[0],
                    params.get('original_title', [''])[0],
                    params.get('year', [''])[0],
                    params.get('is_series', [''])[0] in ('1', 'true', 'yes'),
                    params.get('url', [''])[0],
                )
                self.send_json(library)
            except RezkaError as exc:
                self.send_json({'error': str(exc)}, 502)

        elif parsed.path == '/api/rezka/season':
            try:
                page_url = params.get('url', [''])[0]
                if not page_url:
                    self.send_json({'error': 'Не передана ссылка на страницу Rezka'}, 400)
                    return
                result = get_seasons(domain, page_url, params.get('translator', [''])[0])
                self.send_json(result)
            except RezkaError as exc:
                self.send_json({'error': str(exc)}, 502)

        elif parsed.path in ('/api/rezka/stream', '/play'):
            try:
                page_url = params.get('url', [''])[0]
                if not page_url:
                    self.send_json({'error': 'Не передана ссылка на страницу Rezka'}, 400)
                    return

                action = params.get('action', ['get_stream'])[0]
                stream = resolve_stream(
                    domain,
                    page_url,
                    params.get('film_id', [''])[0],
                    params.get('favs', [''])[0],
                    params.get('translator', [''])[0] or '0',
                    action,
                    params.get('season', [''])[0],
                    params.get('episode', [''])[0],
                    params.get('quality', ['auto'])[0],
                    {
                        'camrip': params.get('camrip', ['0'])[0],
                        'ads': params.get('ads', ['0'])[0],
                        'director': params.get('director', ['0'])[0],
                    },
                )

                proxied = self.proxy_url(stream['url'], page_url)

                if parsed.path == '/play':
                    self.send_response(302)
                    self.send_header('Location', proxied)
                    self.end_headers()
                    return

                stream['success'] = True
                stream['proxied'] = proxied
                self.send_json(stream)
            except RezkaError as exc:
                self.send_json({'error': str(exc)}, 502)

        elif parsed.path == '/proxy':
            target_url = params.get('url', [''])[0]
            audio_idx = params.get('audio', [''])[0]
            ref = params.get('ref', [''])[0]
            self.proxy_stream(target_url, base_url, audio_idx, ref)

        elif parsed.path == '/proxy_dash':
            base_part = params.get('base', [''])[0]
            file_part = params.get('file', [''])[0]
            full_target = base_part + file_part
            self.proxy_stream(full_target, base_url)

        else:
            # Красивый алиас /collaps.js отдает my_plugin.js
            if parsed.path == '/collaps.js':
                self.path = '/my_plugin.js'
            super().do_GET()

    def send_json(self, data, status_code=200):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------ Kodik
    def kodik_search(self, kp_id, imdb_id, title):
        """Поиск в Kodik. Сначала пробуем ID, при пустой выдаче - название."""
        variants = []
        if kp_id:
            variants.append(("kinopoisk_id", kp_id))
        if imdb_id:
            variants.append(("imdb_id", imdb_id))
        if title:
            variants.append(("title", title))
        if not variants:
            return None, "Нет Kinopoisk ID или IMDb ID"

        last_error = None
        for key, value in variants:
            for token in KODIK_TOKENS:
                params = {
                    "token": token,
                    key: value,
                    "with_seasons": "true",
                    "with_episodes": "true",
                    "limit": "12",
                }
                try:
                    r = requests.post(KODIK_API + "/search", params=params,
                                      headers={"User-Agent": KODIK_UA}, timeout=15)
                    if r.status_code == 401:
                        last_error = "Неверный токен Kodik"
                        continue
                    data = r.json()
                except Exception as e:
                    last_error = str(e)
                    continue

                if not isinstance(data, dict):
                    continue
                if data.get("error"):
                    last_error = data["error"]
                    continue
                if data.get("results"):
                    return data, None
                last_error = None  # ID корректный, просто ничего не найдено
                break
            if last_error is None and key != "title":
                # ID прошёл, но выдача пустая - пробуем название ниже
                continue
        return None, last_error or "Ничего не найдено в Kodik"

    @staticmethod
    def kodik_pick(data, kp_id, imdb_id):
        results = data.get("results") or []
        if not results:
            return None
        for r in results:
            if kp_id and str(r.get("kinopoisk_id") or "") == str(kp_id):
                return r
        for r in results:
            if imdb_id and str(r.get("imdb_id") or "") == str(imdb_id):
                return r
        return results[0]

    @staticmethod
    def kodik_decode(src):
        """Ссылки в ответе /ftor закодированы сдвигом букв на 18 и base64."""
        out = []
        for ch in src:
            o = ord(ch)
            if 97 <= o <= 122:
                out.append(chr((o - 97 + 18) % 26 + 97))
            elif 65 <= o <= 90:
                out.append(chr((o - 65 + 18) % 26 + 65))
            else:
                out.append(ch)
        text = "".join(out)
        text += "=" * (-len(text) % 4)
        try:
            return base64.b64decode(text).decode("utf-8", "ignore")
        except Exception:
            return ""

    def kodik_resolve(self, link):
        """Прямая ссылка на поток по ссылке плеера Kodik."""
        if not link:
            return ""
        if link.startswith("//"):
            link = "https:" + link
        elif not link.startswith("http"):
            link = "https://" + link

        m = KODIK_LINK_RE.match(link)
        if not m:
            return ""
        host, vtype, vid, vhash = m.group(1), m.group(2), m.group(3), m.group(4)
        cache_key = f"{host}/{vtype}/{vid}/{vhash}"

        with KODIK_LOCK:
            cached = KODIK_LINK_CACHE.get(cache_key)
        if cached and cached[1] > time.time():
            return cached[0]

        headers = {
            "User-Agent": KODIK_UA,
            "Referer": KODIK_REFERER,
            "X-Requested-With": "XMLHttpRequest",
        }
        url = f"https://{host}/ftor?type={vtype}&id={vid}&hash={vhash}"
        direct = ""
        try:
            r = requests.get(url, headers=headers, timeout=20)
            payload = r.json()
            links = payload.get("links") or {}

            best, best_n = None, -1
            for quality in links:
                try:
                    n = int(quality)
                except Exception:
                    n = 0
                if n > best_n:
                    best, best_n = quality, n

            if best and links[best]:
                direct = self.kodik_decode(links[best][0].get("src", ""))
        except Exception:
            direct = ""

        if direct:
            with KODIK_LOCK:
                KODIK_LINK_CACHE[cache_key] = (direct, time.time() + KODIK_CACHE_TTL)
        return direct

    def kodik_resolve_many(self, pairs):
        """pairs: [(ключ, ссылка)] -> [(ключ, прямая ссылка)]"""
        pairs = [(k, v) for k, v in pairs if v]
        if not pairs:
            return []
        workers = min(8, len(pairs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda kv: (kv[0], self.kodik_resolve(kv[1])), pairs))

    @staticmethod
    def kodik_translations(results, picked):
        """Озвучки Kodik - это отдельные результаты поиска с одним материалом.

        Каждая озвучка заведена под своим id (serial-18144, serial-19554 ...),
        поэтому сравниваем по id, КиноПоиску, IMDb и - при поиске по названию -
        по совпадению названия.
        """
        picked_kp = str(picked.get("kinopoisk_id") or "")
        picked_imdb = str(picked.get("imdb_id") or "")
        picked_title = str(picked.get("title") or "")

        same = []
        for r in results:
            if r.get("id") == picked.get("id"):
                same.append(r)
            elif picked_kp and str(r.get("kinopoisk_id") or "") == picked_kp:
                same.append(r)
            elif picked_imdb and str(r.get("imdb_id") or "") == picked_imdb:
                same.append(r)
            elif not picked_kp and not picked_imdb and picked_title \
                    and str(r.get("title") or "") == picked_title:
                same.append(r)

        if not same:
            same = [picked]

        out = []
        seen = set()
        for r in same:
            tr = r.get("translation") or {}
            tid = str(tr.get("id") or "")
            if not tid or tid in seen:
                continue
            seen.add(tid)
            out.append({
                "id": tid,
                "name": tr.get("title") or "Озвучка",
                "link": r.get("link") or "",
                "result": r,
            })
        return out

    def parse_kodik(self, kp_id, imdb_id, title, voice, season):
        data, err = self.kodik_search(kp_id, imdb_id, title)
        if err:
            return {"error": err}

        results = data.get("results") or []
        picked = self.kodik_pick(data, kp_id, imdb_id)
        if not picked:
            return {"error": "Не найдено в Kodik"}

        translations = self.kodik_translations(results, picked)
        if not translations:
            return {"error": "Нет озвучек в Kodik"}

        chosen_idx = 0
        if voice:
            for i, t in enumerate(translations):
                if t["id"] == str(voice):
                    chosen_idx = i
                    break
        chosen = translations[chosen_idx]

        voices = [{"name": t["name"], "stream_idx": t["id"]} for t in translations]
        movie_title = (picked.get("title") or chosen["result"].get("title") or "Видео")

        is_serial = "serial" in str(picked.get("type") or "")
        seasons_map = chosen["result"].get("seasons") or {}

        if is_serial and seasons_map:
            def skey(k):
                try:
                    return int(k)
                except Exception:
                    return 0

            keys = sorted(seasons_map.keys(), key=skey)
            season_list = [skey(k) for k in keys]

            cur_key = None
            if season:
                for k in keys:
                    if str(skey(k)) == str(season):
                        cur_key = k
                        break
            if cur_key is None:
                cur_key = keys[0]

            eps_map = seasons_map[cur_key].get("episodes") or {}
            ep_nums = sorted(eps_map.keys(),
                             key=lambda x: int(x) if str(x).isdigit() else 0)
            resolved = dict(self.kodik_resolve_many([(n, eps_map[n]) for n in ep_nums]))

            episodes = []
            for n in ep_nums:
                hls = resolved.get(n) or ""
                if not hls:
                    continue
                try:
                    e_num = int(n)
                except Exception:
                    e_num = len(episodes) + 1
                episodes.append({
                    "episode": e_num,
                    "title": "",
                    "raw_hls": "",
                    "hls": hls,
                    "dash": "",
                    "voices": voices,
                    "subtitles": [],
                })

            if not episodes:
                return {"error": "Не удалось получить серии Kodik"}

            return {
                "success": True,
                "service": "kodik",
                "type": "serial",
                "title": movie_title,
                "voice_index": chosen_idx,
                "season_list": season_list,
                "season": skey(cur_key),
                "seasons": [{"season": skey(cur_key), "episodes": episodes}],
            }

        # Фильм: озвучки отдаём сразу все, каждая - отдельным вариантом
        resolved = dict(self.kodik_resolve_many(
            [(t["id"], t["link"]) for t in translations[:6]]
        ))
        variants = []
        for i, t in enumerate(translations[:6]):
            hls = resolved.get(t["id"]) or ""
            if not hls:
                continue
            variants.append({"voice": t["name"], "hls": hls, "dash": ""})

        if not variants:
            return {"error": "Не удалось получить поток Kodik"}

        return {
            "success": True,
            "service": "kodik",
            "type": "movie",
            "title": movie_title,
            "voice_index": chosen_idx,
            "variants": variants,
            "subtitles": [],
        }

    # ----------------------------------------------------------------- Proxy
    def proxy_url(self, direct, referer):
        return '%s/proxy?url=%s&ref=%s' % (
            self.get_base_url(),
            urllib.parse.quote(direct, safe=''),
            urllib.parse.quote(referer or 'https://rezka.ag/', safe=''),
        )

    def proxy_stream(self, target_url, base_url, audio_idx='', ref=''):
        if not target_url:
            self.send_error(400, "Missing url")
            return

        # SSRF-защита для проксирования по ref (Rezka)
        if ref and is_forbidden_target(target_url):
            self.send_error(400, 'Bad or forbidden url')
            return

        if ref:
            # Rezka: Referer/Origin берём из ref (страница зеркала)
            ref_parsed = urllib.parse.urlparse(ref)
            origin = '%s://%s' % (ref_parsed.scheme, ref_parsed.netloc) if ref_parsed.netloc else 'https://rezka.ag'
            headers = {
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                "Referer": ref,
                "Origin": origin,
            }
        else:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": STREAM_REFERER,
                "Origin": "https://delivembd.ws"
            }

        # Пробрасываем Range-заголовок для корректной перемотки и сегментов DASH/MP4
        client_range = self.headers.get('Range')
        if client_range:
            headers['Range'] = client_range

        # ref пробрасываем в переписанные ссылки плейлиста, иначе сегменты
        # Rezka потеряют Referer и CDN их не отдаст
        ref_qs = ('&ref=' + urllib.parse.quote(ref, safe='')) if ref else ''

        try:
            r = requests.get(target_url, headers=headers, stream=True, timeout=15)
            content_type = r.headers.get('Content-Type', 'application/octet-stream')

            # 1. DASH (.mpd) для 1080p: переписываем пути сегментов на наш прокси
            if '.mpd' in target_url or 'dash+xml' in content_type.lower():
                xml_text = r.text

                # Определяем базовый URL: либо из первого <BaseURL>, либо из адреса самого .mpd
                bases = re.findall(r'<BaseURL>(.*?)</BaseURL>', xml_text)
                if bases:
                    effective_base = urllib.parse.urljoin(target_url, bases[0].strip())
                    # Удаляем все теги <BaseURL>, так как каждый путь будет проксирован явно
                    xml_text = re.sub(r'<BaseURL>.*?</BaseURL>', '', xml_text)
                else:
                    effective_base = target_url

                def repl_dash_attr(m):
                    attr_name = m.group(1)   # initialization или media
                    # Превращаем &amp; обратно в обычный &, иначе CDN отдает 410 Gone
                    rel_path = html.unescape(m.group(2).strip())
                    abs_url = urllib.parse.urljoin(effective_base, rel_path)
                    # Оставляем '$' нетронутым, чтобы dash.js мог подставить $Number$ и $RepresentationID$
                    encoded = urllib.parse.quote(abs_url, safe='$')
                    return f'{attr_name}="{base_url}/proxy?url={encoded}{ref_qs}"'

                xml_text = re.sub(r'(initialization|media)="([^"]+)"', repl_dash_attr, xml_text)

                body = xml_text.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/dash+xml')
                self.end_headers()
                self.wfile.write(body)
                return

            # 2. HLS (.m3u8) для 720p
            if '.m3u8' in target_url or 'mpegurl' in content_type.lower():
                text = r.text
                lines = []
                audio_counter = 0

                for line in text.splitlines():
                    s = line.strip()
                    if s and not s.startswith('#'):
                        abs_url = urllib.parse.urljoin(target_url, s)
                        lines.append(f"{base_url}/proxy?url={urllib.parse.quote(abs_url, safe='')}{ref_qs}")
                    elif s.startswith('#EXT-X-MEDIA:') and 'TYPE=AUDIO' in s:
                        # Переключаем DEFAULT=YES на выбранную дорожку
                        if audio_idx.isdigit():
                            target_i = int(audio_idx)
                            if 'GROUP-ID="audio0"' in s:
                                is_sel = (audio_counter == target_i)
                                audio_counter += 1
                                s = re.sub(r'DEFAULT=(YES|NO)', f'DEFAULT={"YES" if is_sel else "NO"}', s)
                                s = re.sub(r'AUTOSELECT=(YES|NO)', f'AUTOSELECT={"YES" if is_sel else "NO"}', s)

                        def repl_uri(m):
                            abs_u = urllib.parse.urljoin(target_url, m.group(1))
                            return f'URI="{base_url}/proxy?url={urllib.parse.quote(abs_u, safe="")}{ref_qs}"'

                        lines.append(re.sub(r'URI="([^"]+)"', repl_uri, s))
                    else:
                        lines.append(line)

                body = "\n".join(lines).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.end_headers()
                self.wfile.write(body)
                return

            # 3. Видео/аудио сегменты и субтитры
            self.send_response(r.status_code)
            self.send_header('Content-Type', content_type)
            for h_name in ('Content-Length', 'Content-Range', 'Accept-Ranges'):
                if h_name in r.headers:
                    self.send_header(h_name, r.headers[h_name])
            self.end_headers()
            for chunk in r.iter_content(chunk_size=65536):
                if chunk:
                    self.wfile.write(chunk)
        except Exception as e:
            self.send_error(502, str(e))

    def wrap_url(self, raw_url, base_url, audio_idx=''):
        if not raw_url:
            return ""
        q = f"{base_url}/proxy?url={urllib.parse.quote(raw_url, safe='')}"
        if audio_idx != '':
            q += f"&audio={audio_idx}"
        return q

    def extract_voices(self, audio_obj):
        if not isinstance(audio_obj, dict):
            return []
        names = audio_obj.get("names", [])
        order = audio_obj.get("order", [])
        if order and len(order) == len(names):
            return [{"name": names[idx], "stream_idx": pos} for pos, idx in enumerate(order) if idx < len(names)]
        return [{"name": n, "stream_idx": i} for i, n in enumerate(names)]

    def extract_json_array(self, text, key):
        m = re.search(rf'{key}\s*:\s*\[', text)
        if not m:
            return None
        start = m.end() - 1
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if esc:
                esc = False
                continue
            if ch == '\\':
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
            elif not in_str:
                if ch == '[':
                    depth += 1
                elif ch == ']':
                    depth -= 1
                    if depth == 0:
                        return json.loads(text[start:i + 1])
        return None

    def parse_collaps(self, kp_id, imdb_id, base_url):
        if kp_id:
            embed_url = f"{COLLAPS_EMBED_HOST}/embed/kp/{kp_id}"
        elif imdb_id:
            embed_url = f"{COLLAPS_EMBED_HOST}/embed/imdb/{imdb_id}"
        else:
            return {"error": "Нет Kinopoisk ID или IMDb ID"}

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": FAKE_REFERER
        }

        try:
            page_html = requests.get(embed_url, headers=headers, timeout=10).text
            script_match = re.search(r'makePlayer\(\s*(\{.*?\})\s*\);', page_html, re.DOTALL)
            if not script_match:
                return {"error": "Видео не найдено на Collaps"}

            js_text = script_match.group(1)
            title_m = re.search(r'title\s*:\s*["\'](.*?)["\']', js_text)
            title = title_m.group(1) if title_m else "Видео"

            # Проверяем, сериал ли это
            raw_seasons = self.extract_json_array(js_text, 'seasons')
            if raw_seasons:
                seasons_out = []
                for s in raw_seasons:
                    eps_out = []
                    for ep in s.get("episodes", []):
                        raw_hls = ep.get("hls", "")
                        raw_dash = ep.get("dash") or ep.get("dasha") or ""
                        voices = self.extract_voices(ep.get("audio", {}))
                        subs = [
                            {"label": c.get("name", "Субтитры"), "url": self.wrap_url(c.get("url"), base_url)}
                            for c in (ep.get("cc") or []) if c.get("url")
                        ]
                        eps_out.append({
                            "episode": int(ep.get("episode") or 1),
                            "title": ep.get("title", ""),
                            "raw_hls": raw_hls,
                            "hls": self.wrap_url(raw_hls, base_url),
                            "dash": self.wrap_url(raw_dash, base_url),
                            "voices": voices,
                            "subtitles": subs
                        })
                    eps_out.sort(key=lambda x: x["episode"])
                    seasons_out.append({
                        "season": int(s.get("season") or 1),
                        "episodes": eps_out
                    })
                seasons_out.sort(key=lambda x: x["season"])
                return {"success": True, "type": "serial", "title": title, "seasons": seasons_out}

            # Иначе это фильм
            hls_m = re.search(r'hls\s*:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']', js_text)
            raw_hls = hls_m.group(1) if hls_m else ""

            dash_m = re.search(r'dasha?\s*:\s*["\'](https?://[^"\']+\.mpd[^"\']*)["\']', js_text)
            raw_dash = dash_m.group(1) if dash_m else ""

            voices = []
            audio_m = re.search(r'audio\s*:\s*(\{.*?\})', js_text, re.DOTALL)
            if audio_m:
                try:
                    voices = self.extract_voices(json.loads(audio_m.group(1)))
                except Exception:
                    pass

            subs = []
            cc_m = re.search(r'cc\s*:\s*(\[.*?\])', js_text, re.DOTALL)
            if cc_m:
                try:
                    for c in json.loads(cc_m.group(1)):
                        if c.get("url"):
                            subs.append({"label": c.get("name", "Субтитры"), "url": self.wrap_url(c.get("url"), base_url)})
                except Exception:
                    pass

            variants = []
            if voices:
                for v in voices:
                    variants.append({
                        "voice": v["name"],
                        "hls": self.wrap_url(raw_hls, base_url, str(v["stream_idx"])),
                        "dash": self.wrap_url(raw_dash, base_url)
                    })
            else:
                variants.append({
                    "voice": "По умолчанию",
                    "hls": self.wrap_url(raw_hls, base_url),
                    "dash": self.wrap_url(raw_dash, base_url)
                })

            return {
                "success": True,
                "type": "movie",
                "title": title,
                "variants": variants,
                "subtitles": subs
            }
        except Exception as e:
            return {"error": str(e)}


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 7860))
    print(f"Сервер Collaps/Kodik/Rezka запущен на порту {port}, домен Rezka: {REZKA_DOMAIN}...")
    ThreadingHTTPServer(('0.0.0.0', port), CollapsBackendHandler).serve_forever()
