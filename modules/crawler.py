import aiohttp
import asyncio
import logging
import json
import re
import base64
import hmac
import hashlib
import unicodedata
from typing import List, Dict, Optional, Any
from urllib.parse import quote, urlparse

import db

logger = logging.getLogger("MovieBot.Crawler")

DEFAULT_TIMEOUT = 12

SOURCE_LABELS = {
    "phimapi": "KKPhim",
    "vsmov": "VSMov",
    "nguonc": "NguonC"
}


def remove_vietnamese_accents(input_str: str) -> str:
    """Xóa dấu tiếng Việt: 'Người Nhện' -> 'Nguoi Nhen'"""
    if not input_str:
        return ""
    nfkd = unicodedata.normalize('NFKD', input_str)
    res = ''.join([c for c in nfkd if not unicodedata.combining(c)])
    return res.replace('đ', 'd').replace('Đ', 'D').strip()


class MovieCrawler:
    """Crawler đa nguồn hỗ trợ: PhimAPI (KKPhim), VSMov và NguonC"""

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json"
        }

    def get_active_source(self) -> str:
        """Lấy nguồn phim đang được người dùng kích hoạt trong database"""
        try:
            return db.get_crawler_source()
        except Exception:
            return "phimapi"

    # ==========================================================
    # 1. PHIM MỚI CẬP NHẬT (LATEST MOVIES)
    # ==========================================================
    async def get_latest_movies(self, page: int = 1, source: str = None) -> List[Dict[str, Any]]:
        src = (source or self.get_active_source()).lower().strip()
        if src == "vsmov":
            return await self._get_latest_vsmov(page)
        elif src == "nguonc":
            return await self._get_latest_nguonc(page)
        else:
            return await self._get_latest_phimapi(page)

    async def _get_latest_phimapi(self, page: int = 1) -> List[Dict[str, Any]]:
        url = "https://phimapi.com/danh-sach/phim-moi-cap-nhat"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, params={"page": str(page)}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        for it in items:
                            it["source"] = "phimapi"
                        return items
            except Exception as e:
                logger.error(f"[Crawler-PhimAPI] Lỗi fetch phim mới trang {page}: {e}")
        return []

    async def _get_latest_vsmov(self, page: int = 1) -> List[Dict[str, Any]]:
        url = "https://vsmov.com/api/danh-sach/phim-moi-cap-nhat"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, params={"page": str(page)}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        for it in items:
                            it["source"] = "vsmov"
                        return items
            except Exception as e:
                logger.error(f"[Crawler-VSMov] Lỗi fetch phim mới trang {page}: {e}")
        return []

    async def _get_latest_nguonc(self, page: int = 1) -> List[Dict[str, Any]]:
        url = "https://phim.nguonc.com/api/films/phim-moi-cap-nhat"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, params={"page": str(page)}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        for it in items:
                            it["source"] = "nguonc"
                        return items
            except Exception as e:
                logger.error(f"[Crawler-NguonC] Lỗi fetch phim mới trang {page}: {e}")
        return []

    # ==========================================================
    # 2. TÌM KIẾM PHIM ĐA NGUỒN TỔNG HỢP (AGGREGATED SEARCH)
    # ==========================================================
    async def search_all_sources(self, keyword: str) -> List[Dict[str, Any]]:
        """Tìm kiếm đồng thời trên cả 3 nguồn (KKPhim, VSMov, NguonC) và gộp kết quả"""
        clean_kw = keyword.strip()
        tasks = [
            self._search_phimapi(clean_kw),
            self._search_vsmov(clean_kw),
            self._search_nguonc(clean_kw)
        ]
        res_list = await asyncio.gather(*tasks, return_exceptions=True)

        all_items = []
        # Lấy tối đa 5 kết quả từ mỗi nguồn để danh sách tổng không vượt quá giới hạn tin nhắn Telegram
        for res in res_list:
            if isinstance(res, list):
                all_items.extend(res[:5])

        return all_items

    async def search_movie(self, keyword: str, source: str = None) -> List[Dict[str, Any]]:
        src = (source or self.get_active_source()).lower().strip()
        if src == "all":
            return await self.search_all_sources(keyword)
        elif src == "vsmov":
            return await self._search_vsmov(keyword)
        elif src == "nguonc":
            return await self._search_nguonc(keyword)
        else:
            return await self._search_phimapi(keyword)

    async def _search_phimapi(self, keyword: str) -> List[Dict[str, Any]]:
        clean_kw = keyword.strip()
        url = "https://phimapi.com/v1/api/tim-kiem"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                # 1. Tìm với từ khóa gốc
                async with session.get(url, params={"keyword": clean_kw, "limit": "10"}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("data", {}).get("items", [])
                        if items:
                            for it in items:
                                it["source"] = "phimapi"
                            return items

                # 2. Fallback tìm không dấu nếu từ khóa có dấu
                no_acc = remove_vietnamese_accents(clean_kw)
                if no_acc != clean_kw:
                    async with session.get(url, params={"keyword": no_acc, "limit": "10"}, timeout=DEFAULT_TIMEOUT) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            items = data.get("data", {}).get("items", [])
                            for it in items:
                                it["source"] = "phimapi"
                            return items
            except Exception as e:
                logger.error(f"[Crawler-PhimAPI] Lỗi tìm kiếm '{keyword}': {e}")
        return []

    async def _search_vsmov(self, keyword: str) -> List[Dict[str, Any]]:
        clean_kw = keyword.strip()
        url = "https://vsmov.com/api/tim-kiem"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                # 1. Tìm với từ khóa gốc qua params dict để aiohttp encode chuẩn
                async with session.get(url, params={"keyword": clean_kw}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        if items:
                            for it in items:
                                it["source"] = "vsmov"
                            return items

                # 2. Fallback tìm không dấu nếu từ khóa có dấu
                no_acc = remove_vietnamese_accents(clean_kw)
                if no_acc != clean_kw:
                    async with session.get(url, params={"keyword": no_acc}, timeout=DEFAULT_TIMEOUT) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            items = data.get("items", [])
                            for it in items:
                                it["source"] = "vsmov"
                            return items
            except Exception as e:
                logger.error(f"[Crawler-VSMov] Lỗi tìm kiếm '{keyword}': {e}")
        return []

    async def _search_nguonc(self, keyword: str) -> List[Dict[str, Any]]:
        clean_kw = keyword.strip()
        url = "https://phim.nguonc.com/api/films/search"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                # 1. Tìm với từ khóa gốc qua params dict
                async with session.get(url, params={"keyword": clean_kw}, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        if items:
                            for it in items:
                                it["source"] = "nguonc"
                            return items

                # 2. Fallback tìm không dấu nếu từ khóa có dấu
                no_acc = remove_vietnamese_accents(clean_kw)
                if no_acc != clean_kw:
                    async with session.get(url, params={"keyword": no_acc}, timeout=DEFAULT_TIMEOUT) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            items = data.get("items", [])
                            for it in items:
                                it["source"] = "nguonc"
                            return items
            except Exception as e:
                logger.error(f"[Crawler-NguonC] Lỗi tìm kiếm '{keyword}': {e}")
        return []

    # ==========================================================
    # 3. CHI TIẾT PHIM & TẬP PHIM (MOVIE DETAIL & EPISODES)
    # ==========================================================
    async def get_movie_detail(self, slug: str, source: str = None) -> Optional[Dict[str, Any]]:
        src = (source or self.get_active_source()).lower().strip()
        if src == "vsmov":
            return await self._detail_vsmov(slug)
        elif src == "nguonc":
            return await self._detail_nguonc(slug)
        else:
            return await self._detail_phimapi(slug)

    async def _detail_phimapi(self, slug: str) -> Optional[Dict[str, Any]]:
        url = f"https://phimapi.com/phim/{slug}"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status"):
                            mv = data.get("movie", {})
                            mv["source"] = "phimapi"
                            return {
                                "source": "phimapi",
                                "movie": mv,
                                "episodes": data.get("episodes", [])
                            }
            except Exception as e:
                logger.error(f"[Crawler-PhimAPI] Lỗi lấy chi tiết '{slug}': {e}")
        return None

    async def _detail_vsmov(self, slug: str) -> Optional[Dict[str, Any]]:
        url = f"https://vsmov.com/api/phim/{slug}"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status"):
                            mv = data.get("movie", {})
                            mv["source"] = "vsmov"
                            return {
                                "source": "vsmov",
                                "movie": mv,
                                "episodes": data.get("episodes", [])
                            }
            except Exception as e:
                logger.error(f"[Crawler-VSMov] Lỗi lấy chi tiết '{slug}': {e}")
        return None

    async def _detail_nguonc(self, slug: str) -> Optional[Dict[str, Any]]:
        url = f"https://phim.nguonc.com/api/film/{slug}"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status") == "success" or "movie" in data:
                            raw_mv = data.get("movie", {})
                            norm_movie = {
                                "source": "nguonc",
                                "name": raw_mv.get("name") or slug,
                                "origin_name": raw_mv.get("original_name", ""),
                                "year": raw_mv.get("year", ""),
                                "quality": raw_mv.get("quality", "HD"),
                                "lang": raw_mv.get("language", "Vietsub"),
                                "content": raw_mv.get("description", ""),
                                "thumb_url": raw_mv.get("thumb_url") or raw_mv.get("poster_url"),
                                "poster_url": raw_mv.get("poster_url") or raw_mv.get("thumb_url"),
                            }
                            norm_episodes = []
                            for raw_srv in raw_mv.get("episodes", []):
                                srv_name = raw_srv.get("server_name", "Vietsub")
                                srv_items = raw_srv.get("items", [])
                                server_data = []
                                for it in srv_items:
                                    server_data.append({
                                        "name": it.get("name", "Tập 01"),
                                        "slug": it.get("slug", "tap-01"),
                                        "link_embed": it.get("embed", ""),
                                        "link_m3u8": ""
                                    })
                                norm_episodes.append({
                                    "server_name": srv_name,
                                    "server_data": server_data
                                })
                            return {
                                "source": "nguonc",
                                "movie": norm_movie,
                                "episodes": norm_episodes
                            }
            except Exception as e:
                logger.error(f"[Crawler-NguonC] Lỗi lấy chi tiết '{slug}': {e}")
        return None

    # ==========================================================
    # 4. TRÍCH XUẤT LUỒNG STREAM / M3U8 (STREAM RESOLVER)
    # ==========================================================
    async def _resolve_vsmov_m3u8(self, embed_url: str) -> str:
        """Bóc tách signedMasterUrl có chữ ký token từ trang embed của VSMov"""
        if not embed_url:
            return ""
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": "https://vsmov.com/"
            }
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(embed_url, timeout=8) as resp:
                    if resp.status == 200:
                        html = await resp.text()
                        m = re.search(r'signedMasterUrl\s*:\s*["\']([^"\']+)["\']', html)
                        if m and m.group(1):
                            return m.group(1).replace("\\/", "/")
        except Exception as e:
            logger.debug(f"[VSMov] Không bóc được signedMasterUrl ({e}), fallback link master.")

        if "/video/" in embed_url:
            clean_url = embed_url.split("?")[0].rstrip("/")
            return clean_url.replace("/video/", "/stream/") + "/master.m3u8"
        return embed_url

    async def _resolve_nguonc_m3u8(self, embed_url: str) -> Optional[str]:
        """Giải mã link m3u8 từ embed của NguonC"""
        if not embed_url:
            return None
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            parsed = urlparse(embed_url)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Referer": "https://phim.nguonc.com/",
                "Origin": origin
            }
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(embed_url, timeout=10) as resp:
                    if resp.status != 200:
                        return None
                    html = await resp.text()

                # 1. Kiểm tra data-obf legacy
                m_obf = re.search(r'data-obf="([^"]+)"', html)
                if m_obf:
                    data_obf = m_obf.group(1)
                    s_data = json.loads(base64.b64decode(data_obf).decode())
                    sub = s_data.get("sUb")
                    if sub:
                        return f"{origin}/{sub}.m3u8"

                # 2. Kiểm tra bootstrap script
                boot_m = re.search(r'<script id="stream-bootstrap"[^>]*>(.*?)</script>', html, re.DOTALL)
                if boot_m:
                    boot_meta = json.loads(boot_m.group(1))
                    api_href = boot_meta.get("api")
                    if api_href:
                        post_body = {
                            "action": "bootstrap",
                            "referrer": "https://phim.nguonc.com/",
                            "frame_origins": ["https://phim.nguonc.com"],
                            "request_grant": True,
                            "playlist_format": "aesgcm-v2",
                            "pretty_url": True,
                            "path_chunks": True,
                            "bootstrap_format": "aesgcm-v1",
                        }
                        post_headers = {
                            "Content-Type": "application/json",
                            "Origin": origin,
                            "Referer": embed_url
                        }
                        async with session.post(api_href, json=post_body, headers=post_headers, timeout=10) as p_resp:
                            if p_resp.status == 200:
                                p_data = await p_resp.json()
                                if p_data.get("format") == "aesgcm-v1":
                                    iv_hex = p_data.get("iv", "")
                                    data_b64 = p_data.get("data", "")
                                    aad = f"stream-bootstrap-v1\n{api_href}".encode("utf-8")
                                    key = hashlib.sha256(aad).digest()
                                    pt = AESGCM(key).decrypt(bytes.fromhex(iv_hex), base64.b64decode(data_b64), aad)
                                    opened = json.loads(pt.decode("utf-8"))
                                else:
                                    opened = p_data

                                preissued = opened.get("preissued") or {}
                                pl_url = preissued.get("playlist")
                                if pl_url:
                                    return pl_url
        except Exception as e:
            logger.debug(f"[Crawler-NguonC] Bóc tách stream không thành công: {e}")
        return None

    async def extract_episode_stream(self, detail: Dict[str, Any], server_idx: int = 0, ep_idx: int = 0) -> Optional[Dict[str, str]]:
        """Bóc tách thông tin tập, link phát m3u8 direct và Referer chuẩn xác"""
        try:
            source = detail.get("source") or "phimapi"
            episodes = detail.get("episodes", [])
            if not episodes or server_idx >= len(episodes):
                return None

            server = episodes[server_idx]
            server_name = server.get("server_name", "Vietsub")
            server_data = server.get("server_data", [])
            if not server_data or ep_idx >= len(server_data):
                return None

            ep = server_data[ep_idx]
            ep_name = ep.get("name", f"Tập {ep_idx + 1}")
            ep_slug = ep.get("slug", f"tap-{ep_idx + 1}")
            link_m3u8 = ep.get("link_m3u8", "")
            link_embed = ep.get("link_embed", "")

            # Xử lý theo từng nguồn
            if source == "vsmov":
                referer = "https://vsmov.com/"
                if not link_m3u8 and link_embed:
                    link_m3u8 = await self._resolve_vsmov_m3u8(link_embed)
                stream_url = link_m3u8
            elif source == "nguonc":
                referer = "https://phim.nguonc.com/"
                if not link_m3u8 and link_embed:
                    resolved = await self._resolve_nguonc_m3u8(link_embed)
                    if resolved:
                        link_m3u8 = resolved
                # Nếu chỉ là link web embed.php mà không bóc được .m3u8, đặt stream_url là None
                stream_url = link_m3u8 if (link_m3u8 and ".m3u8" in link_m3u8) else None
            else:  # phimapi
                referer = "https://phimapi.com/"
                stream_url = link_m3u8

            return {
                "source": source,
                "server_name": server_name,
                "ep_name": ep_name,
                "ep_slug": ep_slug,
                "link_m3u8": link_m3u8,
                "link_embed": link_embed,
                "stream_url": stream_url,
                "referer": referer
            }
        except Exception as e:
            logger.error(f"[Crawler] Lỗi bóc tách stream tập phim: {e}")
            return None


crawler = MovieCrawler()
