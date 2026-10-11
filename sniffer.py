import os
import re
import asyncio
from urllib.parse import urlparse
import urllib.request
import yt_dlp
from playwright.async_api import async_playwright
import config

from downloader import format_bytes, format_time

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
if not os.path.exists(CHROME_PATH):
    CHROME_PATH = r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

MEDIA_EXTENSIONS = ('.m3u8', '.mp4', '.mkv', '.webm')
BLOCKED_RESOURCE_TYPES = set()
AD_DOMAINS = [
    "google-analytics", "doubleclick", "googletagservices", "googlesyndication",
    "clarity.ms", "adnxs", "popads", "propellerads", "adsterra", "exoclick",
    "trafficjunky", "syndication", "histats", "hotjar", "growcdnssedge",
    "stripchats", "myavlive", "marzaent", "greentrafsa", "topcams", "tsyndicate"
]


def parse_m3u8_info(content: str, duration: int = 0) -> tuple:
    """
    Bóc tách danh sách độ phân giải và ước tính dung lượng tương ứng từ M3U8.
    Hỗ trợ cả RESOLUTION=1920x1080 và NAME="720p".
    """
    if not content:
        return [], {}

    height_bandwidth = {}
    for line in content.splitlines():
        if line.startswith("#EXT-X-STREAM-INF:"):
            bw_match = re.search(r"BANDWIDTH=(\d+)", line)
            bw = int(bw_match.group(1)) if bw_match else 0

            res_match = re.search(r"RESOLUTION=\d+x(\d+)", line)
            h = int(res_match.group(1)) if res_match else 0
            if not h:
                name_match = re.search(r'NAME="?(\d{3,4})p?"?', line, re.IGNORECASE)
                h = int(name_match.group(1)) if name_match else 0

            if h and h >= 240:
                if h not in height_bandwidth or bw > height_bandwidth[h]:
                    height_bandwidth[h] = bw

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
        return [], {}

    sorted_heights = sorted(height_bandwidth.keys(), reverse=True)
    qualities = [f"{h}p" for h in sorted_heights]
    quality_sizes = {}
    if duration > 0:
        for h in sorted_heights:
            bw = height_bandwidth[h]
            if bw <= 0:
                std_bitrates = {2160: 12000, 1440: 6000, 1080: 2500, 720: 1200, 480: 600, 360: 350, 240: 200}
                bw = std_bitrates.get(h, int(1200 * (h / 720) ** 1.5)) * 1000
            approx_bytes = int((bw / 8) * duration)
            quality_sizes[f"{h}p"] = format_bytes(approx_bytes)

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
            filename = os.path.basename(parsed.path) or "Video_Direct"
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

            return {
                "title": clean_name or "Direct Stream",
                "thumbnail": "",
                "duration": duration,
                "file_size": file_size,
                "streams": [{
                    "url": url,
                    "type": "HLS (.m3u8)" if is_m3u8 else "MP4/Direct",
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

    # 2. Fast-path yt-dlp
    loop = asyncio.get_running_loop()
    try:
        ytdl_res = await loop.run_in_executor(None, extract_with_ytdlp, page_url)
        if ytdl_res and ytdl_res.get("streams"):
            return ytdl_res
    except Exception:
        pass

    # 3. Deep-sniff với Playwright
    parsed_input = urlparse(page_url)
    page_origin = f"{parsed_input.scheme}://{parsed_input.netloc}"

    captured_streams = []
    seen_urls = set()
    cookie_str = ""
    page_title = ""
    thumbnail_url = ""

    stream_detected_event = asyncio.Event()

    async with async_playwright() as p:
        launch_kwargs = {
            "headless": False,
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
            browser = await p.chromium.launch(channel="chrome", **launch_kwargs)
        except Exception:
            browser = await p.chromium.launch(executable_path=CHROME_PATH, **launch_kwargs)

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
            is_mp4 = path.endswith('.mp4') or 'video/mp4' in c_type

            if (is_m3u8 or is_mp4) and not any(ad in req_url.lower() for ad in AD_DOMAINS):
                seen_urls.add(req_url)
                req_headers = response.request.headers
                cl_header = response.headers.get("content-length")
                file_size = int(cl_header) if cl_header and cl_header.isdigit() else 0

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

                captured_streams.append({
                    "url": req_url,
                    "type": "HLS (.m3u8)" if is_m3u8 else "MP4/Direct",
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

            # Tự động kích hoạt phát video trong các frame
            for frame in page.frames:
                try:
                    await frame.evaluate("""() => {
                        const playBtns = document.querySelectorAll(
                            '.play-btn, .vjs-big-play-button, .jw-display-icon-container, ' +
                            'button[aria-label="Play"], .plyr__control--overlaid, .art-state'
                        );
                        playBtns.forEach(b => b.click());
                        const vids = document.querySelectorAll('video');
                        vids.forEach(v => { v.muted = true; v.play().catch(() => {}); });
                    }""")
                except Exception:
                    pass

            # Lấy thời lượng video từ DOM nếu có
            try:
                dom_dur = await page.evaluate("""() => {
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
                }""")
                if dom_dur and dom_dur > detected_duration:
                    detected_duration = int(dom_dur)
            except Exception:
                pass

            # Chờ bắt luồng
            try:
                await asyncio.wait_for(stream_detected_event.wait(), timeout=6.0)
                await asyncio.sleep(2.0)
            except asyncio.TimeoutError:
                await asyncio.sleep(2.0)

            cookies = await context.cookies()
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
        except Exception:
            pass
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    for s in captured_streams:
        s["cookie"] = cookie_str
        raw_b = s.pop("raw_body", "")
        if detected_duration > 0 and raw_b:
            _, q_sizes = parse_m3u8_info(raw_b, detected_duration)
            if q_sizes:
                s.setdefault("quality_sizes", {}).update(q_sizes)
        s["duration"] = detected_duration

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

    captured_streams.sort(key=sort_priority)

    if page_title:
        page_title = re.sub(r'[\r\n\t]+', ' ', page_title).strip()
        page_title = re.sub(r'\s{2,}', ' ', page_title)

    return {
        "title": page_title or f"Video_{parsed_input.netloc}",
        "thumbnail": thumbnail_url,
        "duration": detected_duration,
        "streams": captured_streams
    }