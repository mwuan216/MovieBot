import os
import re
import json
import time
import asyncio
from urllib.parse import urlparse, urljoin
import html
import subprocess
import shutil
import urllib.request
import yt_dlp
from playwright.async_api import async_playwright
import config

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

from downloader import format_bytes, format_time


def probe_stream_duration(url: str, referer: str = None) -> int:
    """Sử dụng ffprobe để lấy chính xác thời lượng của luồng video/audio từ xa (giây)"""
    if not url or not config.FFPROBE_PATH or not os.path.exists(config.FFPROBE_PATH):
        return 0
    cmd = [
        config.FFPROBE_PATH,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "format=duration:stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
    ]
    if referer:
        cmd.extend(["-headers", f"Referer: {referer}\r\nUser-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)\r\n"])
    cmd.append(url)

    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        for line in res.stdout.strip().splitlines():
            val = line.strip()
            if val and val != "N/A":
                dur = float(val)
                if dur > 0:
                    return int(dur)
    except Exception:
        pass
    return 0

# Cross-platform Chrome / Chromium binary detection (Windows & Ubuntu/Linux)
CHROME_PATH = None
_chrome_candidates = [
    # Windows paths
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    # Ubuntu / Linux paths
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium-browser",
    "/usr/bin/chromium",
    "/snap/bin/chromium",
]
for _cand in _chrome_candidates:
    if os.path.exists(_cand):
        CHROME_PATH = _cand
        break

if not CHROME_PATH:
    CHROME_PATH = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

AUDIO_EXTENSIONS = ('.mp3', '.m4a', '.aac', '.flac', '.wav', '.ogg', '.opus', '.wma')
VIDEO_EXTENSIONS = ('.m3u8', '.mp4', '.mkv', '.webm')
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS + AUDIO_EXTENSIONS
BLOCKED_RESOURCE_TYPES = {'image', 'media', 'font', 'stylesheet'}
AD_DOMAINS = [
    "google-analytics", "doubleclick", "googletagservices", "googlesyndication",
    "clarity.ms", "adnxs", "popads", "propellerads", "adsterra", "exoclick",
    "trafficjunky", "syndication", "histats", "hotjar", "growcdnssedge",
    "stripchats", "myavlive", "marzaent", "greentrafsa", "topcams", "tsyndicate",
    "sacdnssedge", "whitetrafsa", "bkcdn", "nettrck", "luugy", "creative."
]

_PLAYWRIGHT_SEMAPHORE = None


def get_playwright_semaphore():
    global _PLAYWRIGHT_SEMAPHORE
    if _PLAYWRIGHT_SEMAPHORE is None:
        _PLAYWRIGHT_SEMAPHORE = asyncio.Semaphore(1)
    return _PLAYWRIGHT_SEMAPHORE


class PlaywrightPool:
    """
    Quản lý một Browser instance dùng chung duy nhất cho deep sniffing:
    - Chỉ tạo Browser một lần và tái sử dụng cho các yêu cầu sau.
    - Mỗi tác vụ sniff chỉ tạo/đóng BrowserContext siêu nhẹ (vài KB RAM).
    - Tự động đóng Browser sau 10 phút không hoạt động để giải phóng RAM cho VPS.
    - Giảm 300-600MB RAM và giảm độ trễ sniff xuống còn vài giây.
    """
    _pw = None
    _browser = None
    _lock = asyncio.Lock()
    _idle_task = None
    _last_active = 0.0
    IDLE_TIMEOUT_SECONDS = 600

    @classmethod
    async def get_browser(cls):
        async with cls._lock:
            cls._last_active = time.time()
            if cls._browser and cls._browser.is_connected():
                return cls._browser

            await cls._cleanup_locked()

            cls._pw = await async_playwright().start()
            launch_kwargs = {
                "headless": True,
                "args": [
                    '--headless=new',
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-blink-features=AutomationControlled',
                    '--mute-audio',
                    '--disable-notifications',
                    '--disable-extensions'
                ]
            }
            try:
                cls._browser = await cls._pw.chromium.launch(channel="chrome", **launch_kwargs)
            except Exception:
                if CHROME_PATH and os.path.exists(CHROME_PATH):
                    try:
                        cls._browser = await cls._pw.chromium.launch(executable_path=CHROME_PATH, **launch_kwargs)
                    except Exception:
                        cls._browser = await cls._pw.chromium.launch(**launch_kwargs)
                else:
                    cls._browser = await cls._pw.chromium.launch(**launch_kwargs)

            if cls._idle_task is None or cls._idle_task.done():
                cls._idle_task = asyncio.create_task(cls._idle_watcher())

            return cls._browser

    @classmethod
    async def _idle_watcher(cls):
        while True:
            await asyncio.sleep(60)
            async with cls._lock:
                if cls._browser and (time.time() - cls._last_active > cls.IDLE_TIMEOUT_SECONDS):
                    await cls._cleanup_locked()
                    break

    @classmethod
    async def _cleanup_locked(cls):
        if cls._browser:
            try:
                await cls._browser.close()
            except Exception:
                pass
            cls._browser = None
        if cls._pw:
            try:
                await cls._pw.stop()
            except Exception:
                pass
            cls._pw = None
        cleanup_zombie_playwright_browsers()

    @classmethod
    async def close(cls):
        async with cls._lock:
            if cls._idle_task and not cls._idle_task.done():
                cls._idle_task.cancel()
            await cls._cleanup_locked()


def cleanup_zombie_playwright_browsers():
    """Dọn dẹp triệt để các tiến trình Chrome/Chromium zombie mồ côi do Playwright để lại để chống leak RAM"""
    try:
        import psutil
        for proc in psutil.process_iter(['pid', 'name', 'cmdline', 'ppid']):
            try:
                name = proc.info.get('name') or ''
                if name.lower() in ('chrome.exe', 'chromium.exe', 'chrome', 'chromium'):
                    cmdline = " ".join(proc.info.get('cmdline') or []).lower()
                    is_pw = ('playwright' in cmdline or
                             'playwright_chromiumdev_profile' in cmdline or
                             '--remote-debugging-pipe' in cmdline)
                    ppid = proc.info.get('ppid')
                    parent_dead = not psutil.pid_exists(ppid) if ppid else True
                    if is_pw and parent_dead:
                        proc.kill()
                    elif 'playwright_chromiumdev_profile' in cmdline:
                        proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except Exception:
        pass


def parse_m3u8_info(content: str, duration: int = 0, base_url: str = "", return_urls: bool = False) -> tuple:
    """
    Bóc tách danh sách độ phân giải, ước tính dung lượng và sub-stream URL tương ứng từ M3U8 Master playlist.
    Hỗ trợ cả RESOLUTION=1920x1080 và NAME="720p".
    """
    if not content:
        return ([], {}, {}) if return_urls else ([], {})

    height_bandwidth = {}
    height_url = {}

    lines = content.splitlines()
    for i, line in enumerate(lines):
        line_s = line.strip()
        if line_s.startswith("#EXT-X-STREAM-INF:"):
            bw_match = re.search(r"BANDWIDTH=(\d+)", line_s)
            bw = int(bw_match.group(1)) if bw_match else 0

            res_match = re.search(r"RESOLUTION=\d+x(\d+)", line_s)
            h = int(res_match.group(1)) if res_match else 0
            if not h:
                name_match = re.search(r'NAME="?(\d{3,4})p?"?', line_s, re.IGNORECASE)
                h = int(name_match.group(1)) if name_match else 0

            sub_uri = None
            for j in range(i + 1, min(i + 6, len(lines))):
                next_l = lines[j].strip()
                if next_l and not next_l.startswith("#"):
                    sub_uri = next_l
                    break

            if h and h >= 240:
                if h not in height_bandwidth or bw > height_bandwidth[h]:
                    height_bandwidth[h] = bw
                    if sub_uri and base_url:
                        height_url[h] = urljoin(base_url, sub_uri)
                    elif sub_uri:
                        height_url[h] = sub_uri

    if not height_bandwidth:
        res_matches = re.findall(r"RESOLUTION=\d+x(\d+)", content)
        if res_matches:
            for h in set(int(x) for x in res_matches):
                if h >= 240:
                    height_bandwidth[h] = 0
        else:
            name_matches = re.findall(r'NAME="?(\d{3,4})p?"?', content, re.IGNORECASE)
            for h in set(int(x) for x in name_matches):
                if h >= 240:
                    height_bandwidth[h] = 0

    if not height_bandwidth:
        return ([], {}, {}) if return_urls else ([], {})

    sorted_heights = sorted(height_bandwidth.keys(), reverse=True)
    qualities = [f"{h}p" for h in sorted_heights]
    quality_sizes = {}
    quality_urls = {}
    for h in sorted_heights:
        q_key = f"{h}p"
        if h in height_url:
            quality_urls[q_key] = height_url[h]
        if duration > 0:
            bw = height_bandwidth[h]
            if bw <= 0:
                std_bitrates = {2160: 12000, 1440: 6000, 1080: 2500, 720: 1200, 480: 600, 360: 350, 240: 200}
                bw = std_bitrates.get(h, int(1200 * (h / 720) ** 1.5)) * 1000
            approx_bytes = int((bw / 8) * duration)
            quality_sizes[q_key] = format_bytes(approx_bytes)

    if return_urls:
        return qualities, quality_sizes, quality_urls
    return qualities, quality_sizes


def parse_m3u8_qualities(content: str) -> list:
    """Tương thích ngược hàm parse_m3u8_qualities"""
    qualities, _ = parse_m3u8_info(content)
    return qualities


def calculate_quality_sizes(formats: list, duration: int = 0) -> dict:
    """
    Tính toán dung lượng ước tính (chuỗi format_bytes) cho từng độ phân giải từ formats của yt-dlp.
    Tự động gộp bitrate/dung lượng của audio stream tốt nhất đối với các video tách rời kênh tiếng.
    """
    if not formats:
        return {}

    audio_size = 0
    audio_formats = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') not in ('none', None)]
    if audio_formats:
        best_audio = max(audio_formats, key=lambda f: f.get('abr') or f.get('tbr') or 0)
        audio_size = best_audio.get('filesize') or best_audio.get('filesize_approx') or 0
        if not audio_size and (best_audio.get('abr') or best_audio.get('tbr')) and duration > 0:
            rate = best_audio.get('abr') or best_audio.get('tbr')
            audio_size = int(rate * 1000 / 8 * duration)

    result = {}
    for f in formats:
        h = f.get('height')
        if not h or not isinstance(h, int) or h < 240:
            continue
        q_label = f"{h}p"
        sz = f.get('filesize') or f.get('filesize_approx') or 0
        if not sz and (f.get('tbr') or f.get('vbr')) and duration > 0:
            rate = f.get('tbr') or f.get('vbr')
            sz = int(rate * 1000 / 8 * duration)
        elif not sz and duration > 0:
            std_bitrates = {2160: 12000, 1440: 6000, 1080: 2500, 720: 1200, 480: 600, 360: 350, 240: 200}
            rate = std_bitrates.get(h, int(1200 * (h / 720) ** 1.5))
            sz = int(rate * 1000 / 8 * duration)

        if sz > 0:
            if f.get('acodec') == 'none' and audio_size > 0:
                sz += audio_size
            if q_label not in result or sz > result[q_label]:
                result[q_label] = sz

    sorted_items = sorted(
        result.items(),
        key=lambda x: int(re.sub(r'\D', '', x[0]) or 0),
        reverse=True
    )
    return {q: format_bytes(s) for q, s in sorted_items}


def extract_direct_media(url: str):
    """Kiểm tra nếu URL là link trực tiếp tới file video / playlist m3u8"""
    parsed = urlparse(url)
    path = parsed.path.lower()
    for ext in MEDIA_EXTENSIONS:
        if path.endswith(ext):
            is_audio = ext in AUDIO_EXTENSIONS
            filename = os.path.basename(parsed.path) or ("Audio_Direct" if is_audio else "Video_Direct")
            clean_name = os.path.splitext(filename)[0]
            is_m3u8 = ".m3u8" in path
            qualities = []
            quality_sizes = {}
            file_size = 0
            duration = 0
            try:
                req = urllib.request.Request(
                    url,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                )
                with urllib.request.urlopen(req, timeout=4) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        file_size = int(cl)
                    if is_m3u8:
                        raw = resp.read().decode('utf-8', errors='ignore')
                        extinfs = re.findall(r"#EXTINF:([\d.]+)", raw)
                        if extinfs:
                            duration = int(sum(float(x) for x in extinfs))
                        qualities, quality_sizes = parse_m3u8_info(raw, duration)
            except Exception:
                pass

            if is_audio:
                stream_type = f"Audio ({ext.upper().replace('.', '')})"
            elif is_m3u8:
                stream_type = "HLS (.m3u8)"
            else:
                stream_type = "MP4/Direct"

            return {
                "title": clean_name or ("Audio Direct" if is_audio else "Direct Stream"),
                "thumbnail": "",
                "duration": duration,
                "file_size": file_size,
                "is_audio_stream": is_audio,
                "streams": [{
                    "url": url,
                    "type": stream_type,
                    "is_audio": is_audio,
                    "referer": f"{parsed.scheme}://{parsed.netloc}/",
                    "origin": f"{parsed.scheme}://{parsed.netloc}",
                    "cookie": "",
                    "qualities": qualities,
                    "quality_sizes": quality_sizes,
                    "file_size": file_size,
                    "duration": duration
                }]
            }
    return None


def resolve_blogger_token(token: str) -> list:
    """
    Bóc tách các định dạng video từ token Blogger qua batchexecute RPC.
    Trả về danh sách các stream: [{"url": ..., "height": ..., "itag": ...}]
    """
    inner = json.dumps([token, None, 0])
    req_data = json.dumps([[["WcwnYd", inner, None, "generic"]]])
    post_body = urllib.parse.urlencode({'f.req': req_data}).encode('utf-8')
    url = "https://www.blogger.com/_/BloggerVideoPlayerUi/data/batchexecute?rpcids=WcwnYd"
    req = urllib.request.Request(
        url,
        data=post_body,
        headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
            'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
            'Referer': f'https://www.blogger.com/video.g?token={token}'
        }
    )
    results = []
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            content = resp.read().decode('utf-8', errors='ignore')

        for line in content.splitlines():
            if line.startswith('[[') or 'wrb.fr' in line:
                try:
                    parsed = json.loads(line)
                    for item in parsed:
                        if len(item) > 2 and item[1] == "WcwnYd":
                            sub = json.loads(item[2])
                            if len(sub) > 2 and isinstance(sub[2], list):
                                for s in sub[2]:
                                    if isinstance(s, list) and s:
                                        stream_url = s[0]
                                        itag_m = re.search(r'[?&]itag=(\d+)', stream_url)
                                        itag = int(itag_m.group(1)) if itag_m else 0
                                        itag_map = {37: 1080, 22: 720, 18: 360, 59: 480, 78: 480}
                                        h = itag_map.get(itag, 720 if itag == 22 else 360)
                                        results.append({
                                            'url': stream_url,
                                            'height': h,
                                            'itag': itag
                                        })
                except Exception:
                    pass
    except Exception:
        pass
    return results


def unpack_dean_edwards(p: str, a: int, c: int, k_str: str) -> str:
    """Giải mã script nén theo chuẩn Dean Edwards Packer (MissAV, Surrit, video players)"""
    k_list = k_str.split('|')
    def unbase(val: str, base: int) -> int:
        digits = '0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
        res = 0
        for char in val:
            res = res * base + digits.index(char)
        return res

    def replace_token(match):
        token = match.group(0)
        try:
            idx = int(token, a) if a <= 36 else unbase(token, a)
            if idx < len(k_list) and k_list[idx]:
                return k_list[idx]
        except Exception:
            pass
        return token

    return re.sub(r'\b\w+\b', replace_token, p)


def extract_missav(page_url: str) -> dict:
    """
    Trích xuất luồng video trực tiếp từ MissAV và các website họ hàng (missav.ai, missav.com, thisav, surrit...)
    Sử dụng curl_cffi TLS Chrome impersonate để vượt qua Cloudflare Turnstile/WAF siêu tốc (0.5s - 1.2s)
    và giải mã Dean Edwards JS packer để lấy playlist .m3u8 cùng toàn bộ độ phân giải (720p, 480p, 360p).
    """
    if not cffi_requests:
        return None

    parsed = urlparse(page_url)
    page_origin = f"{parsed.scheme}://{parsed.netloc}"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'vi,en-US;q=0.9,en;q=0.8',
        'Referer': f"{page_origin}/",
    }

    try:
        r = cffi_requests.get(page_url, headers=headers, impersonate='chrome120', timeout=15, dns=['8.8.8.8', '1.1.1.1'])
        if r.status_code != 200 or not r.text:
            return None
        page_html = r.text
    except Exception:
        return None

    # Title
    og_title_m = re.search(r'<meta\s+property=["\']og:title["\']\s+content=["\'](.*?)["\']', page_html, re.I)
    title = og_title_m.group(1) if og_title_m else ""
    if not title:
        t_m = re.search(r'<title>(.*?)</title>', page_html, re.I)
        title = t_m.group(1) if t_m else ""
    if title:
        title = re.sub(r'\s*\|\s*MissAV.*$', '', title, flags=re.I).strip()
        title = html.unescape(title)

    # Thumbnail
    og_img_m = re.search(r'<meta\s+property=["\']og:image["\']\s+content=["\'](.*?)["\']', page_html, re.I)
    thumbnail = og_img_m.group(1) if og_img_m else ""

    # Duration
    duration = 0
    dur_m = re.search(r'<meta\s+property=["\']og:video:duration["\']\s+content=["\'](\d+)["\']', page_html, re.I)
    if dur_m:
        duration = int(dur_m.group(1))

    # Giải mã các khối Dean Edwards JavaScript
    pattern = r"eval\(function\(p,a,c,k,e,[rd]\)\{.+?return p\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)"
    matches = re.findall(pattern, page_html, re.DOTALL)

    playlist_url = None
    direct_streams = {}

    for p, a, c, k in matches:
        unpacked = unpack_dean_edwards(p, int(a), int(c), k)
        m_playlist = re.search(r"https?://[^\s'\",;]+/playlist\.m3u8", unpacked)
        if m_playlist:
            playlist_url = m_playlist.group(0).rstrip('\\\'\" ;')

        m3u8_all = re.findall(r"(https?://[^\s'\",;]+(?:/\d+p/video\.m3u8|\.m3u8))", unpacked)
        for u in m3u8_all:
            clean_u = u.rstrip('\\\'\" ;')
            if "playlist" not in clean_u:
                q_match = re.search(r'/(\d{3,4})p/', clean_u)
                if q_match:
                    direct_streams[f"{q_match.group(1)}p"] = clean_u

    if not playlist_url and not direct_streams:
        # Kiểm tra nếu có m3u8 trực tiếp trong mã HTML không bị mã hóa
        direct_m3u8 = re.search(r"https?://[^\s'\",;]+surrit\.com[^\s'\",;]+\.m3u8", page_html)
        if direct_m3u8:
            playlist_url = direct_m3u8.group(0).rstrip('\\\'\" ;')
        else:
            return None

    main_stream_url = playlist_url or list(direct_streams.values())[0]

    qualities = []
    quality_sizes = {}
    quality_urls = {}

    # Tải file playlist.m3u8 để bóc tách thông số bitrate và các độ phân giải
    if playlist_url:
        try:
            pl_resp = cffi_requests.get(
                playlist_url,
                headers={'Referer': f"{page_origin}/", 'User-Agent': headers['User-Agent']},
                impersonate='chrome120',
                dns=['8.8.8.8', '1.1.1.1'],
                timeout=10
            )
            if pl_resp.status_code == 200:
                qualities, quality_sizes, parsed_q_urls = parse_m3u8_info(
                    pl_resp.text, duration, base_url=playlist_url, return_urls=True
                )
                if parsed_q_urls:
                    quality_urls = parsed_q_urls
                else:
                    base_dir = playlist_url.rsplit('/', 1)[0]
                    for q in qualities:
                        quality_urls[q] = f"{base_dir}/{q}/video.m3u8"
        except Exception:
            pass

    if not qualities and direct_streams:
        qualities = list(direct_streams.keys())
        quality_urls = direct_streams

    return {
        "title": title or "MissAV Video",
        "thumbnail": thumbnail,
        "duration": duration,
        "streams": [{
            "url": main_stream_url,
            "type": "HLS (.m3u8)",
            "referer": f"{page_origin}/",
            "origin": page_origin,
            "cookie": "",
            "qualities": qualities,
            "quality_sizes": quality_sizes,
            "quality_urls": quality_urls,
            "file_size": 0,
            "duration": duration
        }]
    }


def extract_movie_loader_site(page_url: str) -> dict:
    """
    Trích xuất trực tiếp siêu tốc cho các trang dùng movieLoader / get.video.php / emb.cd-vs.com (viet69, vlxx,...)
    Không cần khởi động Playwright, tốc độ phản hồi chỉ 0.3 - 0.8 giây!
    """
    parsed_input = urlparse(page_url)
    page_origin = f"{parsed_input.scheme}://{parsed_input.netloc}"
    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"

    # Trường hợp link trực tiếp là Blogger video
    if "blogger.com/video.g" in page_url:
        token_m = re.search(r'token=([a-zA-Z0-9_-]+)', page_url)
        if token_m:
            blogger_streams = resolve_blogger_token(token_m.group(1))
            if blogger_streams:
                blogger_streams.sort(key=lambda x: x['height'], reverse=True)
                qualities = [f"{s['height']}p" for s in blogger_streams]
                best_s = blogger_streams[0]
                dur_m = re.search(r'[?&]dur=([\d.]+)', best_s['url'])
                dur = int(float(dur_m.group(1))) if dur_m else 0
                q_urls = {f"{s['height']}p": s['url'] for s in blogger_streams}
                q_sizes = {}
                std_bitrates = {1080: 2500, 720: 1200, 480: 600, 360: 350}
                for q_item in blogger_streams:
                    h_val = q_item['height']
                    rate = std_bitrates.get(h_val, 1200) * 1000
                    if dur > 0:
                        q_sizes[f"{h_val}p"] = format_bytes(int(rate / 8 * dur))
                return {
                    "title": "Blogger Video",
                    "thumbnail": "",
                    "duration": dur,
                    "streams": [{
                        "url": best_s['url'],
                        "quality_urls": q_urls,
                        "type": "Google CDN / MP4",
                        "referer": "https://www.blogger.com/",
                        "origin": "https://www.blogger.com",
                        "cookie": "",
                        "qualities": qualities,
                        "quality_sizes": q_sizes,
                        "file_size": 0,
                        "duration": dur
                    }]
                }

    req = urllib.request.Request(
        page_url,
        headers={
            'User-Agent': user_agent,
            'Referer': page_origin,
        }
    )

    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read().decode('utf-8', errors='ignore')
    except Exception:
        return None

    if "movieLoader" not in html and "get.video.php" not in html and "video2-btn" not in html:
        return None

    # Lấy title
    page_title = ""
    og_title_m = re.search(r'<meta\s+property=["\']og:title["\']\s+content=["\'](.*?)["\']', html, re.I)
    if og_title_m:
        page_title = og_title_m.group(1)
    else:
        title_m = re.search(r'<title>(.*?)</title>', html, re.I)
        if title_m:
            page_title = title_m.group(1)

    if page_title:
        page_title = re.sub(r'\s*[-|–]\s*(?:Viet69|VIET69).*$', '', page_title).strip()
        page_title = re.sub(r'[\r\n\t]+', ' ', page_title).strip()
        page_title = re.sub(r'\s{2,}', ' ', page_title)

    # Lấy thumbnail
    thumbnail_url = ""
    og_img_m = re.search(r'<meta\s+property=["\']og:image["\']\s+content=["\'](.*?)["\']', html, re.I)
    if og_img_m:
        thumbnail_url = og_img_m.group(1)

    # Tìm danh sách server
    servers = []
    btn_matches = re.findall(
        r'<button[^>]+class=["\'][^"\']*video2-btn[^"\']*["\'][^>]*>',
        html,
        re.I
    )
    for btn_tag in btn_matches:
        vid_m = re.search(r'data-video=["\']([^"\']+)["\']', btn_tag)
        type_m = re.search(r'data-type=["\']([^"\']+)["\']', btn_tag)
        if vid_m:
            m_id = vid_m.group(1)
            t_val = type_m.group(1) if type_m else "25"
            servers.append((m_id, t_val))

    loader_m = re.search(r'<div[^>]+class=["\'][^"\']*movieLoader[^"\']*["\'][^>]*>', html, re.I)
    if loader_m:
        vid_m = re.search(r'data-movie=["\']([^"\']+)["\']', loader_m.group(0))
        type_m = re.search(r'data-type=["\']([^"\']+)["\']', loader_m.group(0))
        if vid_m:
            m_id = vid_m.group(1)
            t_val = type_m.group(1) if type_m else "25"
            if (m_id, t_val) not in servers:
                servers.insert(0, (m_id, t_val))

    if not servers:
        return None

    captured_streams = []
    seen_stream_urls = set()
    overall_duration = 0

    for s_idx, (movie_id, movie_type) in enumerate(servers, start=1):
        ajax_endpoint = f"{page_origin}/get.xvideo.php" if str(movie_type) == "10" else f"{page_origin}/get.video.php"
        post_data = urllib.parse.urlencode({
            'movie_id': movie_id,
            'type': movie_type,
            'index': str(s_idx)
        }).encode('utf-8')

        ajax_req = urllib.request.Request(
            ajax_endpoint,
            data=post_data,
            headers={
                'User-Agent': user_agent,
                'Referer': page_url,
                'Origin': page_origin,
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'X-Requested-With': 'XMLHttpRequest'
            }
        )
        try:
            with urllib.request.urlopen(ajax_req, timeout=6) as a_resp:
                ajax_html = a_resp.read().decode('utf-8', errors='ignore')
        except Exception:
            continue

        iframe_src_m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', ajax_html, re.I)
        if not iframe_src_m:
            continue
        embed_url = iframe_src_m.group(1)
        if embed_url.startswith('//'):
            embed_url = 'https:' + embed_url

        # Kiểm tra embed_url từ cd-vs.com
        cd_vs_match = re.search(r'(?:emb|play|cdn\d*)\.cd-vs\.com/embed/([a-zA-Z0-9-]+)', embed_url)
        if cd_vs_match:
            uuid_val = cd_vs_match.group(1)
            api_url = f"https://emb.cd-vs.com/api/get-video?id={uuid_val}&counter=0"
            api_req = urllib.request.Request(
                api_url,
                headers={
                    'User-Agent': user_agent,
                    'Referer': embed_url,
                    'Origin': 'https://emb.cd-vs.com',
                    'Accept': 'application/json, text/plain, */*'
                }
            )
            try:
                with urllib.request.urlopen(api_req, timeout=6) as api_resp:
                    api_json = json.loads(api_resp.read().decode('utf-8', errors='ignore'))
            except Exception:
                continue

            target_url = api_json.get("url") or ""
            if not target_url and api_json.get("urls"):
                target_url = api_json["urls"][0]

            if not target_url:
                continue

            # Trường hợp 1: Target là Blogger video (Google Video CDN)
            if "blogger.com/video.g" in target_url:
                token_m = re.search(r'token=([a-zA-Z0-9_-]+)', target_url)
                if token_m:
                    token_val = token_m.group(1)
                    blogger_streams = resolve_blogger_token(token_val)
                    if blogger_streams:
                        blogger_streams.sort(key=lambda x: x['height'], reverse=True)
                        qualities = [f"{s['height']}p" for s in blogger_streams]
                        best_s = blogger_streams[0]
                        b_url = best_s['url']
                        if b_url not in seen_stream_urls:
                            seen_stream_urls.add(b_url)
                            dur_m = re.search(r'[?&]dur=([\d.]+)', b_url)
                            dur = int(float(dur_m.group(1))) if dur_m else 0
                            if dur > overall_duration:
                                overall_duration = dur

                            q_urls = {f"{s['height']}p": s['url'] for s in blogger_streams}
                            q_sizes = {}
                            std_bitrates = {1080: 2500, 720: 1200, 480: 600, 360: 350}
                            for q_item in blogger_streams:
                                h_val = q_item['height']
                                rate = std_bitrates.get(h_val, 1200) * 1000
                                if dur > 0:
                                    q_sizes[f"{h_val}p"] = format_bytes(int(rate / 8 * dur))

                            captured_streams.append({
                                "url": b_url,
                                "quality_urls": q_urls,
                                "type": f"Server #{s_idx} (Google CDN / MP4)",
                                "referer": "https://www.blogger.com/",
                                "origin": "https://www.blogger.com",
                                "cookie": "",
                                "qualities": qualities,
                                "quality_sizes": q_sizes,
                                "file_size": 0,
                                "duration": dur
                            })

            # Trường hợp 2: Target là luồng HLS (.m3u8)
            elif ".m3u8" in target_url.lower():
                if target_url not in seen_stream_urls:
                    seen_stream_urls.add(target_url)
                    dur = 0
                    qualities = []
                    quality_sizes = {}
                    try:
                        m3u8_req = urllib.request.Request(
                            target_url,
                            headers={
                                'User-Agent': user_agent,
                                'Referer': 'https://emb.cd-vs.com/',
                                'Origin': 'https://emb.cd-vs.com'
                            }
                        )
                        with urllib.request.urlopen(m3u8_req, timeout=6) as m_resp:
                            m3u8_content = m_resp.read().decode('utf-8', errors='ignore')
                            extinfs = re.findall(r"#EXTINF:([\d.]+)", m3u8_content)
                            if extinfs:
                                dur = int(sum(float(x) for x in extinfs))
                            qualities, quality_sizes = parse_m3u8_info(m3u8_content, dur)
                    except Exception:
                        pass

                    if dur > overall_duration:
                        overall_duration = dur

                    if not qualities:
                        qualities = ["720p"]

                    captured_streams.append({
                        "url": target_url,
                        "type": f"Server #{s_idx} (HLS .m3u8)",
                        "referer": "https://emb.cd-vs.com/",
                        "origin": "https://emb.cd-vs.com",
                        "cookie": "",
                        "qualities": qualities,
                        "quality_sizes": quality_sizes,
                        "file_size": 0,
                        "duration": dur
                    })

            # Trường hợp 3: MP4 trực tiếp từ cd-vs hoặc nguồn khác
            elif ".mp4" in target_url.lower():
                if target_url not in seen_stream_urls:
                    seen_stream_urls.add(target_url)
                    captured_streams.append({
                        "url": target_url,
                        "type": f"Server #{s_idx} (MP4 Direct)",
                        "referer": "https://emb.cd-vs.com/",
                        "origin": "https://emb.cd-vs.com",
                        "cookie": "",
                        "qualities": ["720p"],
                        "quality_sizes": {},
                        "file_size": 0,
                        "duration": 0
                    })

    if not captured_streams:
        return None

    # Đồng bộ thời lượng lớn nhất vào tất cả các luồng
    for s in captured_streams:
        if overall_duration > 0 and (not s.get("duration") or s.get("duration") < overall_duration):
            s["duration"] = overall_duration

    return {
        "title": page_title or f"Video_{parsed_input.netloc}",
        "thumbnail": thumbnail_url,
        "duration": overall_duration,
        "streams": captured_streams
    }


def extract_recordplay(embed_url: str, parent_title: str = "", referer: str = None) -> dict:
    """Trích xuất luồng video từ embed player RecordPlay / StreamHG (ví dụ recordplay.biz)"""
    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    headers = {
        'User-Agent': user_agent,
        'Referer': referer or embed_url,
    }
    req = urllib.request.Request(embed_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            html_text = resp.read().decode('utf-8', errors='ignore')
    except Exception:
        return None

    # Tìm Dean Edwards packer
    pattern = r"eval\(function\(p,a,c,k,e,[rd]\)\{.+?return p\}\('(.*?)',(\d+),(\d+),'(.*?)'\.split\('\|'\)"
    m = re.search(pattern, html_text, re.DOTALL)
    if not m:
        return None

    p, a, c, k = m.groups()
    unpacked = unpack_dean_edwards(p, int(a), int(c), k)

    dur_m = re.search(r'duration:\s*[\"\']?([\d.]+)[\"\']?', unpacked)
    duration = int(float(dur_m.group(1))) if dur_m else 0

    img_m = re.search(r'image:\s*[\"\']([^\"\']+)[\"\']', unpacked)
    thumbnail = img_m.group(1) if img_m else ""

    t_m = re.search(r'<title>(.*?)</title>', html_text, re.I)
    title = parent_title or (t_m.group(1) if t_m else "Video")
    title = html.unescape(title)

    links_m = re.search(r'var links\s*=\s*(\{.*?\});', unpacked)
    if not links_m:
        return None

    try:
        links_dict = json.loads(links_m.group(1))
    except Exception:
        links_dict = {}

    parsed_embed = urlparse(embed_url)
    embed_origin = f"{parsed_embed.scheme}://{parsed_embed.netloc}"

    working_m3u8 = None
    qualities = []
    quality_sizes = {}

    for k_name in ['hls4', 'hls2', 'hls3'] + list(links_dict.keys()):
        cand_url = links_dict.get(k_name)
        if not cand_url or cand_url == working_m3u8:
            continue
        try:
            s_req = urllib.request.Request(
                cand_url,
                headers={
                    'User-Agent': user_agent,
                    'Referer': embed_url,
                    'Origin': embed_origin
                }
            )
            with urllib.request.urlopen(s_req, timeout=5) as s_resp:
                m3u8_text = s_resp.read().decode('utf-8', errors='ignore')
                if "#EXTM3U" in m3u8_text:
                    working_m3u8 = cand_url
                    qualities, quality_sizes = parse_m3u8_info(m3u8_text, duration)
                    break
        except Exception:
            continue

    if not working_m3u8:
        # Fallback: Lấy luồng master HLS tốt nhất trực tiếp từ player config nếu probe CDN bị chậm/timeout
        working_m3u8 = links_dict.get('hls2') or links_dict.get('hls4') or links_dict.get('hls3')
        if not working_m3u8 and links_dict:
            working_m3u8 = list(links_dict.values())[0]

    if not working_m3u8:
        return None

    if not qualities:
        # Trích xuất qualityLabels từ JS unpacked: {'744': '1080p', '362': '720p', '178': '480p'}
        ql_m = re.search(r'[\'"]qualityLabels[\'"]\s*:\s*(\{.*?\})', unpacked)
        if ql_m:
            try:
                ql_dict = json.loads(ql_m.group(1))
                qualities = list(dict.fromkeys(ql_dict.values()))
            except Exception:
                pass
        if not qualities:
            qualities = ["1080p", "720p", "480p"]

    return {
        "title": title,
        "thumbnail": thumbnail,
        "duration": duration,
        "streams": [{
            "url": working_m3u8,
            "type": "RecordPlay (HLS .m3u8)",
            "referer": embed_url,
            "origin": embed_origin,
            "cookie": "",
            "qualities": qualities,
            "quality_sizes": quality_sizes,
            "file_size": 0,
            "duration": duration
        }]
    }


def extract_embed_iframes(page_url: str) -> dict:
    """Fast-path bóc tách các trang nhúng video qua iframe (RecordPlay, StreamHG, Pornavhd, v.v.)"""
    if "recordplay.biz/e/" in page_url:
        return extract_recordplay(page_url)

    user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    req = urllib.request.Request(page_url, headers={'User-Agent': user_agent})
    try:
        with urllib.request.urlopen(req, timeout=7) as resp:
            page_html = resp.read().decode('utf-8', errors='ignore')
    except Exception:
        return None

    parent_title = ""
    t_m = re.search(r'<title>(.*?)</title>', page_html, re.I)
    if t_m:
        parent_title = html.unescape(t_m.group(1)).strip()
        parent_title = re.sub(r'\s*[-|–]\s*(?:Pornavhd|PORNAVHD).*$', '', parent_title).strip()

    # Tìm iframe recordplay.biz
    rp_m = re.search(r'<iframe[^>]+src=["\'](https?://(?:www\.)?recordplay\.biz/e/[^"\']+)["\']', page_html, re.I)
    if rp_m:
        embed_u = rp_m.group(1)
        res = extract_recordplay(embed_u, parent_title=parent_title, referer=page_url)
        if res:
            return res

    return None


def extract_with_ytdlp(url: str):
    """
    Fast-path: Thử trích xuất bằng yt-dlp đối với các nền tảng phổ biến
    (YouTube, TikTok, Facebook, Twitter/X, Instagram, Bilibili, Douyin, Reddit,...)
    Bóc tách độ phân giải thực tế, thời lượng và ước tính dung lượng từng chất lượng.
    """
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False,
        'ffmpeg_location': config.FFMPEG_PATH,
        'socket_timeout': 8,
    }
    cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    if os.path.exists(cookies_path) and os.path.getsize(cookies_path) > 0:
        ydl_opts['cookiefile'] = cookies_path
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None

            extractor = info.get("extractor", "").lower()
            if extractor == "generic" and not info.get("formats") and not info.get("url"):
                return None

            title = info.get("title") or "Video Download"
            thumbnail = info.get("thumbnail") or ""
            duration = int(info.get("duration") or 0)
            parsed_input = urlparse(url)
            page_origin = f"{parsed_input.scheme}://{parsed_input.netloc}"

            # Bóc tách độ phân giải thực tế và dung lượng ước tính từng chất lượng
            formats = info.get("formats") or []
            quality_sizes = calculate_quality_sizes(formats, duration)
            valid_qualities = list(quality_sizes.keys())
            if not valid_qualities:
                heights = set()
                for f in formats:
                    h = f.get("height")
                    if h and isinstance(h, int) and h >= 240:
                        heights.add(h)
                valid_qualities = [f"{h}p" for h in sorted(heights, reverse=True)]

            top_filesize = info.get("filesize") or info.get("filesize_approx") or 0

            if extractor and extractor != "generic":
                stream_url = info.get("webpage_url") or url
                stream_type = f"{extractor.capitalize()}"
            else:
                stream_url = info.get("url") or url
                stream_type = "HLS (.m3u8)" if ".m3u8" in stream_url.lower() else "Direct Stream"

            streams = [{
                "url": stream_url,
                "type": stream_type,
                "referer": url,
                "origin": page_origin,
                "cookie": "",
                "qualities": valid_qualities,
                "quality_sizes": quality_sizes,
                "file_size": top_filesize,
                "duration": duration
            }]

            return {
                "title": title,
                "thumbnail": thumbnail,
                "duration": duration,
                "file_size": top_filesize,
                "streams": streams
            }
    except Exception:
        return None


async def sniff_video_streams(page_url: str, timeout_sec: int = 15) -> dict:
    """
    Bắt luồng video từ URL và bóc tách độ phân giải thực tế của nguồn.
    """
    # 1. Kiểm tra direct
    direct_res = extract_direct_media(page_url)
    if direct_res:
        return direct_res

    loop = asyncio.get_running_loop()
    parsed_input = urlparse(page_url)
    domain_lower = parsed_input.netloc.lower()

    # 2. Fast-path MissAV / Surrit / ThisAV (Cloudflare Turnstile bypass siêu tốc)
    if any(k in domain_lower for k in ['missav', 'thisav', '123av', 'kizzew', 'myav', 'surrit']):
        try:
            missav_res = await asyncio.wait_for(loop.run_in_executor(None, extract_missav, page_url), timeout=7.0)
            if missav_res and missav_res.get("streams"):
                return missav_res
        except Exception:
            pass

    # 3. Fast-path các trang movieLoader / embed (viet69, vlxx, cd-vs, blogger,...)
    try:
        movie_res = await asyncio.wait_for(loop.run_in_executor(None, extract_movie_loader_site, page_url), timeout=7.0)
        if movie_res and movie_res.get("streams"):
            return movie_res
    except Exception:
        pass

    # 3. Fast-path yt-dlp
    try:
        ytdl_res = await asyncio.wait_for(loop.run_in_executor(None, extract_with_ytdlp, page_url), timeout=7.0)
        if ytdl_res and ytdl_res.get("streams"):
            return ytdl_res
    except Exception:
        pass

    # 4. Fast-path các trang nhúng iframe / player (recordplay.biz, pornavhd,...)
    try:
        embed_res = await asyncio.wait_for(loop.run_in_executor(None, extract_embed_iframes, page_url), timeout=7.0)
        if embed_res and embed_res.get("streams"):
            return embed_res
    except Exception:
        pass

    # 5. Deep-sniff với Playwright
    parsed_input = urlparse(page_url)
    page_origin = f"{parsed_input.scheme}://{parsed_input.netloc}"

    captured_streams = []
    seen_urls = set()
    cookie_str = ""
    page_title = ""
    thumbnail_url = ""

    stream_detected_event = asyncio.Event()

    pw_sem = get_playwright_semaphore()
    async with pw_sem:
        browser = await PlaywrightPool.get_browser()
        context = None
        page = None
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720}
        )
        await context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = await context.new_page()

        # Chặn các tài nguyên rác
        async def on_route(route):
            req = route.request
            rtype = req.resource_type
            url_lower = req.url.lower()

            if rtype in BLOCKED_RESOURCE_TYPES or any(ad in url_lower for ad in AD_DOMAINS):
                try:
                    await route.abort()
                    return
                except Exception:
                    pass
            try:
                await route.continue_()
            except Exception:
                pass

        await page.route("**/*", on_route)

        detected_duration = 0

        # Lắng nghe response bắt luồng video và bóc tách độ phân giải
        async def on_response(response):
            nonlocal detected_duration
            req_url = response.url
            if req_url in seen_urls:
                return

            c_type = (response.headers.get("content-type") or "").lower()
            parsed = urlparse(req_url)
            path = parsed.path.lower()

            if any(k in path for k in ['.ts', '_init', 'frag', 'segment', 'chunk', '-seg-']):
                return

            is_m3u8 = '.m3u8' in path or 'mpegurl' in c_type
            is_mp4 = path.endswith(('.mp4', '.mkv', '.webm')) or 'video/' in c_type or ('videoplayback' in path and 'video' in c_type)
            is_audio = any(path.endswith(a_ext) for a_ext in AUDIO_EXTENSIONS) or 'audio/' in c_type

            if (is_m3u8 or is_mp4 or is_audio) and not any(ad in req_url.lower() for ad in AD_DOMAINS):
                req_headers = response.request.headers
                cl_header = response.headers.get("content-length")
                file_size = int(cl_header) if cl_header and cl_header.isdigit() else 0

                # Bỏ qua clip video direct nhỏ hơn 10MB (thường là video quảng cáo autoplay)
                if is_mp4 and 0 < file_size < 10 * 1024 * 1024:
                    return

                seen_urls.add(req_url)
                qualities = []
                quality_sizes = {}
                raw_body = ""
                if is_m3u8:
                    try:
                        raw_body = await response.text()
                        extinfs = re.findall(r"#EXTINF:([\d.]+)", raw_body)
                        if extinfs:
                            m_dur = int(sum(float(x) for x in extinfs))
                            if m_dur > detected_duration:
                                detected_duration = m_dur
                        qualities, quality_sizes = parse_m3u8_info(raw_body, detected_duration)
                    except Exception:
                        qualities, quality_sizes = [], {}

                if is_audio:
                    ext_name = os.path.splitext(path)[1].upper().replace('.', '') or "MP3"
                    s_type = f"Audio ({ext_name})"
                elif is_m3u8:
                    s_type = "HLS (.m3u8)"
                else:
                    s_type = "MP4/Direct"

                captured_streams.append({
                    "url": req_url,
                    "type": s_type,
                    "is_audio": is_audio,
                    "referer": req_headers.get("referer", page_url),
                    "origin": req_headers.get("origin", page_origin),
                    "qualities": qualities,
                    "quality_sizes": quality_sizes,
                    "file_size": file_size,
                    "raw_body": raw_body
                })
                stream_detected_event.set()

        page.on("response", on_response)

        try:
            await page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_sec * 1000)

            # Lấy Title trang web
            try:
                page_title = await page.title()
                og_title = await page.evaluate("() => document.querySelector('meta[property=\"og:title\"]')?.content || ''")
                if og_title and len(og_title) > len(page_title or ""):
                    page_title = og_title
            except Exception:
                pass

            # Lấy thumbnail / poster nếu có
            try:
                og_img = await page.evaluate("""() => {
                    return document.querySelector('meta[property="og:image"]')?.content ||
                           document.querySelector('video')?.poster || '';
                }""")
                if og_img:
                    thumbnail_url = og_img
            except Exception:
                pass

            # Tự động kích hoạt phát video/audio trong các frame và chờ bắt luồng
            poll_interval = 1.0
            total_waited = 0.0
            max_wait = float(timeout_sec)
            while total_waited < max_wait:
                if stream_detected_event.is_set() and captured_streams:
                    break
                for frame in page.frames:
                    try:
                        await asyncio.wait_for(frame.evaluate("""() => {
                            const playBtns = document.querySelectorAll(
                                '.play-btn, .vjs-big-play-button, .jw-display-icon-container, ' +
                                '.jw-display-icon-display, #vplayer, .jwplayer, ' +
                                'button[aria-label="Play"], .plyr__control--overlaid, .art-state, ' +
                                '.video-placeholder, #jsReadyPlay, .video-icon__play, .movieLoader, ' +
                                '.audio-player, .mejs-playpause-button, button[class*="play"], ' +
                                'main, .play-wrapper, [class*="play"], [id*="play"]'
                            );
                            playBtns.forEach(b => { try { b.click(); } catch(e) {} });
                            if (window.jwplayer && typeof window.jwplayer === 'function') {
                                try { window.jwplayer().play(); } catch(e) {}
                            }
                            const vids = document.querySelectorAll('video, audio');
                            vids.forEach(v => { try { v.muted = true; v.play().catch(() => {}); } catch(e){} });
                        }"""), timeout=1.5)
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(stream_detected_event.wait(), timeout=poll_interval)
                    break
                except asyncio.TimeoutError:
                    pass
                total_waited += poll_interval

            await asyncio.sleep(1.5)

            # Lấy thời lượng video từ DOM nếu có
            try:
                dom_dur = await asyncio.wait_for(page.evaluate("""() => {
                    let maxD = 0;
                    const vids = document.querySelectorAll('video');
                    for (const v of vids) {
                        if (v.duration && !isNaN(v.duration) && v.duration > maxD) {
                            maxD = v.duration;
                        }
                    }
                    if (!maxD) {
                        const m = document.querySelector('meta[property="og:video:duration"]') ||
                                  document.querySelector('meta[name="duration"]');
                        if (m && m.content) maxD = parseFloat(m.content) || 0;
                    }
                    return Math.round(maxD);
                }"""), timeout=2.0)
                if dom_dur and dom_dur > detected_duration:
                    detected_duration = int(dom_dur)
            except Exception:
                pass

            cookies = await context.cookies()
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
        except Exception:
            pass
        finally:
            if page:
                try:
                    await page.close()
                except Exception:
                    pass
            if context:
                try:
                    await context.close()
                except Exception:
                    pass

        if not captured_streams:
            try:
                missav_res = await asyncio.wait_for(loop.run_in_executor(None, extract_missav, page_url), timeout=7.0)
                if missav_res and missav_res.get("streams"):
                    return missav_res
            except Exception:
                pass

    # Lọc luồng rác / quảng cáo và chuẩn hóa thời lượng
    # 1. Thử probe thời lượng nếu chưa phát hiện hoặc phát hiện quá ngắn (< 60s)
    if captured_streams and detected_duration < 60:
        top_u = captured_streams[0]["url"]
        top_ref = captured_streams[0].get("referer") or page_url
        probe_dur = await loop.run_in_executor(None, probe_stream_duration, top_u, top_ref)
        if probe_dur > detected_duration:
            detected_duration = probe_dur

    valid_streams = []
    for s in captured_streams:
        s["cookie"] = cookie_str
        raw_b = s.pop("raw_body", "")

        # Kiểm tra thời lượng riêng của luồng
        s_dur = s.get("duration") or 0
        if s_dur > detected_duration:
            detected_duration = s_dur

        # Lọc rác: Nếu file direct hoặc video có Content-Length dưới 10MB (10 * 1024 * 1024) -> thường là clip quảng cáo
        f_sz = s.get("file_size") or 0
        is_audio = s.get("is_audio", False)
        # Chỉ áp dụng lọc dưới 10MB cho file video direct có size xác định (không loại trừ m3u8 có size 0 hoặc audio)
        if f_sz > 0 and f_sz < (10 * 1024 * 1024) and not is_audio and ".m3u8" not in s["url"].lower():
            continue

        valid_streams.append(s)

    # Chỉ giữ lại các luồng hợp lệ đã vượt qua bộ lọc quảng cáo
    final_streams = valid_streams

    # Đồng bộ thời lượng lớn nhất vào tất cả các luồng hợp lệ
    for s in final_streams:
        if detected_duration > 0:
            s["duration"] = detected_duration
            if "raw_body" in s and s["raw_body"]:
                _, q_sizes = parse_m3u8_info(s["raw_body"], detected_duration)
                if q_sizes:
                    s.setdefault("quality_sizes", {}).update(q_sizes)

    def sort_priority(item):
        u = item["url"].lower()
        has_qualities = len(item.get("qualities") or []) > 0
        if "surrit" in u or "playlist" in u:
            return 0
        if has_qualities or "master" in u:
            return 1
        if "m3u8" in u:
            return 2
        return 3

    final_streams.sort(key=sort_priority)

    if page_title:
        page_title = re.sub(r'[\r\n\t]+', ' ', page_title).strip()
        page_title = re.sub(r'\s{2,}', ' ', page_title)

    return {
        "title": page_title or f"Video_{parsed_input.netloc}",
        "thumbnail": thumbnail_url,
        "duration": detected_duration,
        "streams": final_streams
    }