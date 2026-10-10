import os
import asyncio
from urllib.parse import urlparse
from playwright.async_api import async_playwright

CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
if not os.path.exists(CHROME_PATH):
    CHROME_PATH = r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"

async def sniff_video_streams(page_url: str, timeout_sec: int = 15) -> list:
    captured_streams = []
    seen_urls = set()
    cookie_str = ""

    parsed_page = urlparse(page_url)
    page_origin = f"{parsed_page.scheme}://{parsed_page.netloc}"

    async with async_playwright() as p:
        launch_kwargs = {
            "headless": True,
            "args": [
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-blink-features=AutomationControlled'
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

        async def on_response(response):
            req_url = response.url
            if req_url in seen_urls:
                return

            c_type = (response.headers.get("content-type") or "").lower()
            parsed = urlparse(req_url)
            path = parsed.path.lower()

            # Bỏ qua các phân đoạn rác
            if any(k in path for k in ['.ts', '_init', 'frag', 'segment', 'chunk', '-seg-']):
                return

            is_m3u8 = '.m3u8' in path or 'mpegurl' in c_type
            is_mp4 = path.endswith('.mp4') or 'video/mp4' in c_type

            if is_m3u8 or is_mp4:
                seen_urls.add(req_url)
                
                # Lấy Referer thực tế từ chính Request của trình duyệt
                req_headers = response.request.headers
                actual_referer = req_headers.get("referer", page_url)
                actual_origin = req_headers.get("origin", page_origin)

                captured_streams.append({
                    "url": req_url,
                    "type": "HLS (.m3u8)" if is_m3u8 else "MP4/Direct",
                    "referer": actual_referer,
                    "origin": actual_origin
                })

        page.on("response", on_response)

        try:
            await page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_sec * 1000)
            try:
                await page.evaluate("""() => {
                    const videos = document.querySelectorAll('video');
                    videos.forEach(v => { v.muted = true; v.play().catch(() => {}); });
                }""")
            except Exception:
                pass
            await asyncio.sleep(6)

            cookies = await context.cookies()
            cookie_str = "; ".join([f"{c['name']}={c['value']}" for c in cookies])
        except Exception:
            pass
        finally:
            await browser.close()

    for s in captured_streams:
        s["cookie"] = cookie_str

    def sort_priority(item):
        u = item["url"].lower()
        if "master" in u or "playlist" in u:
            return 0
        if "m3u8" in u:
            return 1
        return 2

    captured_streams.sort(key=sort_priority)
    return captured_streams