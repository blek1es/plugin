import os
import re
import html
import json
import base64
import time
import threading
import urllib.parse
import requests
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

COLLAPS_EMBED_HOST = "https://api.delivembd.ws"
FAKE_REFERER = "https://kinogo.biz"
STREAM_REFERER = "https://api.delivembd.ws/"

#--- Kodik -----------------------------------------------------------------
KODIK_API = "https://kodik-api.com"
KODIK_REFERER = "https://kodikplayer.com/"
KODIK_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

#Свои токены (переменная окружения KODIK_TOKEN, через запятую) идут первыми,
# публичный токен оставлен как запасной
KODIK_TOKENS = [t.strip() for t in os.environ.get("KODIK_TOKEN", "").split(",") if t.strip()]
KODIK_TOKENS += ["41dd95f84c21719b09d6c71182237a25"]

KODIK_LINK_RE = re.compile(
    r"^(?:https?:)?//([a-z0-9-]+.[a-z0-9.-]+)/([a-z]+)/(\d+)/([0-9a-fA-F]+)/(\d+p)"
)
KODIK_LOCK = threading.Lock()
KODIK_LINK_CACHE = {}
KODIK_CACHE_TTL = 1800

class CollapsBackendHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges')
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def get_base_url(self):
        host = self.headers.get('Host', '127.0.0.1:7860')
        proto = self.headers.get('X-Forwarded-Proto', 'http')
        return f"{proto}://{host}"

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        base_url = self.get_base_url()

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

        elif parsed.path == '/proxy':
            target_url = params.get('url', [''])[0]
            audio_idx = params.get('audio', [''])[0]
            ref_override = params.get('ref', [''])[0]
            voices_raw = params.get('voices', [''])[0]
            voices_list = [v for v in voices_raw.split('|') if v] if voices_raw else []
            self.proxy_stream(target_url, base_url, audio_idx, ref_override, voices_list)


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

    def send_json(self, data):
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode('utf-8'))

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
            elif (not picked_kp and not picked_imdb and picked_title
                  and str(r.get("title") or "") == picked_title):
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

    # ---------------------------------------------------------------- Collaps
    def proxy_stream(self, target_url, base_url, audio_idx='', ref_override='', voices_list=None):

        if not target_url:
            self.send_error(400, "Missing url")
            return

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": STREAM_REFERER,
            "Origin": "https://delivembd.ws"
        }

        # Пробрасываем Range-заголовок для корректной перемотки и сегментов DASH/MP4
        client_range = self.headers.get('Range')
        if client_range:
            headers['Range'] = client_range

        try:
            r = requests.get(target_url, headers=headers, stream=True, timeout=15)
            content_type = r.headers.get('Content-Type', 'application/octet-stream')
            ref_param = f"&ref={urllib.parse.quote(ref_override, safe='')}" if ref_override else ""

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
                    return f'{attr_name}="{base_url}/proxy?url={encoded}{ref_param}"'

                xml_text = re.sub(r'(initialization|media)="([^"]+)"', repl_dash_attr, xml_text)

                # Подставляем названия озвучек в <AdaptationSet> для аудиодорожек
                if voices_list:
                    dash_audio_idx = [0]

                    def add_dash_audio_label(m):
                        block = m.group(0)
                        if 'audio' in block.lower() and ('mimeType="audio' in block or 'contentType="audio"' in block or 'codecs="mp4a' in block or 'codecs="opus' in block):
                            idx = dash_audio_idx[0]
                            dash_audio_idx[0] += 1
                            if idx < len(voices_list):
                                safe_name = html.escape(voices_list[idx], quote=True)
                                # Вставляем label="..." и <Label>...</Label> в открывающий тег <AdaptationSet>
                                open_tag_m = re.match(r'<AdaptationSet\b[^>]*>', block)
                                if open_tag_m:
                                    open_tag = open_tag_m.group(0)
                                    if 'label="' in open_tag:
                                        new_open = re.sub(r'label="[^"]*"', f'label="{safe_name}"', open_tag)
                                    else:
                                        new_open = open_tag[:-1] + f' label="{safe_name}">'
                                    block = new_open + f'<Label>{safe_name}</Label>' + block[len(open_tag):]
                        return block

                    xml_text = re.sub(r'<AdaptationSet\b[^>]*>.*?</AdaptationSet>', add_dash_audio_label, xml_text, flags=re.DOTALL)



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
                        lines.append(f"{base_url}/proxy?url={urllib.parse.quote(abs_url, safe='')}{ref_param}")
                    elif s.startswith('#EXT-X-MEDIA:') and 'TYPE=AUDIO' in s:
                        if 'GROUP-ID="audio0"' in s or 'GROUP-ID=' not in s:
                            # Подменяем NAME="..." на реальное название озвучки
                            if voices_list and audio_counter < len(voices_list):
                                safe_v = voices_list[audio_counter].replace('"', "'")
                                if 'NAME="' in s:
                                    s = re.sub(r'NAME="[^"]*"', f'NAME="{safe_v}"', s)
                                else:
                                    s += f',NAME="{safe_v}"'

                            # Переключаем DEFAULT=YES на выбранную дорожку
                            if audio_idx.isdigit():
                                target_i = int(audio_idx)
                                is_sel = (audio_counter == target_i)
                                s = re.sub(r'DEFAULT=(YES|NO)', f'DEFAULT={"YES" if is_sel else "NO"}', s)
                                s = re.sub(r'AUTOSELECT=(YES|NO)', f'AUTOSELECT={"YES" if is_sel else "NO"}', s)

                            audio_counter += 1

                        def repl_uri(m):
                            abs_u = urllib.parse.urljoin(target_url, m.group(1))
                            return f'URI="{base_url}/proxy?url={urllib.parse.quote(abs_u, safe="")}{ref_param}"'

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
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            try:
                safe_msg = str(e).encode('ascii', 'ignore').decode('ascii') or 'Bad Gateway'
                self.send_error(502, safe_msg)
            except Exception:
                pass

    def wrap_url(self, raw_url, base_url, audio_idx='', voices=None):
        if not raw_url:
            return ""
        q = f"{base_url}/proxy?url={urllib.parse.quote(raw_url, safe='')}"
        if audio_idx != '':
            q += f"&audio={audio_idx}"
        if voices:
            # Передаем названия озвучек по порядку дорожек в потоке
            v_str = "|".join(str(v).replace('|', '/') for v in voices)
            q += f"&voices={urllib.parse.quote(v_str, safe='')}"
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
            script_match = re.search(r'makePlayer\s*\(\s*(\{.*?\})\s*\)\s*;', page_html, re.DOTALL)
            if not script_match:
                return {"error": "Видео не найдено на Collaps"}


            js_text = script_match.group(1)
            title_m = re.search(r'title\s*:\s*["\']([^"\']+)["\']', js_text)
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
                        audio_obj = ep.get("audio") or {}
                        raw_names = audio_obj.get("names", [])
                        voices = self.extract_voices(audio_obj)
                        subs = [
                            {"label": c.get("name", "Субтитры"), "url": self.wrap_url(c.get("url"), base_url)}
                            for c in (ep.get("cc") or []) if c.get("url")
                        ]
                        eps_out.append({
                            "episode": int(ep.get("episode") or 1),
                            "title": ep.get("title", ""),
                            "raw_hls": raw_hls,
                            "hls": self.wrap_url(raw_hls, base_url, voices=raw_names),
                            "dash": self.wrap_url(raw_dash, base_url, voices=raw_names),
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
            hls_m = re.search(r'hls\s*:\s*["\']([^"\']+)["\']', js_text)
            raw_hls = hls_m.group(1) if hls_m else ""

            dash_m = re.search(r'dasha?\s*:\s*["\']([^"\']+)["\']', js_text)
            raw_dash = dash_m.group(1) if dash_m else ""

            raw_names = []
            voices = []
            audio_m = re.search(r'audio\s*:\s*(\{.*?\})', js_text, re.DOTALL)
            if audio_m:
                try:
                    audio_obj = json.loads(audio_m.group(1))
                    raw_names = audio_obj.get("names", [])
                    voices = self.extract_voices(audio_obj)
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
                        "hls": self.wrap_url(raw_hls, base_url, str(v["stream_idx"]), voices=raw_names),
                        "dash": self.wrap_url(raw_dash, base_url, voices=raw_names)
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
    print(f"Сервер Collaps запущен на порту {port}...")
    ThreadingHTTPServer(('0.0.0.0', port), CollapsBackendHandler).serve_forever()

