import aiohttp
import asyncio
import logging
from typing import List, Dict, Optional, Any
from urllib.parse import quote

logger = logging.getLogger("MovieBot.Crawler")

KKPHIM_API_BASE = "https://phimapi.com"
DEFAULT_TIMEOUT = 12


class MovieCrawler:
    """Crawler lấy dữ liệu phim và link m3u8 từ kho phim mở KKPhim (phimapi.com)"""

    def __init__(self):
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json"
        }

    async def get_latest_movies(self, page: int = 1) -> List[Dict[str, Any]]:
        """Lấy danh sách các phim mới cập nhật nhất hôm nay"""
        url = f"{KKPHIM_API_BASE}/danh-sach/phim-moi-cap-nhat?page={page}"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("items", [])
            except Exception as e:
                logger.error(f"[Crawler] Lỗi fetch phim mới trang {page}: {e}")
        return []

    async def search_movie(self, keyword: str) -> List[Dict[str, Any]]:
        """Tìm kiếm phim theo tên hoặc từ khóa"""
        encoded_kw = quote(keyword.strip())
        url = f"{KKPHIM_API_BASE}/v1/api/tim-kiem?keyword={encoded_kw}&limit=12"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data.get("data", {}).get("items", [])
            except Exception as e:
                logger.error(f"[Crawler] Lỗi tìm kiếm '{keyword}': {e}")
        return []

    async def get_movie_detail(self, slug: str) -> Optional[Dict[str, Any]]:
        """Lấy thông tin chi tiết phim, poster và danh sách tập có link m3u8"""
        url = f"{KKPHIM_API_BASE}/phim/{slug}"
        async with aiohttp.ClientSession(headers=self.headers) as session:
            try:
                async with session.get(url, timeout=DEFAULT_TIMEOUT) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status"):
                            return {
                                "movie": data.get("movie", {}),
                                "episodes": data.get("episodes", [])
                            }
            except Exception as e:
                logger.error(f"[Crawler] Lỗi lấy chi tiết phim '{slug}': {e}")
        return None

    def extract_episode_m3u8(self, detail: Dict[str, Any], server_idx: int = 0, ep_idx: int = 0) -> Optional[Dict[str, str]]:
        """Bóc tách link m3u8 và thông tin tập cụ thể"""
        try:
            episodes = detail.get("episodes", [])
            if not episodes or server_idx >= len(episodes):
                return None

            server = episodes[server_idx]
            server_name = server.get("server_name", "Vietsub")
            server_data = server.get("server_data", [])
            if not server_data or ep_idx >= len(server_data):
                return None

            ep = server_data[ep_idx]
            return {
                "server_name": server_name,
                "ep_name": ep.get("name", "Tập 01"),
                "ep_slug": ep.get("slug", "tap-01"),
                "link_m3u8": ep.get("link_m3u8", ""),
                "link_embed": ep.get("link_embed", "")
            }
        except Exception as e:
            logger.error(f"[Crawler] Lỗi bóc tách link tập phim: {e}")
            return None


crawler = MovieCrawler()
