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
from urllib.parse import quote, urlparse, urljoin

import db

logger = logging.getLogger("MovieBot.Crawler")

DEFAULT_TIMEOUT = 12

SOURCE_LABELS = {
    "phimapi": "KKPhim",
    "vsmov": "VSMov"
}

CATEGORIES = {
    "phim-bo": "📺 Phim Bộ",
    "phim-le": "🎬 Phim Lẻ",
    "hoat-hinh": "🎨 Hoạt Hình",
    "tv-shows": "🎙 TV Shows",
    "phim-moi-cap-nhat": "🔥 Phim Mới",
    "phim-dang-chieu": "⚡ Đang Chiếu",
    "phim-hoan-thanh": "🏁 Trọn Bộ"
}

COUNTRIES = {
    "trung-quoc": "🇨🇳 Trung Quốc",
    "han-quoc": "🇰🇷 Hàn Quốc",
    "au-my": "🇺🇸 Âu Mỹ",
    "nhat-ban": "🇯🇵 Nhật Bản",
    "thai-lan": "🇹🇭 Thái Lan",
    "viet-nam": "🇻🇳 Việt Nam",
    "an-do": "🇮🇳 Ấn Độ",
    "dai-loan": "🇹🇼 Đài Loan",
    "hong-kong": "🇭🇰 Hồng Kông",
    "anh": "🇬🇧 Anh",
    "phap": "🇫🇷 Pháp"
}

YEARS = ["2026", "2025", "2024", "2023", "2022", "2021", "2020", "2019", "2018"]

GENRES = {
    "co-trang": "⚔️ Cổ Trang",
    "hanh-dong": "💥 Hành Động",
    "tinh-cam": "❤️ Tình Cảm",
    "vo-thuat": "🥋 Võ Thuật",
    "hai-huoc": "😂 Hài Hước",
    "kinh-di": "👻 Kinh Dị",
    "khoa-hoc-vien-tuong": "🛸 Viễn Tưởng",
    "tam-ly": "🧠 Tâm Lý",
    "hinh-su": "🚓 Hình Sự",
    "phieu-luu": "🧭 Phiêu Lưu",
    "hoc-duong": "🎓 Học Đường",
    "gia-dinh": "🏡 Gia Đình"
}


def remove_vietnamese_accents(input_str: str) -> str:
    """Xóa dấu tiếng Việt: 'Người Nhện' -> 'Nguoi Nhen'"""
    if not input_str:
        return ""
    nfkd = unicodedata.normalize('NFKD', input_str)
    res = ''.join([c for c in nfkd if not unicodedata.combining(c)])
    return res.replace('đ', 'd').replace('Đ', 'D').strip()


class MovieCrawler:
    """Crawler đa nguồn hỗ trợ: PhimAPI (KKPhim) và VSMov"""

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

    # ==========================================================
    # LỌC PHIM NÂNG CAO (DANH MỤC, QUỐC GIA, NĂM, THỂ LOẠI, TỪ KHÓA)
    # ==========================================================
    async def filter_movies(self, category: str = None, country: str = None,
                            year: str = None, genre: str = None, keyword: str = None,
                            page: int = 1, source: str = None, limit: int = 12) -> Dict[str, Any]:
        """Lọc phim theo danh mục, quốc gia, năm, thể loại từ public API"""
        src = (source or self.get_active_source()).lower().strip()
        if src == "vsmov":
            return await self._filter_vsmov(category, country, year, genre, keyword, page)
        else:
            return await self._filter_phimapi(category, country, year, genre, keyword, page, limit)

    async def _filter_phimapi(self, category: str = None, country: str = None,
                              year: str = None, genre: str = None, keyword: str = None,
                              page: int = 1, limit: int = 12) -> Dict[str, Any]:
        params = {"page": str(page), "limit": str(limit)}
        if keyword:
            url = "https://phimapi.com/v1/api/tim-kiem"
            params["keyword"] = keyword
            if country:
                params["country"] = country
            if year:
                params["year"] = str(year)
            if category:
                params["category"] = category
        elif category:
            url = f"https://phimapi.com/v1/api/danh-sach/{category}"
            if country:
                params["country"] = country
            if year:
                params["year"] = str(year)
        elif genre:
            url = f"https://phimapi.com/v1/api/the-loai/{genre}"
            if country:
                params["country"] = country
            if year:
                params["year"] = str(year)
        elif country:
            url = f"https://phimapi.com/v1/api/quoc-gia/{country}"
            if year:
                params["year"] = str(year)
        elif year:
            url = f"https://phimapi.com/v1/api/nam-phat-hanh/{year}"
            if country:
                params["country"] = country
        else:
            url = "https://phimapi.com/danh-sach/phim-moi-cap-nhat"
            params = {"page": str(page)}

        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, params=params, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        d_obj = data.get("data", {})
                        items = d_obj.get("items", []) or data.get("items", [])
                        cdn = d_obj.get("APP_DOMAIN_CDN_IMAGE", "https://phimimg.com").rstrip("/")
                        pagination = d_obj.get("params", {}).get("pagination", {})
                        total_items = pagination.get("totalItems", len(items))
                        total_pages = pagination.get("totalPages", 1)
                        cur_p = pagination.get("currentPage", page)

                        norm_items = []
                        for it in items:
                            t_url = it.get("thumb_url") or it.get("poster_url") or ""
                            if t_url and not t_url.startswith("http"):
                                t_url = f"{cdn}/{t_url.lstrip('/')}"
                            norm_items.append({
                                "name": it.get("name") or "Phim",
                                "origin_name": it.get("origin_name", ""),
                                "slug": it.get("slug", ""),
                                "year": it.get("year", ""),
                                "quality": it.get("quality", "HD"),
                                "lang": it.get("lang", "Vietsub"),
                                "type": it.get("type", ""),
                                "thumb_url": t_url,
                                "source": "phimapi"
                            })

                        # Nếu kết hợp cả Thể loại và Loại phim (phim bộ / phim lẻ / hoạt hình)
                        if genre and category:
                            cat_type_map = {
                                "phim-bo": ["series"],
                                "phim-le": ["single"],
                                "hoat-hinh": ["hoathinh", "anime"],
                                "tv-shows": ["tvshows"]
                            }
                            allowed_types = cat_type_map.get(category)
                            if allowed_types:
                                norm_items = [it for it in norm_items if it.get("type") in allowed_types]

                        return {
                            "items": norm_items,
                            "current_page": cur_p,
                            "total_pages": total_pages,
                            "total_items": total_items,
                            "source": "phimapi"
                        }
            except Exception as e:
                logger.error(f"[Crawler-PhimAPI] Lỗi filter_movies: {e}")
        return {"items": [], "current_page": page, "total_pages": 1, "total_items": 0, "source": "phimapi"}

    async def _filter_vsmov(self, category: str = None, country: str = None,
                            year: str = None, genre: str = None, keyword: str = None,
                            page: int = 1) -> Dict[str, Any]:
        params = {"page": str(page)}
        if keyword:
            url = "https://vsmov.com/api/tim-kiem"
            params["keyword"] = keyword
        elif category:
            url = f"https://vsmov.com/api/danh-sach/{category}"
        elif country:
            url = f"https://vsmov.com/api/quoc-gia/{country}"
        elif genre:
            url = f"https://vsmov.com/api/the-loai/{genre}"
        else:
            url = "https://vsmov.com/api/danh-sach/phim-moi-cap-nhat"

        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, params=params, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        items = data.get("items", [])
                        pagination = data.get("pagination", {})
                        cur_p = pagination.get("currentPage", page)
                        total_pages = pagination.get("totalPages", 1)
                        total_items = pagination.get("totalItems", len(items))

                        norm_items = []
                        for it in items:
                            norm_items.append({
                                "name": it.get("name") or "Phim",
                                "origin_name": it.get("origin_name", ""),
                                "slug": it.get("slug", ""),
                                "year": it.get("year", ""),
                                "quality": it.get("quality", "HD"),
                                "lang": it.get("lang", "Vietsub"),
                                "thumb_url": it.get("thumb_url") or it.get("poster_url", ""),
                                "source": "vsmov"
                            })
                        return {
                            "items": norm_items,
                            "current_page": cur_p,
                            "total_pages": total_pages,
                            "total_items": total_items,
                            "source": "vsmov"
                        }
            except Exception as e:
                logger.error(f"[Crawler-VSMov] Lỗi filter_movies: {e}")
        return {"items": [], "current_page": page, "total_pages": 1, "total_items": 0, "source": "vsmov"}
    # ==========================================================
    async def search_all_sources(self, keyword: str) -> List[Dict[str, Any]]:
        """Tìm kiếm đồng thời trên cả 2 nguồn tốc độ cao (KKPhim, VSMov) và gộp kết quả"""
        clean_kw = keyword.strip()
        tasks = [
            self._search_phimapi(clean_kw),
            self._search_vsmov(clean_kw)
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

    # ==========================================================
    # 3. CHI TIẾT PHIM & TẬP PHIM (MOVIE DETAIL & EPISODES)
    # ==========================================================
    async def get_movie_detail(self, slug: str, source: str = None) -> Optional[Dict[str, Any]]:
        src = (source or self.get_active_source()).lower().strip()
        if src == "vsmov":
            return await self._detail_vsmov(slug)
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


    # ==========================================================
    # 4. TRÍCH XUẤT LUỒNG STREAM / M3U8 & SUBTITLE (STREAM RESOLVER)
    # ==========================================================
    async def _resolve_vsmov_info(self, embed_url: str) -> tuple:
        """
        Bóc tách signedMasterUrl có chữ ký token và danh sách file phụ đề (.vtt) từ trang embed của VSMov.
        Trả về tuple: (stream_url, sub_url, subtitles_list)
        """
        if not embed_url:
            return "", None, []

        m3u8_url = ""
        sub_url = None
        subtitles = []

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
                            m3u8_url = m.group(1).replace("\\/", "/")

                        sub_match = re.search(r'subtitles\s*:\s*(\[[^\]]*\])', html)
                        if sub_match:
                            try:
                                raw_subs = json.loads(sub_match.group(1))
                                for s in raw_subs:
                                    s_url = s.get("url", "")
                                    if s_url:
                                        full_sub_url = urljoin(embed_url, s_url)
                                        subtitles.append({
                                            "name": s.get("name", ""),
                                            "url": full_sub_url,
                                            "code": s.get("code", "")
                                        })
                            except Exception as je:
                                logger.debug(f"[VSMov] Lỗi parse JSON subtitles: {je}")
        except Exception as e:
            logger.debug(f"[VSMov] Không bóc được embed info ({e})")

        if not m3u8_url:
            if "/video/" in embed_url:
                clean_url = embed_url.split("?")[0].rstrip("/")
                m3u8_url = clean_url.replace("/video/", "/stream/") + "/master.m3u8"
            else:
                m3u8_url = embed_url

        # Ưu tiên phụ đề tiếng Việt (code == 'vie' hoặc tên chứa 'việt' / 'viet')
        if subtitles:
            for s in subtitles:
                c = s.get("code", "").lower()
                n = s.get("name", "").lower()
                if c in ("vie", "vi", "vn") or "việt" in n or "viet" in n:
                    sub_url = s["url"]
                    break
            if not sub_url:
                sub_url = subtitles[0]["url"]

        return m3u8_url, sub_url, subtitles

    async def _resolve_vsmov_m3u8(self, embed_url: str) -> str:
        """Bóc tách signedMasterUrl có chữ ký token từ trang embed của VSMov (hàm tương thích ngược)"""
        m3u8_url, _, _ = await self._resolve_vsmov_info(embed_url)
        return m3u8_url

    async def extract_episode_stream(self, detail: Dict[str, Any], server_idx: int = 0, ep_idx: int = 0) -> Optional[Dict[str, Any]]:
        """Bóc tách thông tin tập, link phát m3u8 direct, phụ đề .vtt (nếu có) và Referer chuẩn xác"""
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

            sub_url = None
            subtitles = []

            # Xử lý theo từng nguồn
            if source == "vsmov":
                referer = "https://vsmov.com/"
                if link_embed:
                    res_m3u8, sub_url, subtitles = await self._resolve_vsmov_info(link_embed)
                    if not link_m3u8:
                        link_m3u8 = res_m3u8
                elif not link_m3u8 and "/video/" in link_embed:
                    link_m3u8 = await self._resolve_vsmov_m3u8(link_embed)
                stream_url = link_m3u8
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
                "referer": referer,
                "sub_url": sub_url,
                "subtitles": subtitles
            }
        except Exception as e:
            logger.error(f"[Crawler] Lỗi bóc tách stream tập phim: {e}")
            return None


crawler = MovieCrawler()
