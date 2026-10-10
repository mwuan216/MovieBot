import os
import re
import asyncio
from urllib.parse import urlparse
import urllib.request
import yt_dlp
from playwright.async_api import async_playwright
import config

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
if not os.path.exists(CHROME_PATH):
    CHROME_PATH = r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

MEDIA_EXTENSIONS = ('.m3u8', '.mp4', '.mkv', '.webm')
BLOCKED_RESOURCE_TYPES = {"image", "font"}
AD_DOMAINS = [
    "google-analytics", "doubleclick", "googletagservices", "googlesyndication",
    "clarity.ms", "adnxs", "popads", "propellerads", "adsterra", "exoclick",
    "trafficjunky", "syndication", "histats", "hotjar"
]


def parse_m3u8_qualities(content: str) -> list:
    """
    Bóc tách các độ phân giải thực tế có trong file Master M3U8.
    Nếu không phải master playlist hoặc chỉ có 1 luồng đơn, trả về [].
    """
    if not content or "#EXT-X-STREAM-INF" not in content:
        return []

    # 1. Tìm RESOLUTION=WIDTHxHEIGHT (ví dụ RESOLUTION=1920x1080)
    res_matches = re.findall(r"RESOLUTION=\d+x(\d+)", content)
    if res_matches:
        heights = sorted(list(set(int(h) for h in res_matches)), reverse=True)
        return [f"{h}p" for h in heights if h >= 240]

    # 2. Tìm NAME="720p" hoặc NAME="720"
    name_matches = re.findall(r'NAME="?(\d{3,4})p?"?', content, re.IGNORECASE)
    if name_matches:
        heights = sorted(list(set(int(h) for h in name_matches)), reverse=True)
        return [f"{h}p" for h in heights if h >= 240]

    return []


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
            if is_m3u8:
                try:
                    req = urllib.request.Request(
                        url,
                        headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        raw = resp.read().decode('utf-8', errors='ignore')
                        qualities = parse_m3u8_qualities(raw)
                except Exception:
                    pass

            return {
                "title": clean_name or "Direct Stream",
                "thumbnail": "",
                "duration": 0,
                "streams": [{
                    "url": url,
                    "type": "HLS (.m3u8)" if is_m3u8 else "MP4/Direct",
                    "referer": f"{parsed.scheme}://{parsed.netloc}/",
                    "origin": f"{parsed.scheme}://{parsed.netloc}",
                    "cookie": "",
                    "qualities": qualities
                }]
            }
    return None


def extract_with_ytdlp(url: str):
    """
    Fast-path: Thử trích xuất bằng yt-dlp đối với các nền tảng phổ biến
    (YouTube, TikTok, Facebook, Twitter/X, Instagram, Bilibili, Douyin, Reddit,...)
    Bóc tách luôn danh sách các độ phân giải có thực từ nguồn.
    """
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': False,
        'ffmpeg_location': config.FFMPEG_PATH,
        'socket_timeout': 8,
    }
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

            # Bóc tách độ phân giải thực tế từ formats của yt-dlp
            formats = info.get("formats") or []
            heights = set()
            for f in formats:
                h = f.get("height")
                if h and isinstance(h, int) and h >= 240:
                    heights.add(h)
            valid_qualities = [f"{h}p" for h in sorted(heights, reverse=True)]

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
                "qualities": valid_qualities
            }]

            return {
                "title": title,
                "thumbnail": thumbnail,
                "duration": duration,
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
            "headless": True,
            "args": [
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
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 720}
        )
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

        # Lắng nghe response bắt luồng video và bóc tách độ phân giải
        async def on_response(response):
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

            if is_m3u8 or is_mp4:
                seen_urls.add(req_url)
                req_headers = response.request.headers

                qualities = []
                if is_m3u8:
                    try:
                        body = await response.text()
                        qualities = parse_m3u8_qualities(body)
                    except Exception:
                        qualities = []

                captured_streams.append({
                    "url": req_url,
                    "type": "HLS (.m3u8)" if is_m3u8 else "MP4/Direct",
                    "referer": req_headers.get("referer", page_url),
                    "origin": req_headers.get("origin", page_origin),
                    "qualities": qualities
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

    def sort_priority(item):
        u = item["url"].lower()
        has_qualities = len(item.get("qualities") or []) > 0
        if has_qualities or "master" in u or "playlist" in u:
            return 0
        if "m3u8" in u:
            return 1
        return 2

    captured_streams.sort(key=sort_priority)

    if page_title:
        page_title = re.sub(r'[\r\n\t]+', ' ', page_title).strip()
        page_title = re.sub(r'\s{2,}', ' ', page_title)

    return {
        "title": page_title or f"Video_{parsed_input.netloc}",
        "thumbnail": thumbnail_url,
        "duration": 0,
        "streams": captured_streams
    }