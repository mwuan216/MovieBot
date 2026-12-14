import os
import re
import time
import glob
import html
import shutil
import asyncio
from urllib.parse import urlparse
from pyrogram import Client, errors
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

import config
import db
from downloader import (
    download_stream,
    make_progress_bar,
    format_time,
    format_duration,
    format_bytes,
    DownloadCancelledException,
    get_media_duration,
    get_video_metadata,
    generate_thumbnail,
    download_remote_poster,
    clean_and_tag_title,
    parse_time_to_seconds
)
from modules.core import (
    bot,
    user,
    logger,
    MAX_CONCURRENT_DOWNLOADS,
    get_max_concurrent_downloads,
    UPLOAD_LOCK,
    QUEUE_NOTIFY_EVENT,
    ACTIVE_JOBS,
    ALL_JOBS,
    SNIFFED_TASKS_BY_MSG
)
from modules.helpers import (
    get_job_cancel_markup,
    auto_delete_message
)

JOB_COUNTER = 0
MIN_FREE_DISK_GB = 4.0

class DownloadJob:
    """Đại diện cho một tác vụ tải phim trong hàng đợi"""
    def __init__(self, job_id: int, chat_id: int, status_msg: Message, stream_info: dict,
                 quality: str = None, page_title: str = None, page_url: str = None,
                 thumb_url: str = None, is_audio_only: bool = False,
                 trim_start: str = None, trim_end: str = None,
                 part_index: int = 1, total_parts: int = 1,
                 crawler_meta: dict = None, file_prefix: str = None,
                 file_paths: list = None, created_at: float = None,
                 sub_url: str = None):
        self.job_id = job_id
        self.chat_id = chat_id
        self.status_msg = status_msg
        self.stream_info = stream_info
        self.quality = quality
        self.page_title = page_title or "Video"
        self.page_url = page_url
        self.thumb_url = thumb_url
        self.is_audio_only = is_audio_only
        self.trim_start = trim_start
        self.trim_end = trim_end
        self.part_index = part_index
        self.total_parts = total_parts
        self.crawler_meta = crawler_meta or {}
        self.sub_url = sub_url or (stream_info.get("sub_url") if isinstance(stream_info, dict) else None) or (self.crawler_meta.get("sub_url") if isinstance(self.crawler_meta, dict) else None)
        self.created_at = created_at or time.time()
        self.download_started_at = None
        self.download_ended_at = None
        self.upload_started_at = None
        self.completed_at = None
        self.cancel_flag = False
        self.state = "QUEUED"  # QUEUED, DOWNLOADING, WAITING_UPLOAD, UPLOADING, COMPLETED, CANCELLED, ERROR
        self.file_paths = file_paths or []
        self.thumb_path = ""
        self.file_prefix = file_prefix or f"{'aud' if is_audio_only else 'vid'}_job_{job_id}_{int(time.time())}"
        self.async_task: asyncio.Task = None

    def is_cancelled(self) -> bool:
        return self.cancel_flag

    def cancel(self):
        self.cancel_flag = True
        self.state = "CANCELLED"
        try:
            db.remove_persistent_job(self.job_id)
        except Exception:
            pass
        if self.async_task and not self.async_task.done():
            self.async_task.cancel()


class UploadTracker:
    def __init__(self, message: Message, job_id: int, cancel_check=None, dest_title: str = "Saved Messages", is_audio: bool = False, engine_name: str = ""):
        self.message = message
        self.job_id = job_id
        self.dest_title = dest_title
        self.is_audio = is_audio
        self.engine_name = engine_name
        self.last_update = 0.0
        self.last_bytes = 0
        self.cancel_check = cancel_check
        self.start_time = time.time()
        self._is_updating = False

    async def _safe_edit_background(self, text: str, markup):
        try:
            if self.message:
                await self.message.edit_text(text, reply_markup=markup)
        except errors.FloodWait as fw:
            self.last_update = time.time() + fw.value
        except Exception:
            pass
        finally:
            self._is_updating = False

    async def callback(self, current, total):
        if self.cancel_check and self.cancel_check():
            raise asyncio.CancelledError()

        now = time.time()
        if now - self.last_update < 5.5 and current != total:
            return

        dt = now - self.last_update if self.last_update > 0 else (now - self.start_time)
        db_bytes = current - self.last_bytes if self.last_update > 0 else current
        speed = (db_bytes / dt) if dt > 0 else 0
        speed_mb = speed / (1024 * 1024)

        self.last_update = now
        self.last_bytes = current

        percent = (current / total * 100) if total > 0 else 0.0
        bar = make_progress_bar(percent)
        cur_mb = current / (1024 * 1024)
        tot_mb = total / (1024 * 1024)

        rem_bytes = max(0, total - current)
        eta_sec = (rem_bytes / speed) if speed > 0 else 0
        eta_str = format_time(eta_sec)

        cancel_markup = get_job_cancel_markup(self.job_id)
        media_label = "Audio MP3" if self.is_audio else "video"
        media_icon = "🎵" if self.is_audio else "📤"

        if not self.message:
            return

        eng_tag = f" [{self.engine_name}]" if self.engine_name else ""
        if current >= total and total > 0:
            header_text = f"⚡ <b>[Job #{self.job_id}] Đã truyền đủ dữ liệu, đang hoàn tất gửi media lên {self.dest_title}{eng_tag}...</b>"
        else:
            header_text = f"{media_icon} <b>[Job #{self.job_id}] Đang tải {media_label} lên {self.dest_title}{eng_tag}...</b>"

        edit_text_content = (
            f"{header_text}\n"
            f"<code>{bar}</code>\n"
            f"📊 Đã gửi: <code>{cur_mb:.1f} MB</code> / <code>{tot_mb:.1f} MB</code>\n"
            f"⚡ Tốc độ: <code>{speed_mb:.2f} MB/s</code> | ⏱ Còn lại: <code>{eta_str}</code>\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )

        if not self._is_updating:
            self._is_updating = True
            asyncio.create_task(self._safe_edit_background(edit_text_content, cancel_markup))


async def cancel_specific_job(message: Message, job_id: int):
    """Hủy một tác vụ cụ thể dựa trên ID"""
    job = ALL_JOBS.get(job_id)
    if not job or job.is_cancelled():
        if message:
            ans = await message.reply_text(f"ℹ️ <b>[Job #{job_id}]</b> không tồn tại hoặc đã hoàn tất/hủy trước đó.")
            asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
        return

    was_queued = (job.state == "QUEUED")
    job.cancel()
    if was_queued:
        if job.status_msg:
            try:
                await job.status_msg.edit_text(
                    f"🛑 <b>[Job #{job.job_id}] Đã xóa khỏi hàng đợi thành công!</b>\n"
                    f"🎬 <b>{html.escape(job.page_title[:50])}</b>",
                    reply_markup=None
                )
                asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=15))
            except Exception:
                pass
        ALL_JOBS.pop(job_id, None)

    ACTIVE_JOBS.pop(job_id, None)
    QUEUE_NOTIFY_EVENT.set()
    if message:
        ans = await message.reply_text(
            f"🛑 <b>Đã hủy thành công [Job #{job_id}]!</b>\n"
            f"🎬 <b>{html.escape(job.page_title[:50])}</b>"
        )
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))


async def stop_or_cancel_all(message: Message):
    """Dừng toàn bộ các tác vụ đang tải và trong hàng đợi"""
    jobs_to_cancel = [j for j in list(ALL_JOBS.values()) if not j.is_cancelled()]
    stopped_count = len(jobs_to_cancel)

    for j in jobs_to_cancel:
        was_queued = (j.state == "QUEUED")
        j.cancel()
        if was_queued:
            if j.status_msg:
                try:
                    await j.status_msg.edit_text(
                        f"🛑 <b>[Job #{j.job_id}] Đã xóa khỏi hàng đợi.</b>\n"
                        f"🎬 <b>{html.escape(j.page_title[:50])}</b>",
                        reply_markup=None
                    )
                    asyncio.create_task(auto_delete_message(j.status_msg, delay_seconds=15))
                except Exception:
                    pass
            ALL_JOBS.pop(j.job_id, None)

    ACTIVE_JOBS.clear()
    QUEUE_NOTIFY_EVENT.set()
    if stopped_count > 0:
        ans = await message.reply_text(f"🛑 <b>Đã hủy toàn bộ {stopped_count} tác vụ đang tải và trong hàng đợi!</b>")
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))
    else:
        ans = await message.reply_text("ℹ️ Không có tác vụ hay hàng đợi nào đang hoạt động.")
        asyncio.create_task(auto_delete_message(ans, delay_seconds=15))


async def send_queue_status(message: Message):
    """Hiển thị danh sách hàng đợi với các nút bấm Inline hủy tương ứng"""
    lines = ["📋 <b>DANH SÁCH HÀNG ĐỢI TẢI PHIM</b>\n──────────────────────"]
    btn_rows = []

    active_list = [j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state != "COMPLETED"]
    if active_list:
        lines.append(f"⚡ <b>Đang tải song song ({len(active_list)}/{MAX_CONCURRENT_DOWNLOADS} slot):</b>")
        for aj in active_list:
            q_str = f" ({aj.quality}p)" if aj.quality else " (Gốc)"
            state_badge = "📥 Tải về" if aj.state == "DOWNLOADING" else ("⏳ Đợi Upload" if aj.state == "WAITING_UPLOAD" else ("📤 Đang gửi" if aj.state == "UPLOADING" else aj.state))
            lines.append(f"▶️ <b>[Job #{aj.job_id}]</b> <code>{html.escape(aj.page_title[:38])}</code>{q_str}")
            lines.append(f"   ↳ Trạng thái: <code>{state_badge}</code>")
            btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{aj.job_id}", callback_data=f"cancel_{aj.job_id}")])
        lines.append("")

    queued_jobs = [j for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled()]
    if queued_jobs:
        lines.append(f"⏳ <b>Đang chờ xử lý ({len(queued_jobs)} tác vụ):</b>")
        for q_idx, qj in enumerate(queued_jobs, start=1):
            q_str = f" ({qj.quality}p)" if qj.quality else " (Gốc)"
            lines.append(f"<b>{q_idx}. [Job #{qj.job_id}]</b> <code>{html.escape(qj.page_title[:35])}</code>{q_str}")
            btn_rows.append([InlineKeyboardButton(f"🛑 Hủy Job #{qj.job_id} (Chờ)", callback_data=f"cancel_{qj.job_id}")])
    elif not active_list:
        lines.append("ℹ️ Hiện tại không có tác vụ nào đang tải hoặc chờ.")
        lines.append("💡 Hãy gửi link video/phim để bắt đầu tải!")

    if active_list or queued_jobs:
        btn_rows.append([InlineKeyboardButton("🛑 Hủy tất cả", callback_data="cancel_all")])

    markup = InlineKeyboardMarkup(btn_rows) if btn_rows else None
    await message.reply_text("\n".join(lines), reply_markup=markup)


async def enqueue_download_job(client: Client, message: Message, task: dict, selected: dict, idx: int,
                               quality: str = None, is_audio_only: bool = False,
                               trim_start: str = None, trim_end: str = None,
                               reuse_message: bool = False,
                               part_index: int = 1, total_parts: int = 1,
                               silent: bool = False):
    """Tạo DownloadJob và đưa vào hàng đợi song song thông minh"""
    global JOB_COUNTER
    chat_id = message.chat.id if message else config.CONTROL_GROUP_ID
    JOB_COUNTER += 1
    job_id = JOB_COUNTER

    current_mode = db.get_download_mode()
    if not is_audio_only:
        is_audio_only = (current_mode == "mp3") or (quality and str(quality).lower() == "mp3")

    media_icon = "🎵" if is_audio_only else "🎬"
    stream_icon = "🎵" if is_audio_only else "📹"

    if is_audio_only:
        q_label = " định dạng <b>Audio MP3 (192k)</b>"
        dur = selected.get("duration") or task.get("duration") or 0
        sz_text = format_bytes(int(192 * 1000 / 8 * dur)) if dur > 0 else None
        size_info = f" (<code>~{sz_text}</code>)" if sz_text else ""
    elif quality:
        q_label = f" chất lượng <b>{quality}p</b>"
        quality_sizes = selected.get("quality_sizes") or {}
        q_key = f"{quality}p"
        sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
        size_info = f" (<code>~{sz}</code>)" if sz else ""
    else:
        q_label = " chất lượng <b>tốt nhất (gốc)</b>"
        quality_sizes = selected.get("quality_sizes") or {}
        q_key = (selected.get("qualities") or [""])[0]
        sz = quality_sizes.get(q_key) or (format_bytes(selected.get("file_size")) if selected.get("file_size") else None)
        size_info = f" (<code>~{sz}</code>)" if sz else ""

    page_title = task.get("title", "Video")
    part_badge = f" [Đoạn {part_index}/{total_parts}]" if total_parts > 1 else ""

    trim_info = ""
    if trim_start and trim_end:
        s_sec = parse_time_to_seconds(trim_start)
        e_sec = parse_time_to_seconds(trim_end)
        seg_dur = (e_sec - s_sec) if (s_sec is not None and e_sec is not None and e_sec > s_sec) else 0
        dur_info = f" ({format_duration(seg_dur)})" if seg_dur > 0 else ""
        trim_info = f"\n✂️ Cắt phân đoạn{part_badge}: <code>{trim_start} -> {trim_end}</code>{dur_info}"

    max_concurrent = get_max_concurrent_downloads()
    active_count = len([j for j in ACTIVE_JOBS.values() if not j.is_cancelled() and j.state == "DOWNLOADING"])
    queued_count = sum(1 for j in ALL_JOBS.values() if j.state == "QUEUED" and not j.is_cancelled())

    cancel_markup = get_job_cancel_markup(job_id)

    if active_count < max_concurrent:
        slot_label = f" (Slot {active_count + 1}/{max_concurrent})" if max_concurrent > 1 else " (Tuần tự)"
        status_text = (
            f"⚡ <b>[Job #{job_id}] Kích hoạt tải ngay{slot_label}!</b>\n"
            f"{media_icon} <b>{html.escape(page_title[:50])}</b>{part_badge}\n"
            f"{stream_icon} Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )
    else:
        wait_label = "⏳ Sẽ tự động tải ngay khi luồng hiện tại hoàn tất.\n" if max_concurrent == 1 else "⏳ Sẽ tự động tải ngay khi có 1 trong các luồng đang tải hoàn tất.\n"
        status_text = (
            f"📥 <b>[Job #{job_id}] Đã thêm vào hàng đợi!</b> (Vị trí chờ: <b>#{queued_count + 1}</b>)\n"
            f"{media_icon} <b>{html.escape(page_title[:50])}</b>{part_badge}\n"
            f"{stream_icon} Luồng <b>[{idx + 1}]</b> với{q_label}{size_info}{trim_info}\n"
            f"{wait_label}"
            f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
        )

    job = DownloadJob(
        job_id=job_id,
        chat_id=chat_id,
        status_msg=None,
        stream_info=selected,
        quality=quality,
        page_title=page_title,
        page_url=task.get("page_url"),
        thumb_url=task.get("thumbnail") or selected.get("thumbnail"),
        is_audio_only=is_audio_only,
        trim_start=trim_start,
        trim_end=trim_end,
        part_index=part_index,
        total_parts=total_parts,
        crawler_meta=task.get("crawler_meta") or selected.get("crawler_meta"),
        sub_url=selected.get("sub_url") or (task.get("crawler_meta") or {}).get("sub_url")
    )
    ALL_JOBS[job_id] = job

    status_msg = None
    if not silent and message:
        if reuse_message:
            try:
                await message.edit_text(status_text, reply_markup=cancel_markup)
                status_msg = message
            except errors.FloodWait as fw:
                await asyncio.sleep(fw.value + 1)
                try:
                    await message.edit_text(status_text, reply_markup=cancel_markup)
                    status_msg = message
                except Exception:
                    pass
            except Exception:
                pass

        if not status_msg:
            try:
                status_msg = await message.reply_text(status_text, reply_markup=cancel_markup)
            except errors.FloodWait as fw:
                await asyncio.sleep(fw.value + 1)
                try:
                    status_msg = await message.reply_text(status_text, reply_markup=cancel_markup)
                except Exception:
                    pass
            except Exception as e:
                logger.warning(f"Không thể gửi tin nhắn trạng thái cho Job #{job_id}: {e}")

        if getattr(message, "reply_to_message", None) and message.reply_to_message.id in SNIFFED_TASKS_BY_MSG:
            asyncio.create_task(auto_delete_message(message.reply_to_message, delay_seconds=2))

    job.status_msg = status_msg
    try:
        db.save_persistent_job(
            job_id=job.job_id,
            chat_id=job.chat_id,
            status_msg_id=status_msg.id if status_msg else None,
            state=job.state,
            file_prefix=job.file_prefix,
            file_paths=job.file_paths,
            payload={
                "stream_info": job.stream_info,
                "quality": job.quality,
                "page_title": job.page_title,
                "page_url": job.page_url,
                "thumb_url": job.thumb_url,
                "is_audio_only": job.is_audio_only,
                "trim_start": job.trim_start,
                "trim_end": job.trim_end,
                "part_index": job.part_index,
                "total_parts": job.total_parts,
                "crawler_meta": job.crawler_meta,
            },
            created_at=job.created_at,
        )
    except Exception as e:
        logger.debug(f"Không thể lưu persistent job #{job.job_id}: {e}")
    QUEUE_NOTIFY_EVENT.set()
    return job


async def run_pipeline_job(job: DownloadJob):
    """
    Quy trình xử lý Job:
    1. Giai đoạn Tải (Download): Chạy song song độc lập tối đa 2 job.
    2. Giai đoạn Xử lý FFmpeg & Upload Telegram: Tuần tự thông qua UPLOAD_LOCK để bảo vệ CPU/RAM.
    """
    current_loop = asyncio.get_running_loop()
    job.thumb_path = os.path.join(config.DOWNLOAD_DIR, f"thumb_job_{job.job_id}_{int(time.time())}.jpg")
    cancel_markup = get_job_cancel_markup(job.job_id)

    def is_cancelled():
        return job.is_cancelled()

    last_progress_edit = 0.0
    is_editing_progress = False

    def sync_progress_callback(text_to_show):
        nonlocal last_progress_edit, is_editing_progress
        now = time.time()
        if is_editing_progress or (now - last_progress_edit < 5.5):
            return
        last_progress_edit = now

        async def edit_coro():
            nonlocal last_progress_edit, is_editing_progress
            if not job.status_msg or is_editing_progress:
                return
            is_editing_progress = True
            try:
                await job.status_msg.edit_text(text_to_show, reply_markup=cancel_markup)
            except errors.FloodWait as fw:
                last_progress_edit = time.time() + fw.value
            except Exception:
                pass
            finally:
                is_editing_progress = False

        asyncio.run_coroutine_threadsafe(edit_coro(), current_loop)

    try:
        user_id = job.chat_id
        referer = job.stream_info.get("referer", "")
        if not referer or referer == job.stream_info.get("url"):
            referer = db.get_best_referer(user_id, job.stream_info["url"])

        cancel_cmd_str = f"/cancel_{job.job_id}"

        # ---------------- GIAI ĐOẠN 1: TẢI VỀ SONG SONG ----------------
        if not job.download_started_at:
            job.download_started_at = time.time()

        target_stream_url = job.stream_info["url"]
        if job.quality and job.stream_info.get("quality_urls"):
            q_clean = job.quality.lower().strip()
            q_with_p = q_clean if q_clean.endswith("p") else f"{q_clean}p"
            q_without_p = q_clean.rstrip("p")
            q_urls = job.stream_info["quality_urls"]
            matched_url = q_urls.get(q_with_p) or q_urls.get(q_without_p)
            if matched_url:
                target_stream_url = matched_url

        valid_existing = [
            fp for fp in (job.file_paths or [])
            if fp and os.path.exists(fp) and os.path.getsize(fp) > 0
        ]
        if valid_existing:
            file_paths = valid_existing
            downloaded_title = job.page_title
            job.download_ended_at = job.download_ended_at or time.time()
        else:
            sub_url = (
                getattr(job, "sub_url", None)
                or (job.stream_info.get("sub_url") if isinstance(job.stream_info, dict) else None)
                or (job.crawler_meta.get("sub_url") if isinstance(job.crawler_meta, dict) else None)
            )
            try:
                file_paths, downloaded_title = await current_loop.run_in_executor(
                    None,
                    download_stream,
                    target_stream_url,
                    referer,
                    job.stream_info.get("origin", ""),
                    job.stream_info.get("cookie", ""),
                    job.file_prefix,
                    config.DOWNLOAD_DIR,
                    sync_progress_callback,
                    is_cancelled,
                    job.quality,
                    cancel_cmd_str,
                    job.is_audio_only,
                    job.trim_start,
                    job.trim_end,
                    sub_url
                )
            except Exception as dl_err:
                if "404" not in str(dl_err):
                    raise
                # Fallback khi link m3u8/index trả về 404: thử bóc lại từ link_embed hoặc server khác
                fallback_candidates = []
                meta = job.crawler_meta if isinstance(job.crawler_meta, dict) else {}
                embed_url = meta.get("link_embed") or ""
                if embed_url:
                    try:
                        from sniffer import sniff_video_streams
                        sniff_res = await sniff_video_streams(embed_url, referer=referer or embed_url)
                        for s_item in (sniff_res or {}).get("streams", []):
                            cand_u = s_item.get("url", "")
                            if cand_u and cand_u != target_stream_url:
                                fallback_candidates.append((cand_u, embed_url))
                    except Exception:
                        pass
                c_slug = meta.get("slug") or ""
                c_source = meta.get("source") or ""
                c_ep_slug = (meta.get("ep_slug") or "").lower()
                c_ep_name = (meta.get("ep_name") or "").lower()
                if c_slug and c_source:
                    try:
                        from modules.crawler import crawler
                        for try_src in ([c_source] + [s for s in ("phimapi", "vsmov") if s != c_source]):
                            det = await crawler.get_movie_detail(c_slug, source=try_src)
                            if not det:
                                continue
                            for s_idx, srv in enumerate(det.get("episodes", [])):
                                for e_idx, ep_d in enumerate(srv.get("server_data", [])):
                                    e_slug = (ep_d.get("slug") or "").lower()
                                    e_name = (ep_d.get("name") or "").lower()
                                    if (c_ep_slug and e_slug == c_ep_slug) or (c_ep_name and e_name == c_ep_name):
                                        ep_s = await crawler.extract_episode_stream(det, server_idx=s_idx, ep_idx=e_idx)
                                        cand_u = (ep_s or {}).get("stream_url", "")
                                        cand_ref = (ep_s or {}).get("referer", referer)
                                        if cand_u and cand_u != target_stream_url:
                                            fallback_candidates.append((cand_u, cand_ref))
                    except Exception:
                        pass

                recovered = False
                last_fb_err = dl_err
                for fb_url, fb_ref in fallback_candidates:
                    try:
                        file_paths, downloaded_title = await current_loop.run_in_executor(
                            None,
                            download_stream,
                            fb_url,
                            fb_ref,
                            "",
                            "",
                            job.file_prefix,
                            config.DOWNLOAD_DIR,
                            sync_progress_callback,
                            is_cancelled,
                            job.quality,
                            cancel_cmd_str,
                            job.is_audio_only,
                            job.trim_start,
                            job.trim_end,
                            sub_url
                        )
                        recovered = True
                        break
                    except Exception as fb_err:
                        last_fb_err = fb_err
                if not recovered:
                    raise last_fb_err
            job.download_ended_at = time.time()
            job.file_paths = file_paths

        try:
            db.update_persistent_job_state(job.job_id, "WAITING_UPLOAD", file_paths=file_paths)
        except Exception:
            pass

        if is_cancelled():
            raise DownloadCancelledException()

        final_title = job.page_title or downloaded_title or "Video"
        total_parts = len(file_paths)

        # Trích xuất poster gốc chất lượng cao nếu có
        created_thumb = None
        if job.thumb_url:
            created_thumb = await current_loop.run_in_executor(
                None, download_remote_poster, job.thumb_url, job.thumb_path
            )

        # Lấy địa chỉ lưu trữ cấu hình
        vault_topics = db.get_topic_destinations()
        group_id_val = vault_topics.get("group_id")
        movie_gid_val = vault_topics.get("movie_group_id") or group_id_val

        target_dest = "me"
        target_thread_id = None
        dest_title = "Saved Messages"

        # Kiểm tra nếu job có custom destination (từ lệnh /pull của MWPlayer hoặc API)
        custom_dest = (job.stream_info.get("dest") if isinstance(job.stream_info, dict) else None)
        if not custom_dest and isinstance(job.crawler_meta, dict):
            custom_dest = job.crawler_meta.get("dest")

        custom_topic = (job.stream_info.get("topic") if isinstance(job.stream_info, dict) else None)
        if custom_topic is None and isinstance(job.crawler_meta, dict):
            custom_topic = job.crawler_meta.get("topic")

        if custom_dest or (custom_topic is not None and str(custom_topic).strip() != ""):
            if custom_dest:
                try:
                    target_dest = int(custom_dest)
                except ValueError:
                    target_dest = str(custom_dest).strip()
            else:
                raw_dest = movie_gid_val or group_id_val or db.get_upload_destination() or "me"
                try:
                    target_dest = int(raw_dest)
                except ValueError:
                    target_dest = raw_dest

            if custom_topic is not None and str(custom_topic).strip() not in ("", "0", "none", "null"):
                try:
                    target_thread_id = int(custom_topic)
                except ValueError:
                    target_thread_id = None
            else:
                target_thread_id = None

            dest_title = "Saved Messages" if str(target_dest).lower() == "me" else f"Chat {target_dest}"
            if target_thread_id:
                dest_title = f"{dest_title} (Topic #{target_thread_id})"
        elif not job.is_audio_only and vault_topics.get("topic_movie"):
            try:
                target_thread_id = int(vault_topics["topic_movie"])
            except ValueError:
                target_thread_id = None
            try:
                target_dest = int(movie_gid_val)
            except ValueError:
                target_dest = movie_gid_val
            dest_title = f"Topic Movie #{target_thread_id}"
        elif job.is_audio_only and vault_topics.get("topic_mp3") and group_id_val:
            try:
                target_thread_id = int(vault_topics["topic_mp3"])
            except ValueError:
                target_thread_id = None
            try:
                target_dest = int(group_id_val)
            except ValueError:
                target_dest = group_id_val
            dest_title = f"Topic MP3 #{target_thread_id}"
        elif group_id_val:
            try:
                target_dest = int(group_id_val)
            except ValueError:
                target_dest = group_id_val
            dest_title = f"Nhóm Cloud ({target_dest})"
        else:
            raw_dest = db.get_upload_destination() or "me"
            try:
                target_dest = int(raw_dest)
            except ValueError:
                target_dest = raw_dest
            dest_title = "Saved Messages" if str(target_dest) == "me" else f"Kênh/Chat ({target_dest})"

        if str(target_dest).lower() != "me":
            try:
                from modules.core import ensure_userbot_in_chat
                await ensure_userbot_in_chat(target_dest)
            except Exception as e_join:
                logger.debug(f"Userbot ensure join {target_dest} note: {e_join}")

        job.state = "WAITING_UPLOAD"
        media_icon = "🎵" if job.is_audio_only else "🎬"
        if job.status_msg:
            try:
                await job.status_msg.edit_text(
                    f"⏳ <b>[Job #{job.job_id}] Tải về máy chủ hoàn tất!</b>\n"
                    f"{media_icon} <b>{html.escape(final_title[:50])}</b>\n"
                    f"⏳ Đang xếp hàng đợi lượt upload lên {dest_title}...",
                    reply_markup=cancel_markup
                )
            except Exception:
                pass

        # Danh thuc dispatcher de tiep tuc tai job ke tiep vao SSD buffer
        QUEUE_NOTIFY_EVENT.set()

        # ---------------- GIAI ĐOẠN 2: UPLOAD TUẦN TỰ ----------------
        async with UPLOAD_LOCK:
            if is_cancelled():
                raise DownloadCancelledException()

            job.state = "UPLOADING"
            job.upload_started_at = time.time()
            try:
                db.update_persistent_job_state(job.job_id, "UPLOADING", file_paths=file_paths)
            except Exception:
                pass

            source_url = job.page_url or job.stream_info.get("referer") or job.stream_info.get("url")
            clean_title, hashtags = clean_and_tag_title(final_title, source_url, job.quality)

            # Bổ sung hashtag TMDB nếu có từ crawler_meta hoặc title
            tmdb_raw = job.crawler_meta.get("tmdb_id") or job.crawler_meta.get("tmdb")
            tmdb_id = None
            if isinstance(tmdb_raw, dict):
                tmdb_id = tmdb_raw.get("id")
            elif tmdb_raw:
                tmdb_id = str(tmdb_raw).strip()
            if not tmdb_id and job.page_title:
                m_tmdb = re.search(r'\btmdb[-_: ]?(\d+)\b', job.page_title, re.IGNORECASE)
                if m_tmdb:
                    tmdb_id = m_tmdb.group(1)
            if tmdb_id and str(tmdb_id).lower() not in ("none", "null", "0", ""):
                tmdb_tag = f"#tmdb_{tmdb_id}"
                if tmdb_tag not in hashtags:
                    hashtags = f"{hashtags} {tmdb_tag}".strip()

            # Bổ sung hashtag tùy chỉnh (từ MWPlayer hoặc /pull)
            custom_tags = (
                (job.stream_info.get("tags") if isinstance(job.stream_info, dict) else None)
                or (job.crawler_meta.get("tags") if isinstance(job.crawler_meta, dict) else None)
                or (job.stream_info.get("tag") if isinstance(job.stream_info, dict) else None)
            )
            if custom_tags:
                if isinstance(custom_tags, str):
                    tag_items = [t.strip() for t in re.split(r'[,;\s]+', custom_tags) if t.strip()]
                elif isinstance(custom_tags, (list, tuple, set)):
                    tag_items = [str(t).strip() for t in custom_tags if str(t).strip()]
                else:
                    tag_items = []
                for t in tag_items:
                    clean_tag = t if t.startswith("#") else f"#{t}"
                    clean_tag = re.sub(r'[^#\w]', '_', clean_tag)
                    if clean_tag not in hashtags:
                        hashtags = f"{hashtags} {clean_tag}".strip()

            if job.trim_start and job.trim_end:
                if job.total_parts > 1:
                    clean_title = f"{clean_title} [Đoạn {job.part_index}/{job.total_parts}]"
                hashtags = f"{hashtags} #CatDoan".strip()

            for idx, file_path in enumerate(file_paths, start=1):
                if is_cancelled():
                    raise DownloadCancelledException()

                part_suffix = f" (Part {idx}/{total_parts})" if total_parts > 1 else ""

                chosen_engine = db.get_uploader_engine()
                if str(target_dest).lower() == "me":
                    uploader = user
                    engine_name = "Userbot"
                elif chosen_engine == "user":
                    uploader = user
                    engine_name = "Userbot"
                else:
                    uploader = bot
                    engine_name = "Bot Engine"

                cur_size = os.path.getsize(file_path) if os.path.exists(file_path) else 0
                # Tự động bảo vệ: Nếu file > 2000MB mà đang chọn Bot, tự động switch sang Userbot (vì Bot Telegram chỉ tải tối đa 2GB)
                if uploader == bot and cur_size > 2000 * 1024 * 1024:
                    if user and getattr(user, "is_connected", False):
                        logger.warning(f"File {file_path} ({format_bytes(cur_size)}) vượt ngưỡng Bot (2GB). Tự động chuyển sang Userbot...")
                        uploader = user
                        engine_name = "Userbot"

                tracker = UploadTracker(
                    job.status_msg,
                    job_id=job.job_id,
                    cancel_check=is_cancelled,
                    dest_title=dest_title,
                    is_audio=job.is_audio_only,
                    engine_name=engine_name
                )

                if job.is_audio_only:
                    duration = int(get_media_duration(file_path) or 0)
                    caption_lines = [f"🎵 <b>{html.escape(clean_title)}</b>"]
                    if hashtags:
                        caption_lines.append(hashtags)
                    caption_lines.append(f"🔗 <code>{html.escape(source_url)}</code>{part_suffix}")
                    caption = "\n".join(caption_lines)
                    parsed_u = urlparse(source_url)
                    performer = parsed_u.netloc or "Audio"
                    audio_thumb = created_thumb if (created_thumb and os.path.exists(created_thumb)) else None

                    safe_filename = re.sub(r'[\\/*?:"<>|]', '_', clean_title).strip()
                    if part_suffix:
                        safe_filename = f"{safe_filename}{part_suffix}"
                    audio_filename = f"{safe_filename}.mp3"

                    upload_kwargs = {
                        "chat_id": target_dest,
                        "audio": file_path,
                        "caption": caption,
                        "title": clean_title[:60],
                        "performer": performer,
                        "duration": duration,
                        "thumb": audio_thumb,
                        "file_name": audio_filename,
                        "progress": tracker.callback
                    }
                    if target_thread_id is not None:
                        upload_kwargs["reply_to_message_id"] = target_thread_id

                    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
                        raise FileNotFoundError(f"File video không tồn tại trên đĩa hoặc rỗng trước khi upload: {file_path}")

                    cur_size = os.path.getsize(file_path)
                    upload_timeout = max(900, min(2700, int(cur_size / (500 * 1024)) + 300))

                    secondary_uploader = None
                    if str(target_dest).lower() != "me":
                        secondary_uploader = user if uploader == bot else bot

                    try:
                        await asyncio.wait_for(uploader.send_audio(**upload_kwargs), timeout=upload_timeout)
                    except asyncio.TimeoutError:
                        raise TimeoutError(f"Upload audio bị quá thời gian cho phép ({upload_timeout}s)")
                    except Exception as e:
                        fallback_done = False
                        if secondary_uploader is not None:
                            sec_name = "Userbot" if secondary_uploader == user else "Bot Engine"
                            logger.warning(f"{engine_name} upload audio thất bại: {e}. Thử fallback qua {sec_name}...")
                            try:
                                await asyncio.wait_for(secondary_uploader.send_audio(**upload_kwargs), timeout=upload_timeout)
                                fallback_done = True
                            except Exception as se:
                                if "reply_to_message_id" in upload_kwargs:
                                    upload_kwargs.pop("reply_to_message_id", None)
                                    await asyncio.wait_for(secondary_uploader.send_audio(**upload_kwargs), timeout=upload_timeout)
                                    fallback_done = True
                                else:
                                    raise se
                        if not fallback_done:
                            if "reply_to_message_id" in upload_kwargs:
                                logger.warning(f"Lỗi gửi audio vào topic #{target_thread_id}: {e}. Thử gửi trực tiếp vào nhóm...")
                                upload_kwargs.pop("reply_to_message_id", None)
                                try:
                                    await asyncio.wait_for(uploader.send_audio(**upload_kwargs), timeout=upload_timeout)
                                except asyncio.TimeoutError:
                                    raise TimeoutError(f"Upload audio bị quá thời gian cho phép ({upload_timeout}s)")
                            else:
                                raise
                else:
                    duration, width, height = get_video_metadata(file_path)
                    if not created_thumb:
                        created_thumb = generate_thumbnail(file_path, job.thumb_path, duration)
                    caption_lines = [f"🎬 <b>{html.escape(clean_title)}</b>"]
                    if hashtags:
                        caption_lines.append(hashtags)
                    caption_lines.append(f"🔗 <code>{html.escape(source_url)}</code>{part_suffix}")
                    caption = "\n".join(caption_lines)

                    safe_video_name = re.sub(r'[\\/*?:"<>|]', '_', clean_title).strip()
                    if part_suffix:
                        safe_video_name = f"{safe_video_name}{part_suffix}"
                    video_filename = f"{safe_video_name}.mp4"

                    upload_kwargs = {
                        "chat_id": target_dest,
                        "video": file_path,
                        "caption": caption,
                        "duration": duration,
                        "width": width,
                        "height": height,
                        "thumb": created_thumb,
                        "file_name": video_filename,
                        "supports_streaming": True,
                        "progress": tracker.callback
                    }
                    if target_thread_id is not None:
                        upload_kwargs["reply_to_message_id"] = target_thread_id

                    if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
                        raise FileNotFoundError(f"File video không tồn tại trên đĩa hoặc rỗng trước khi upload: {file_path}")

                    cur_size = os.path.getsize(file_path)
                    upload_timeout = max(900, min(2700, int(cur_size / (500 * 1024)) + 300))

                    secondary_uploader = None
                    if str(target_dest).lower() != "me":
                        secondary_uploader = user if uploader == bot else bot

                    try:
                        await asyncio.wait_for(uploader.send_video(**upload_kwargs), timeout=upload_timeout)
                    except asyncio.TimeoutError:
                        raise TimeoutError(f"Upload video bị quá thời gian cho phép ({upload_timeout}s)")
                    except Exception as e:
                        fallback_done = False
                        if secondary_uploader is not None:
                            sec_name = "Userbot" if secondary_uploader == user else "Bot Engine"
                            logger.warning(f"{engine_name} upload video thất bại: {e}. Thử fallback qua {sec_name}...")
                            try:
                                await asyncio.wait_for(secondary_uploader.send_video(**upload_kwargs), timeout=upload_timeout)
                                fallback_done = True
                            except Exception as se:
                                if "reply_to_message_id" in upload_kwargs:
                                    upload_kwargs.pop("reply_to_message_id", None)
                                    await asyncio.wait_for(secondary_uploader.send_video(**upload_kwargs), timeout=upload_timeout)
                                    fallback_done = True
                                else:
                                    raise se
                        if not fallback_done:
                            if "reply_to_message_id" in upload_kwargs:
                                logger.warning(f"Lỗi gửi video vào topic #{target_thread_id}: {e}. Thử gửi trực tiếp vào nhóm...")
                                upload_kwargs.pop("reply_to_message_id", None)
                                try:
                                    await asyncio.wait_for(uploader.send_video(**upload_kwargs), timeout=upload_timeout)
                                except asyncio.TimeoutError:
                                    raise TimeoutError(f"Upload video bị quá thời gian cho phép ({upload_timeout}s)")
                            else:
                                raise

            job.state = "COMPLETED"
            job.completed_at = time.time()
            total_bytes_downloaded = sum(os.path.getsize(fp) for fp in file_paths if os.path.exists(fp))
            try:
                db.record_download(job.chat_id, clean_title, total_bytes_downloaded)
                c_meta = getattr(job, "crawler_meta", {}) or {}
                s_url = source_url or ""
                s_hash = db.compute_stream_hash(s_url)
                item_id = c_meta.get("item_id") or (
                    db.compute_item_id(c_meta.get("source", ""), c_meta.get("slug", ""), c_meta.get("server_name", ""), c_meta.get("ep_name", ""))
                    if c_meta else f"url:{s_hash}"
                )
                db.record_downloaded_item(
                    item_id=item_id,
                    title=clean_title,
                    source=c_meta.get("source", ""),
                    slug=c_meta.get("slug", ""),
                    server_name=c_meta.get("server_name", ""),
                    ep_name=c_meta.get("ep_name", ""),
                    ep_slug=c_meta.get("ep_slug", ""),
                    stream_url=s_url,
                    stream_hash=s_hash,
                    file_size_bytes=total_bytes_downloaded,
                    target_dest=str(target_dest)
                )
            except Exception as e:
                logger.debug(f"Lỗi lưu vết tập phim tải: {e}")

            size_text = format_bytes(total_bytes_downloaded)

            total_time = max(0.0, job.completed_at - job.created_at)
            dl_time = max(0.0, (job.download_ended_at - job.download_started_at)) if (job.download_started_at and job.download_ended_at) else 0.0
            up_time = max(0.0, (job.completed_at - job.upload_started_at)) if job.upload_started_at else 0.0
            queue_wait = max(0.0, (job.download_started_at - job.created_at)) if (job.download_started_at and job.download_started_at > job.created_at) else 0.0

            time_parts = []
            if queue_wait >= 5:
                time_parts.append(f"Chờ: <code>{format_duration(queue_wait)}</code>")
            if dl_time > 0:
                time_parts.append(f"Tải: <code>{format_duration(dl_time)}</code>")
            if up_time > 0:
                time_parts.append(f"Upload: <code>{format_duration(up_time)}</code>")

            time_detail = f" ({' | '.join(time_parts)})" if time_parts else ""
            total_time_text = f"⏱ <b>Tổng thời gian:</b> <code>{format_duration(total_time)}</code>{time_detail}"

            media_icon = "🎵" if job.is_audio_only else "🎬"
            if job.status_msg:
                try:
                    await job.status_msg.edit_text(
                        f"🎉 <b>[Job #{job.job_id}] Đã lưu thành công vào {dest_title}!</b>\n"
                        f"{media_icon} <b>{html.escape(clean_title)}</b>\n"
                        f"🏷 {hashtags}\n"
                        f"📦 Dung lượng: <code>{size_text}</code> | <code>{len(file_paths)} file</code>\n"
                        f"{total_time_text}\n"
                        f"🔗 Nguồn: <code>{html.escape(source_url)}</code>\n\n"
                        f"🗑 <i>Thông báo này sẽ tự động xóa sau 30 giây để tránh trôi tin nhắn.</i>",
                        reply_markup=None
                    )
                    asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=30))
                except Exception:
                    pass

    except (asyncio.CancelledError, DownloadCancelledException):
        if not job.is_cancelled():
            # Process bị dừng (Ctrl+C / Restart), KHÔNG xóa file và KHÔNG xóa DB để tự động resume khi bật lại!
            return
        job.state = "CANCELLED"
        elapsed = time.time() - job.created_at
        if job.status_msg:
            try:
                await job.status_msg.edit_text(
                    f"🛑 <b>[Job #{job.job_id}] Đã bị hủy bỏ thành công.</b>\n"
                    f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                    f"⏱ Đã chạy: <code>{format_duration(elapsed)}</code>\n\n"
                    f"🗑 <i>Thông báo này sẽ tự động xóa sau 15 giây.</i>",
                    reply_markup=None
                )
                asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=15))
            except Exception:
                pass

    except Exception as e:
        job.state = "ERROR"
        import traceback
        full_tb = traceback.format_exc()
        print(f"Pipeline error for job #{job.job_id}:\n{full_tb}", flush=True)

        lines = [line.strip() for line in full_tb.splitlines() if line.strip()]
        clean_lines = [l for l in lines if not l.startswith("^")]
        error_detail = clean_lines[-1] if clean_lines else repr(e)
        clean_err = html.escape(re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', error_detail))

        if job.status_msg:
            try:
                await job.status_msg.edit_text(
                    f"❌ <b>[Job #{job.job_id}] Gặp sự cố:</b>\n<code>{clean_err[:350]}</code>\n"
                    f"👉 Bạn có thể thử lại hoặc chọn luồng khác.\n\n"
                    f"🗑 <i>Thông báo lỗi này sẽ tự động xóa sau 60 giây.</i>",
                    reply_markup=None
                )
                asyncio.create_task(auto_delete_message(job.status_msg, delay_seconds=60))
            except Exception:
                pass

    finally:
        is_finished_or_aborted = job.is_cancelled() or (job.state in ("COMPLETED", "CANCELLED", "ERROR"))
        if is_finished_or_aborted:
            try:
                db.remove_persistent_job(job.job_id)
            except Exception:
                pass

            for f in job.file_paths:
                if os.path.exists(f):
                    try:
                        os.remove(f)
                    except Exception:
                        pass

            if os.path.exists(job.thumb_path):
                try:
                    os.remove(job.thumb_path)
                except Exception:
                    pass

            pattern = os.path.join(config.DOWNLOAD_DIR, f"{job.file_prefix}*")
            for temp_f in glob.glob(pattern):
                try:
                    os.remove(temp_f)
                except Exception:
                    pass

            ACTIVE_JOBS.pop(job.job_id, None)
            ALL_JOBS.pop(job.job_id, None)
            QUEUE_NOTIFY_EVENT.set()


async def queue_worker_loop():
    """Dispatcher điều phối tải phim: hỗ trợ linh hoạt cả Chế độ Tuần tự (1 job) và Song song (2 jobs)"""
    while True:
        try:
            max_concurrent = get_max_concurrent_downloads()
            active_downloading = [
                j for j in ACTIVE_JOBS.values()
                if j.state == "DOWNLOADING" and not j.is_cancelled()
            ]
            pending_uploads = [
                j for j in ACTIVE_JOBS.values()
                if j.state in ("WAITING_UPLOAD", "UPLOADING") and not j.is_cancelled()
            ]

            queued_jobs = [
                j for j in ALL_JOBS.values()
                if j.state == "QUEUED" and not j.is_cancelled() and j.job_id not in ACTIVE_JOBS
            ]
            queued_jobs.sort(key=lambda x: getattr(x, "created_at", 0))

            # Cho phep dem truoc toi da 5 job tren SSD cho upload
            MAX_PENDING_BUFFER = 5
            total, used, free = shutil.disk_usage(config.DOWNLOAD_DIR)
            free_gb = free / (1024 ** 3)

            # Phanh an toan: Neu dia trong < 4GB hoac buffer da day (5 job), doi upload xong de don dia
            if (len(pending_uploads) >= MAX_PENDING_BUFFER or free_gb < MIN_FREE_DISK_GB) and len(active_downloading) >= 1:
                await asyncio.sleep(2)
                continue

            if len(active_downloading) < max_concurrent and len(pending_uploads) < MAX_PENDING_BUFFER and free_gb >= MIN_FREE_DISK_GB and queued_jobs:
                job = queued_jobs[0]
                if job.is_cancelled():
                    job.state = "CANCELLED"
                    ALL_JOBS.pop(job.job_id, None)
                    continue

                ACTIVE_JOBS[job.job_id] = job
                job.state = "DOWNLOADING"
                job.download_started_at = time.time()
                cancel_markup = get_job_cancel_markup(job.job_id)
                slot_num = len(active_downloading) + 1
                mode_tag = f"song song (Slot {slot_num}/{max_concurrent})" if max_concurrent > 1 else "tuần tự (1 job/lần)"

                start_text = (
                    f"🚀 <b>[Job #{job.job_id}] Bắt đầu tải {mode_tag}!</b>\n"
                    f"🎬 <b>{html.escape(job.page_title[:50])}</b>\n"
                    f"⏳ Đang kết nối server và lấy dữ liệu...\n"
                    f"👉 Bấm nút bên dưới để hủy ngay tác vụ này."
                )

                if not job.status_msg and job.chat_id:
                    try:
                        job.status_msg = await bot.send_message(
                            job.chat_id,
                            start_text,
                            reply_markup=cancel_markup
                        )
                    except errors.FloodWait as fw:
                        await asyncio.sleep(fw.value + 1)
                        try:
                            job.status_msg = await bot.send_message(
                                job.chat_id,
                                start_text,
                                reply_markup=cancel_markup
                            )
                        except Exception:
                            pass
                    except Exception:
                        pass
                elif job.status_msg:
                    try:
                        await job.status_msg.edit_text(
                            start_text,
                            reply_markup=cancel_markup
                        )
                    except errors.FloodWait as fw:
                        await asyncio.sleep(fw.value + 1)
                        try:
                            await job.status_msg.edit_text(
                                start_text,
                                reply_markup=cancel_markup
                            )
                        except Exception:
                            pass
                    except Exception:
                        pass

                try:
                    db.update_persistent_job_state(
                        job.job_id,
                        "DOWNLOADING",
                        status_msg_id=job.status_msg.id if job.status_msg else None
                    )
                except Exception:
                    pass
                job_task = asyncio.create_task(run_pipeline_job(job))
                job.async_task = job_task
            else:
                try:
                    await asyncio.wait_for(QUEUE_NOTIFY_EVENT.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                finally:
                    QUEUE_NOTIFY_EVENT.clear()
        except Exception as e:
            print(f"Queue dispatcher error: {e}", flush=True)
            await asyncio.sleep(1)


async def resume_persistent_jobs() -> dict:
    """Tự động khôi phục các tác vụ tải/upload đang dở dang từ phiên trước khi khởi động lại bot"""
    global JOB_COUNTER
    saved_rows = db.get_all_persistent_jobs()
    if not saved_rows:
        return {"total": 0, "ready_upload": 0, "queued": 0}

    ready_upload_count = 0
    queued_count = 0

    for row in saved_rows:
        jid = int(row["job_id"])
        if jid > JOB_COUNTER:
            JOB_COUNTER = jid

        pl = row.get("payload") or {}
        stream_info = pl.get("stream_info") or {}
        if not stream_info.get("url"):
            db.remove_persistent_job(jid)
            continue

        # Kiểm tra xem tập phim này thực tế đã hoàn tất trong downloaded_items chưa
        c_meta = pl.get("crawler_meta") or {}
        if c_meta and db.is_item_downloaded(
            item_id=c_meta.get("item_id", ""),
            stream_url=stream_info.get("url", ""),
            slug=c_meta.get("slug", ""),
            ep_name=c_meta.get("ep_name", ""),
            title=pl.get("page_title", "")
        ):
            db.remove_persistent_job(jid)
            continue

        chat_id = int(row["chat_id"])
        msg_id = row.get("status_msg_id")
        status_msg = None
        if msg_id:
            try:
                fetched = await bot.get_messages(chat_id, int(msg_id))
                if fetched and not getattr(fetched, "empty", False):
                    status_msg = fetched
            except Exception:
                status_msg = None

        file_prefix = row.get("file_prefix")
        saved_fps = row.get("file_paths") or []
        valid_fps = [fp for fp in saved_fps if fp and os.path.exists(fp) and os.path.getsize(fp) > 0]

        # Nếu chưa lưu file_paths trong DB nhưng trên đĩa đã có file .mp4 hoàn chỉnh (không có .part đi kèm)
        if not valid_fps and file_prefix:
            part_matches = glob.glob(os.path.join(config.DOWNLOAD_DIR, f"{file_prefix}*.part*"))
            if not part_matches:
                mp4_matches = [
                    p for p in glob.glob(os.path.join(config.DOWNLOAD_DIR, f"{file_prefix}*.mp4"))
                    if not p.endswith("_stream.mp4") and os.path.getsize(p) > 1024 * 1024
                ]
                if mp4_matches:
                    valid_fps = sorted(mp4_matches)

        job = DownloadJob(
            job_id=jid,
            chat_id=chat_id,
            status_msg=status_msg,
            stream_info=stream_info,
            quality=pl.get("quality"),
            page_title=pl.get("page_title"),
            page_url=pl.get("page_url"),
            thumb_url=pl.get("thumb_url"),
            is_audio_only=bool(pl.get("is_audio_only", False)),
            trim_start=pl.get("trim_start"),
            trim_end=pl.get("trim_end"),
            part_index=int(pl.get("part_index", 1)),
            total_parts=int(pl.get("total_parts", 1)),
            crawler_meta=c_meta,
            file_prefix=file_prefix,
            file_paths=valid_fps,
            created_at=float(row.get("created_at") or time.time()),
        )

        ALL_JOBS[jid] = job
        if valid_fps:
            # File đã tải xong từ trước -> Chuyển thẳng sang WAITING_UPLOAD và chạy phần Upload ngay!
            job.state = "WAITING_UPLOAD"
            job.download_started_at = job.created_at
            job.download_ended_at = time.time()
            ACTIVE_JOBS[jid] = job
            job.async_task = asyncio.create_task(run_pipeline_job(job))
            ready_upload_count += 1
        else:
            # Đưa vào hàng đợi để tải tiếp (yt-dlp sẽ tự resume file .part nếu có)
            job.state = "QUEUED"
            queued_count += 1

    QUEUE_NOTIFY_EVENT.set()
    return {
        "total": ready_upload_count + queued_count,
        "ready_upload": ready_upload_count,
        "queued": queued_count,
    }
