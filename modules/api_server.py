import os
import re
import math
import asyncio
import logging
from aiohttp import web
import config
import db
from modules.core import user, bot
from modules.crawler import crawler
from modules.jobs import enqueue_download_job

logger = logging.getLogger("MovieBot.API")

CHUNK_SIZE = 1024 * 1024  # 1MB chunk cho Telegram stream

THUMB_CACHE_DIR = os.path.join(config.DOWNLOAD_DIR, "thumbnails")
os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
WEB_INDEX_PATH = os.path.join(config.BASE_DIR, "web", "index.html")


def parse_range_header(range_header: str, file_size: int):
    """Bóc tách header HTTP Range (ví dụ: bytes=1048576-2097151)"""
    if not range_header or not range_header.startswith("bytes="):
        return None, None
    try:
        parts = range_header.replace("bytes=", "").split("-")
        start = int(parts[0]) if parts[0].strip() else 0
        end = int(parts[1]) if len(parts) > 1 and parts[1].strip() else file_size - 1
        if start >= file_size or start > end:
            return None, None
        end = min(end, file_size - 1)
        return start, end
    except Exception:
        return None, None


async def handle_cors(request: web.Request, response: web.StreamResponse):
    """Gắn CORS headers cho tất cả phản hồi"""
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, HEAD"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Range, Authorization, X-Requested-With"
    return response


class MovieApiServer:
    def __init__(self, host: str = "0.0.0.0", port: int = 8088):
        self.host = host
        self.port = port
        self.app = web.Application()
        self.runner = None
        self.site = None
        self._is_syncing = False
        self._setup_routes()

    def _setup_routes(self):
        self.app.router.add_route("OPTIONS", "/{tail:.*}", self.options_handler)
        self.app.router.add_get("/", self.serve_index)
        self.app.router.add_get("/api/movies", self.get_movies)
        self.app.router.add_post("/api/movies/sync", self.sync_vault)
        self.app.router.add_get("/api/movies/{id}/stream", self.stream_movie)
        self.app.router.add_get("/api/movies/{id}/thumbnail", self.get_thumbnail)
        self.app.router.add_get("/api/stats", self.get_stats)
        # External Movie API Endpoints (KKPhim)
        self.app.router.add_get("/api/external/latest", self.get_external_latest)
        self.app.router.add_get("/api/external/search", self.search_external)
        self.app.router.add_get("/api/external/movie/{slug}", self.get_external_movie)
        self.app.router.add_post("/api/external/download", self.download_external)
        self.app.router.add_post("/api/pull", self.pull_stream_api)
        self.app.router.add_post("/api/restart", self.restart_api)
        self.app.router.add_get("/api/restart", self.restart_api)

    async def serve_index(self, request: web.Request):
        """Phục vụ giao diện web xem phim trực tuyến"""
        if os.path.isfile(WEB_INDEX_PATH):
            return web.FileResponse(WEB_INDEX_PATH)
        return web.Response(status=404, text="MovieBot Web UI not found.")

    async def get_external_latest(self, request: web.Request):
        page = int(request.query.get("page", 1))
        items = await crawler.get_latest_movies(page=page)
        response = web.json_response({"page": page, "items": items})
        await handle_cors(request, response)
        return response

    async def search_external(self, request: web.Request):
        keyword = request.query.get("q", "")
        if not keyword:
            response = web.json_response({"items": []})
            await handle_cors(request, response)
            return response
        items = await crawler.search_movie(keyword)
        response = web.json_response({"keyword": keyword, "items": items})
        await handle_cors(request, response)
        return response

    async def get_external_movie(self, request: web.Request):
        slug = request.match_info.get("slug")
        if not slug:
            response = web.json_response({"error": "Missing slug"}, status=400)
            await handle_cors(request, response)
            return response
        detail = await crawler.get_movie_detail(slug)
        if not detail:
            response = web.json_response({"error": "Movie not found"}, status=404)
            await handle_cors(request, response)
            return response
        response = web.json_response(detail)
        await handle_cors(request, response)
        return response

    async def download_external(self, request: web.Request):
        """Kích hoạt tải tập phim từ kho mở lưu vào Topic Movie 317 của Telegram"""
        try:
            body = await request.json()
            slug = body.get("slug")
            server_idx = int(body.get("server_idx", 0))
            ep_idx = int(body.get("ep_idx", 0))

            detail = await crawler.get_movie_detail(slug)
            if not detail:
                response = web.json_response({"success": False, "error": "Không tìm thấy phim"}, status=404)
                await handle_cors(request, response)
                return response

            movie = detail.get("movie", {})
            ep_info = crawler.extract_episode_m3u8(detail, server_idx=server_idx, ep_idx=ep_idx)
            if not ep_info or not ep_info.get("link_m3u8"):
                response = web.json_response({"success": False, "error": "Không tìm thấy link m3u8"}, status=404)
                await handle_cors(request, response)
                return response

            clean_title = f"{movie.get('name', slug)} - {ep_info.get('ep_name', 'Tập 01')}"
            selected = {
                "url": ep_info["link_m3u8"],
                "referer": "https://phimapi.com/",
                "qualities": [movie.get("quality", "FHD")],
                "file_size": 0,
            }
            task = {
                "title": clean_title,
                "page_url": f"https://phimapi.com/phim/{slug}",
                "thumbnail": movie.get("thumb_url") or movie.get("poster_url"),
            }

            dest = db.get_topic_destinations()
            target_chat_id = dest.get("movie_group_id") or dest.get("group_id") or config.CONTROL_GROUP_ID

            # Tạo job đưa vào queue
            asyncio.create_task(enqueue_download_job(
                client=bot,
                message=None,
                task=task,
                selected=selected,
                idx=0,
                quality=movie.get("quality", "FHD"),
                reuse_message=False
            ))

            response = web.json_response({
                "success": True,
                "message": f"Đã thêm '{clean_title}' vào hàng đợi tải lên Telegram!",
                "stream_url": ep_info["link_m3u8"]
            })
            await handle_cors(request, response)
            return response
        except Exception as e:
            logger.error(f"[MovieAPI] Lỗi download_external: {e}")
            response = web.json_response({"success": False, "error": str(e)}, status=500)
            await handle_cors(request, response)
            return response

    async def restart_api(self, request: web.Request):
        """API endpoint để khởi động lại MovieBot Service (NSSM tự khôi phục sau khi exit)"""
        logger.info("[MovieAPI] Nhận yêu cầu khởi động lại Service từ API...")
        async def _do_restart():
            await asyncio.sleep(1)
            os._exit(0)
        asyncio.create_task(_do_restart())
        response = web.json_response({"success": True, "message": "MovieBot dang khoi dong lai trong 1 giay..."})
        await handle_cors(request, response)
        return response

    async def pull_stream_api(self, request: web.Request):
        """API endpoint để MWPlayer hoặc hệ thống ngoài kích hoạt kéo phim về Telegram"""
        try:
            body = await request.json()
            from modules.pull_handler import normalize_parsed_data, execute_pull_request
            norm_data = normalize_parsed_data(body)
            result = await execute_pull_request(norm_data, client=bot, message=None)
            response = web.json_response(result)
            await handle_cors(request, response)
            return response
        except Exception as e:
            logger.error(f"[MovieAPI] Lỗi pull_stream_api: {e}")
            response = web.json_response({"success": False, "error": str(e)}, status=500)
            await handle_cors(request, response)
            return response

    async def options_handler(self, request: web.Request):
        response = web.Response(status=200)
        await handle_cors(request, response)
        return response

    async def get_stats(self, request: web.Request):
        stats = db.get_cached_movies_stats()
        dest = db.get_topic_destinations()
        data = {
            "status": "online",
            "server": "MovieBot Media Streamer",
            "group_id": dest.get("movie_group_id") or dest.get("group_id"),
            "topic_movie": dest.get("topic_movie"),
            "total_movies": stats.get("total_movies", 0),
            "total_bytes": stats.get("total_bytes", 0),
            "is_syncing": self._is_syncing
        }
        response = web.json_response(data)
        await handle_cors(request, response)
        return response

    async def get_movies(self, request: web.Request):
        page = int(request.query.get("page", 1))
        limit = int(request.query.get("limit", 30))
        search = request.query.get("search")
        sort_by = request.query.get("sort_by", "upload_desc")
        tag = request.query.get("tag")

        # Nếu cache rỗng, tự động kích hoạt sync nền
        stats = db.get_cached_movies_stats()
        if stats.get("total_movies", 0) == 0 and not self._is_syncing:
            asyncio.create_task(self._do_sync_topic())

        data = db.query_cached_movies(page=page, limit=limit, search=search, sort_by=sort_by, tag=tag)

        # Gắn thêm đường dẫn stream & thumbnail đầy đủ
        base_url = f"http://{request.host}"
        for item in data.get("items", []):
            msg_id = item["id"]
            item["stream_url"] = f"{base_url}/api/movies/{msg_id}/stream"
            item["thumbnail_url"] = f"{base_url}/api/movies/{msg_id}/thumbnail"

        response = web.json_response(data)
        await handle_cors(request, response)
        return response

    async def sync_vault(self, request: web.Request):
        if self._is_syncing:
            response = web.json_response({"success": False, "message": "Đang đồng bộ..."})
            await handle_cors(request, response)
            return response

        asyncio.create_task(self._do_sync_topic())
        response = web.json_response({"success": True, "message": "Bắt đầu quét và đồng bộ kho phim Telegram!"})
        await handle_cors(request, response)
        return response

    async def _do_sync_topic(self):
        if self._is_syncing:
            return
        self._is_syncing = True
        logger.info("[MovieAPI] Bắt đầu quét và đồng bộ kho phim từ Telegram...")
        try:
            dest = db.get_topic_destinations()
            raw_group_id = dest.get("movie_group_id") or dest.get("group_id") or config.CONTROL_GROUP_ID
            raw_topic_id = dest.get("topic_movie") or "317"

            try:
                group_id = int(raw_group_id)
            except (ValueError, TypeError):
                group_id = raw_group_id

            try:
                topic_id = int(raw_topic_id)
            except (ValueError, TypeError):
                topic_id = 317

            count = 0
            # Đảm bảo Userbot có thể resolve và truy cập group_id
            try:
                from modules.core import ensure_userbot_in_chat
                await ensure_userbot_in_chat(group_id)
            except Exception as e_join:
                logger.warning(f"[MovieAPI] ensure_userbot_in_chat({group_id}) note: {e_join}")

            # Quét các tin nhắn trong topic bằng get_discussion_replies hoặc get_chat_history
            async def process_msg(msg):
                nonlocal count
                media = msg.video or (msg.document if msg.document and msg.document.mime_type and msg.document.mime_type.startswith("video/") else None)
                if not media:
                    return

                file_name = media.file_name or f"movie_{msg.id}.mp4"
                caption = msg.caption or ""
                # Bóc tách tiêu đề sạch từ caption hoặc tên file
                title = caption.split("\n")[0] if caption else file_name
                title = re.sub(r'^[🎬🎵\s]+', '', title).strip()
                title = re.sub(r'<[^>]+>', '', title).strip()  # Bỏ HTML tags

                # Bóc tách tags
                tags = []
                for match in re.finditer(r'#(\w+)', caption or title, re.UNICODE):
                    t = match.group(0)
                    if t not in tags:
                        tags.append(t)

                has_thumb = 1 if (getattr(media, "thumbs", None) or getattr(media, "thumbnail", None)) else 0
                created_at = msg.date.strftime("%Y-%m-%d %H:%M:%S") if msg.date else None

                db.upsert_cached_movie(
                    message_id=msg.id,
                    chat_id=str(group_id),
                    title=title,
                    file_name=file_name,
                    caption=caption,
                    file_size=media.file_size or 0,
                    duration=getattr(media, "duration", 0) or 0,
                    width=getattr(media, "width", 0) or 0,
                    height=getattr(media, "height", 0) or 0,
                    tags=",".join(tags),
                    has_thumb=has_thumb,
                    created_at=created_at
                )
                count += 1

            try:
                async for msg in user.get_discussion_replies(group_id, topic_id, limit=2000):
                    await process_msg(msg)
            except Exception as e_disc:
                logger.warning(f"[MovieAPI] get_discussion_replies không khả dụng: {e_disc}. Chuyển sang get_chat_history...")
                async for msg in user.get_chat_history(group_id, limit=2000):
                    if getattr(msg, "reply_to_message_id", None) == topic_id or getattr(msg, "message_thread_id", None) == topic_id:
                        await process_msg(msg)

            logger.info(f"[MovieAPI] Quét xong {count} video trong kho phim!")
        except Exception as e:
            logger.error(f"[MovieAPI] Lỗi quét kho phim Telegram: {e}")
        finally:
            self._is_syncing = False

    async def get_thumbnail(self, request: web.Request):
        msg_id_str = request.match_info.get("id")
        try:
            msg_id = int(msg_id_str)
        except (ValueError, TypeError):
            return web.Response(status=400, text="Invalid movie ID")

        cached_thumb = os.path.join(THUMB_CACHE_DIR, f"thumb_{msg_id}.jpg")
        if os.path.exists(cached_thumb) and os.path.getsize(cached_thumb) > 0:
            return web.FileResponse(cached_thumb, headers={
                "Content-Type": "image/jpeg",
                "Cache-Control": "public, max-age=604800",
                "Access-Control-Allow-Origin": "*"
            })

        dest = db.get_topic_destinations()
        raw_group_id = dest.get("movie_group_id") or dest.get("group_id") or config.CONTROL_GROUP_ID
        try:
            group_id = int(raw_group_id)
        except Exception:
            group_id = raw_group_id

        try:
            msg = await user.get_messages(group_id, message_ids=msg_id)
            if not msg:
                return web.Response(status=404, text="Message not found")

            media = msg.video or msg.document
            if not media:
                return web.Response(status=404, text="No media")

            thumbs = getattr(media, "thumbs", None)
            thumb = thumbs[0] if (thumbs and len(thumbs) > 0) else getattr(media, "thumbnail", None)

            if thumb:
                dl_path = await user.download_media(thumb.file_id, file_name=cached_thumb)
                if dl_path and os.path.exists(dl_path):
                    return web.FileResponse(dl_path, headers={
                        "Content-Type": "image/jpeg",
                        "Cache-Control": "public, max-age=604800",
                        "Access-Control-Allow-Origin": "*"
                    })

            return web.Response(status=404, text="No thumbnail available")
        except Exception as e:
            logger.error(f"[MovieAPI] Lỗi tải thumbnail #{msg_id}: {e}")
            return web.Response(status=500, text=str(e))

    async def stream_movie(self, request: web.Request):
        """Phát stream video trực tiếp từ Telegram hỗ trợ HTTP 206 Partial Content & Range seeking"""
        msg_id_str = request.match_info.get("id")
        try:
            msg_id = int(msg_id_str)
        except (ValueError, TypeError):
            return web.Response(status=400, text="Invalid movie ID")

        dest = db.get_topic_destinations()
        raw_group_id = dest.get("movie_group_id") or dest.get("group_id") or config.CONTROL_GROUP_ID
        try:
            group_id = int(raw_group_id)
        except Exception:
            group_id = raw_group_id

        try:
            msg = await user.get_messages(group_id, message_ids=msg_id)
            if not msg:
                return web.Response(status=404, text="Movie not found on Telegram")

            media = msg.video or msg.document
            if not media:
                return web.Response(status=404, text="No video in message")

            file_size = media.file_size
            file_name = media.file_name or f"movie_{msg_id}.mp4"
            mime_type = getattr(media, "mime_type", "video/mp4") or "video/mp4"

            range_header = request.headers.get("Range")
            start, end = parse_range_header(range_header, file_size)

            if start is not None and end is not None:
                # Trả về 206 Partial Content
                content_length = end - start + 1
                headers = {
                    "Content-Type": mime_type,
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(content_length),
                    "Accept-Ranges": "bytes",
                    "Access-Control-Allow-Origin": "*",
                    "Content-Disposition": f'inline; filename="{file_name}"'
                }
                response = web.StreamResponse(status=206, reason="Partial Content", headers=headers)
                await response.prepare(request)

                start_chunk = start // CHUNK_SIZE
                end_chunk = end // CHUNK_SIZE
                limit_chunks = end_chunk - start_chunk + 1
                offset_in_first_chunk = start % CHUNK_SIZE
                bytes_to_send = content_length

                try:
                    async for chunk in user.stream_media(msg, offset=start_chunk, limit=limit_chunks):
                        if offset_in_first_chunk > 0:
                            chunk = chunk[offset_in_first_chunk:]
                            offset_in_first_chunk = 0

                        if len(chunk) > bytes_to_send:
                            chunk = chunk[:bytes_to_send]

                        await response.write(chunk)
                        bytes_to_send -= len(chunk)
                        if bytes_to_send <= 0:
                            break
                except Exception as e_stream:
                    # Client cancel / seek
                    pass

                await response.write_eof()
                return response
            else:
                # Phát toàn bộ video từ đầu (200 OK)
                headers = {
                    "Content-Type": mime_type,
                    "Content-Length": str(file_size),
                    "Accept-Ranges": "bytes",
                    "Access-Control-Allow-Origin": "*",
                    "Content-Disposition": f'inline; filename="{file_name}"'
                }
                response = web.StreamResponse(status=200, headers=headers)
                await response.prepare(request)

                try:
                    async for chunk in user.stream_media(msg):
                        await response.write(chunk)
                except Exception:
                    pass

                await response.write_eof()
                return response

        except Exception as e:
            logger.error(f"[MovieAPI] Lỗi stream video #{msg_id}: {e}")
            return web.Response(status=500, text=f"Streaming error: {e}")

    async def start(self):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, self.port)
        await self.site.start()
        logger.info(f"🚀 [MovieAPI] MovieBot Streaming Server đang chạy tại http://{self.host}:{self.port}")

    async def stop(self):
        if self.site:
            await self.site.stop()
        if self.runner:
            await self.runner.cleanup()
        logger.info("[MovieAPI] MovieBot Streaming Server đã dừng.")


api_server = MovieApiServer(host=config.API_SERVER_HOST, port=config.API_SERVER_PORT)


async def start_api_server():
    try:
        await api_server.start()
    except Exception as e:
        logger.error(f"[MovieAPI] Không thể khởi chạy API server: {e}")
