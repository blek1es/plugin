import os
import re
import html
import json
import urllib.parse
import requests
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

COLLAPS_EMBED_HOST = "https://api.delivembd.ws"
FAKE_REFERER = "https://kinogo.biz"
STREAM_REFERER = "https://api.delivembd.ws/"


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
        host = self.headers.get('Host', '127.0.0.1:5500')
        proto = self.headers.get('X-Forwarded-Proto', 'https')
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

        elif parsed.path == '/proxy':
            target_url = params.get('url', [''])[0]
            audio_idx = params.get('audio', [''])[0]
            self.proxy_stream(target_url, base_url, audio_idx)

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

    def proxy_stream(self, target_url, base_url, audio_idx=''):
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
                    return f'{attr_name}="{base_url}/proxy?url={encoded}"'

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
                        lines.append(f"{base_url}/proxy?url={urllib.parse.quote(abs_url, safe='')}")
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
                            return f'URI="{base_url}/proxy?url={urllib.parse.quote(abs_u, safe="")}"'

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
    print(f"Сервер Collaps запущен на порту {port}...")
    ThreadingHTTPServer(('0.0.0.0', port), CollapsBackendHandler).serve_forever()








