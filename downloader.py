import os
import re
import time
import json
import glob
import shutil
import logging
import subprocess
import urllib.request
import requests
from urllib.parse import urlparse, urljoin
import http.server
import threading
import yt_dlp
try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    HAS_YTDLP_IMPERSONATE = True
except Exception:
    HAS_YTDLP_IMPERSONATE = False
import config

logger = logging.getLogger("MovieBot.Downloader")


def make_manifest_absolute(content: str, base_url: str) -> str:
    """
    Chuyển đổi toàn bộ relative URI (segment .ts, sub-playlist .m3u8, key URI, map URI)
    trong nội dung file HLS manifest thành Absolute URL (https://...) dựa vào base_url.
    Đảm bảo khi serve manifest qua local loopback server, yt-dlp sẽ request trực tiếp lên CDN gốc.
    """
    def replace_uri(match):
        rel = match.group(1)
        return f'URI="{urljoin(base_url, rel)}"'

    lines = content.splitlines()
    out = []
    for line in lines:
        sline = line.strip()
        if not sline:
            out.append(line)
        elif sline.startswith('#'):
            if 'URI="' in line:
                out.append(re.sub(r'URI="([^"]+)"', replace_uri, line))
            else:
                out.append(line)
        else:
            out.append(urljoin(base_url, sline))
    return '\n'.join(out)


class EphemeralManifestHandler(http.server.BaseHTTPRequestHandler):
    """Handler phục vụ file HLS playlist con qua local loopback HTTP cho yt-dlp"""
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
        self.send_header('Content-Length', str(len(self.server.manifest_bytes)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(self.server.manifest_bytes)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
        self.send_header('Content-Length', str(len(self.server.manifest_bytes)))
        self.send_header('Connection', 'close')
        self.end_headers()

    def log_message(self, format, *args):
        pass  # Không ghi log ra stdout để giữ console sạch sẽ


class EphemeralManifestServer(http.server.HTTPServer):
    """Máy chủ HTTP tạm thời chỉ lắng nghe trên 127.0.0.1 với port ngẫu nhiên (port 0)"""
    def __init__(self, manifest_bytes: bytes):
        super().__init__(("127.0.0.1", 0), EphemeralManifestHandler)
        self.manifest_bytes = manifest_bytes


class DownloadCancelledException(Exception):
    """Exception ném ra khi người dùng chủ động bấm dừng"""
    pass


from modules.utils import (
    make_progress_bar,
    format_time,
    format_duration,
    format_bytes,
    parse_time_to_seconds,
)



def get_media_duration(file_path: str) -> float:
    """Lấy thời lượng video bằng FFprobe với cơ chế fallback đa tầng chuẩn xác"""
    if not file_path or not os.path.exists(file_path):
        return 0.0

    # 1. Kiểm tra format duration
    try:
        cmd = [
            config.FFPROBE_PATH, "-v", "error", "-show_entries",
            "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
            file_path
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        raw_val = result.stdout.strip()
        if raw_val and raw_val != "N/A":
            dur = float(raw_val)
            if dur > 0:
                return dur
    except Exception:
        pass

    # 2. Kiểm tra stream duration (cho video HLS/fMP4 không có format header)
    try:
        cmd2 = [
            config.FFPROBE_PATH, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration", "-of", "default=noprint_wrappers=1:nokey=1",
            file_path
        ]
        result2 = subprocess.run(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
        raw_val2 = result2.stdout.strip()
        if raw_val2 and raw_val2 != "N/A":
            dur2 = float(raw_val2)
            if dur2 > 0:
                return dur2
    except Exception:
        pass

    # 3. Fallback qua get_video_metadata
    try:
        dur3, _, _ = get_video_metadata(file_path)
        if dur3 > 0:
            return float(dur3)
    except Exception:
        pass

    return 0.0


def get_video_metadata(file_path: str) -> tuple:
    """
    Trích xuất (duration, width, height) từ video bằng ffprobe.
    Giúp video gửi lên Telegram hiển thị đúng tỷ lệ và player preview chuẩn xác.
    """
    cmd = [
        config.FFPROBE_PATH, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,duration:format=duration",
        "-of", "json",
        file_path
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        data = json.loads(res.stdout)
        stream = data.get("streams", [{}])[0] if data.get("streams") else {}
        fmt = data.get("format", {})
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        dur = float(stream.get("duration") or fmt.get("duration") or 0.0)
        return int(dur), width, height
    except Exception:
        return 0, 0, 0


def generate_thumbnail(video_path: str, output_thumb: str, duration: int = 0) -> str:
    """
    Tự động chụp một khung hình ở giây thứ 5 (hoặc 10% thời lượng) làm ảnh thumbnail
    cho video trước khi upload lên Telegram.
    """
    seek = min(5, max(1, duration // 10)) if duration > 0 else 1
    cmd = [
        config.FFMPEG_PATH, "-y",
        "-ss", str(seek),
        "-i", video_path,
        "-vframes", "1",
        "-q:v", "2",
        output_thumb
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(output_thumb) and os.path.getsize(output_thumb) > 0:
            return output_thumb
    except Exception:
        pass
    return None


def download_remote_poster(thumbnail_url: str, output_thumb: str) -> str:
    """
    Tải poster chất lượng cao từ trang web/yt-dlp và chuẩn hóa thành ảnh JPEG max 320x320 làm thumbnail.
    """
    if not thumbnail_url or not thumbnail_url.startswith("http"):
        return None
    temp_img = f"{output_thumb}_raw.img"
    try:
        req = urllib.request.Request(
            thumbnail_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                "Referer": thumbnail_url
            }
        )
        with urllib.request.urlopen(req, timeout=10) as resp, open(temp_img, "wb") as f:
            f.write(resp.read())

        if os.path.exists(temp_img) and os.path.getsize(temp_img) > 0:
            cmd = [
                config.FFMPEG_PATH, "-y",
                "-i", temp_img,
                "-vf", "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
                "-q:v", "2",
                output_thumb
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if os.path.exists(output_thumb) and os.path.getsize(output_thumb) > 0:
                return output_thumb
    except Exception:
        pass
    finally:
        if os.path.exists(temp_img):
            try:
                os.remove(temp_img)
            except Exception:
                pass
    return None


def clean_and_tag_title(raw_title: str, source_url: str = "", quality: str = None) -> tuple:
    """
    1. Làm sạch các từ rác quảng cáo trong tiêu đề
    2. Trích xuất mã phim / keyword chính
    3. Tạo danh sách các #hashtag chuẩn để tìm kiếm trong Telegram
    Trả về (clean_title, hashtags_string)
    """
    if not raw_title:
        raw_title = "Video"
    title = raw_title.strip()

    # 1. Trích xuất mã phim phổ biến (FC2-PPV-123456, SSIS-123, IPX-456, MIDE-789, v.v.)
    code_match = re.search(r'\b([A-Za-z0-9]+-[A-Za-z0-9]+-\d+|[A-Za-z]{2,6}-\d{2,6}|FC2[-_]PPV[-_]\d+)\b', title, re.IGNORECASE)
    code = code_match.group(1).upper().replace('_', '-') if code_match else ''

    # 2. Xóa các từ ngữ quảng cáo / rác thường gặp
    junk_patterns = [
        r'\[.*?MOMO.*?\]', r'\[.*?Phép màu.*?\]', r'\[.*?Vietsub.*?\]', r'\[.*?Thuyết minh.*?\]',
        r'\[.*?Bản đẹp.*?\]', r'\[.*?Full HD.*?\]', r'\[.*?HD.*?\]',
        r'Bạn chỉ có thể xem tại đây!?', r'Đã bao gồm quà tặng phiên bản giới hạn!?', r'Đã bao gồm quà tặng!?',
        r'Hết hàng là hết\.?', r'Không có kế hoạch bán lại\.?', r'~Chúng tôi sẽ không phản bội bạn!?',
        r'Xem phim HD online\.?', r'3 video được phát hành cùng lúc!?',
        r'\s*\|\s*MissAV', r'\s*\|\s*TikTok', r'\s*\|\s*YouTube', r'\s*-\s*YouTube'
    ]
    for pat in junk_patterns:
        title = re.sub(pat, ' ', title, flags=re.IGNORECASE)

    title = re.sub(r'[\r\n\t]+', ' ', title)
    title = re.sub(r'\s{2,}', ' ', title).strip(' ~-!.,:;')

    if code:
        rest_title = re.sub(re.escape(code), '', title, flags=re.IGNORECASE).strip(' ~-!.,:;')
        if rest_title:
            if len(rest_title) > 60:
                rest_title = rest_title[:57] + '...'
            final_title = f"{code} - {rest_title}"
        else:
            final_title = code
    else:
        final_title = title[:80] if len(title) > 80 else title

    # 3. Tạo Hashtags
    tags = []
    if code:
        tags.append(f"#{code.replace('-', '_')}")
        if 'FC2' in code:
            tags.append('#FC2')

    parsed = urlparse(source_url) if source_url else None
    domain = parsed.netloc.lower() if parsed and parsed.netloc else ''
    if 'missav' in domain:
        tags.append('#MissAV')
    elif 'tiktok' in domain:
        tags.append('#TikTok')
    elif 'youtube' in domain or 'youtu.be' in domain:
        tags.append('#YouTube')
    elif 'facebook' in domain or 'fb.watch' in domain:
        tags.append('#Facebook')
    elif 'twitter' in domain or 'x.com' in domain:
        tags.append('#Twitter')
    elif domain:
        parts = domain.split('.')
        main_dom = parts[-2].capitalize() if len(parts) >= 2 else domain.capitalize()
        tags.append(f"#{main_dom}")

    if quality:
        if str(quality).lower() == "mp3":
            tags.append("#MP3")
        else:
            tags.append(f"#p{quality.lower().replace('p', '')}")

    # 4. Trích xuất mã TMDB nếu có trong tiêu đề hoặc URL nguồn
    tmdb_match = re.search(r'\btmdb[-_: ]?(\d+)\b', raw_title, re.IGNORECASE)
    if not tmdb_match and source_url:
        tmdb_match = re.search(r'\btmdb[-_: ]?(\d+)\b', source_url, re.IGNORECASE)
    if tmdb_match:
        tmdb_id_val = tmdb_match.group(1)
        if tmdb_id_val and tmdb_id_val != "0":
            tags.append(f"#tmdb_{tmdb_id_val}")

    hashtags_str = ' '.join(dict.fromkeys(tags))
    return final_title, hashtags_str


def trim_video(file_path: str, start_time: str, end_time: str) -> str:
    """
    Cắt đoạn video bằng FFmpeg stream copy (-c copy) cực nhanh không tốn CPU.
    """
    if not file_path or not os.path.exists(file_path):
        return file_path
    base_dir = os.path.dirname(file_path)
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    out_trimmed = os.path.join(base_dir, f"{base_name}_trimmed.mp4")

    s_sec = parse_time_to_seconds(start_time)
    e_sec = parse_time_to_seconds(end_time)

    cmd = [config.FFMPEG_PATH, "-y"]
    if s_sec is not None:
        cmd.extend(["-ss", str(s_sec)])
    else:
        cmd.extend(["-ss", str(start_time)])

    cmd.extend(["-i", file_path])

    if s_sec is not None and e_sec is not None and e_sec > s_sec:
        cmd.extend(["-t", str(e_sec - s_sec)])
    elif end_time:
        cmd.extend(["-to", str(end_time)])

    cmd.extend([
        "-c", "copy",
        "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart",
        out_trimmed
    ])
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if res.returncode == 0 and os.path.exists(out_trimmed) and os.path.getsize(out_trimmed) > 0:
            try:
                os.remove(file_path)
            except Exception:
                pass
            return out_trimmed
    except Exception:
        pass
    return file_path



def convert_to_mp3(file_path: str, title: str = None, artist: str = None) -> str:
    """
    Trích xuất hoặc chuyển đổi file media sang MP3 192k với ID3 tags chuẩn.
    """
    if not file_path or not os.path.exists(file_path):
        return file_path
    base_dir = os.path.dirname(file_path)
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    out_mp3 = os.path.join(base_dir, f"{base_name}_audio.mp3" if file_path.lower().endswith(".mp3") else f"{base_name}.mp3")

    cmd = [
        config.FFMPEG_PATH, "-y",
        "-i", file_path,
        "-vn",
        "-acodec", "libmp3lame",
        "-ab", "192k",
        "-ar", "44100"
    ]
    if title:
        cmd.extend(["-metadata", f"title={title}"])
    if artist:
        cmd.extend(["-metadata", f"artist={artist}"])
    cmd.append(out_mp3)
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if res.returncode == 0 and os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 0:
            final_mp3 = os.path.join(base_dir, f"{base_name}.mp3")
            if out_mp3 != file_path:
                try:
                    os.remove(file_path)
                except Exception:
                    pass
            if out_mp3 != final_mp3:
                try:
                    os.replace(out_mp3, final_mp3)
                    return final_mp3
                except Exception:
                    pass
            return out_mp3
    except Exception:
        pass
    return file_path



def get_video_codec(file_path: str) -> str:
    """Lấy tên video codec bằng ffprobe (h264, vp9, av1, ...)."""
    cmd = [
        config.FFPROBE_PATH, "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        return res.stdout.strip().lower()
    except Exception:
        return ""


def ensure_streamable_mp4(file_path: str, progress_callback=None) -> str:
    """
    Đảm bảo file xuất ra luôn là container MP4 với chuẩn video H.264, audio AAC
    và moov atom đặt ở đầu file (-movflags +faststart) để Telegram có thể phát trực tiếp (stream).
    """
    if not file_path or not os.path.exists(file_path):
        return file_path

    ext = os.path.splitext(file_path)[1].lower()
    codec = get_video_codec(file_path)
    base_dir = os.path.dirname(file_path)
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    target_mp4 = os.path.join(base_dir, f"{base_name}_stream.mp4")

    # Nếu đã là file .mp4 và codec là h264/avc1:
    if ext == ".mp4" and codec in ["h264", "avc1"]:
        # Chạy kiểm tra/áp dụng faststart nhanh bằng ffmpeg copy
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", file_path,
            "-c", "copy",
            "-movflags", "+faststart",
            target_mp4
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
            if res.returncode == 0 and os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 0:
                try:
                    os.replace(target_mp4, file_path)
                    return file_path
                except Exception:
                    try:
                        os.remove(file_path)
                        os.rename(target_mp4, file_path)
                        return file_path
                    except Exception:
                        return target_mp4
        except Exception:
            pass
        return file_path

    # Nếu file là WebM, MKV hoặc codec không phải H.264
    if progress_callback:
        progress_callback(
            "🔄 <b>Đang tối ưu chuẩn MP4 (H.264/AAC)...</b>\n"
            "⏳ Đang xử lý để video có thể xem phát trực tiếp (Stream) trên Telegram."
        )

    # Nếu codec video đã là H.264 (ví dụ trong file mkv hoặc ts), chỉ copy video và chuyển audio sang aac
    if codec in ["h264", "avc1"]:
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", file_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-movflags", "+faststart",
            target_mp4
        ]
    else:
        # Nếu codec là vp9 / av1 / mpeg2... cần transcode sang h264 với preset veryfast
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", file_path,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            target_mp4
        ]

    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
        if res.returncode == 0 and os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 0:
            try:
                os.replace(target_mp4, file_path)
                return file_path
            except Exception:
                try:
                    os.remove(file_path)
                    os.rename(target_mp4, file_path)
                    return file_path
                except Exception:
                    return target_mp4
    except Exception:
        pass

    return file_path


def resolve_vsmov_sub_url(stream_url: str, referer_url: str = "") -> str:
    """
    Trích xuất link phụ đề (.vtt) từ trang embed của VSMov nếu có luồng liên kết
    """
    embed_url = ""
    if stream_url:
        if "streamvsmov.com/video/" in stream_url:
            embed_url = stream_url.split("?")[0]
        elif "streamvsmov.com/stream/" in stream_url:
            embed_url = stream_url.split("?")[0].replace("/stream/", "/video/").split("/master")[0]

    if not embed_url and referer_url and "vsmov" in referer_url:
        if "streamvsmov.com/video/" in referer_url:
            embed_url = referer_url.split("?")[0]

    if not embed_url:
        return ""

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://vsmov.com/"
        }
        req = urllib.request.Request(embed_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read().decode('utf-8', errors='ignore')

        sub_match = re.search(r'subtitles\s*:\s*(\[[^\]]*\])', html)
        if sub_match:
            raw_subs = json.loads(sub_match.group(1))
            subtitles = []
            for s in raw_subs:
                s_url = s.get("url", "")
                if s_url:
                    subtitles.append({
                        "name": s.get("name", ""),
                        "url": urljoin(embed_url, s_url),
                        "code": s.get("code", "")
                    })
            for s in subtitles:
                c = s.get("code", "").lower()
                n = s.get("name", "").lower()
                if c in ("vie", "vi", "vn") or "việt" in n or "viet" in n:
                    return s["url"]
            if subtitles:
                return subtitles[0]["url"]
    except Exception as e:
        logger.debug(f"[VSMov] Không giải mã được sub từ embed ({e})")

    return ""


def mux_subtitle_to_mp4(file_path: str, sub_url: str, referer_url: str = "https://vsmov.com/",
                        progress_callback=None) -> str:
    """
    Tải file phụ đề (.vtt) và nhúng trực tiếp (mux) vào container MP4 bằng FFmpeg (-c copy -c:s mov_text).
    Giúp video xem trên Telegram và TMPlayer có sẵn track phụ đề tiếng Việt chuẩn softsub.
    """
    if not file_path or not os.path.exists(file_path) or not sub_url:
        return file_path

    ext = os.path.splitext(file_path)[1].lower()
    if ext != ".mp4":
        return file_path

    base_dir = os.path.dirname(file_path)
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    sub_path = os.path.join(base_dir, f"{base_name}_sub.vtt")
    output_mp4 = os.path.join(base_dir, f"{base_name}_muxed.mp4")

    # 1. Tải file phụ đề .vtt
    try:
        if progress_callback:
            progress_callback("💬 <b>Đang tải phụ đề tiếng Việt (.vtt)...</b>")

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": referer_url or "https://vsmov.com/"
        }
        req = urllib.request.Request(sub_url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            content = resp.read()

        if not content or len(content) < 10:
            logger.warning(f"[MuxSubtitle] Nội dung phụ đề rỗng hoặc quá ngắn từ {sub_url}")
            return file_path

        with open(sub_path, "wb") as f:
            f.write(content)
    except Exception as e:
        logger.warning(f"[MuxSubtitle] Không tải được file phụ đề từ {sub_url}: {e}")
        if os.path.exists(sub_path):
            try:
                os.remove(sub_path)
            except Exception:
                pass
        return file_path

    # 2. Ghép phụ đề vào MP4 bằng FFmpeg (-c:v copy -c:a copy -c:s mov_text)
    try:
        if progress_callback:
            progress_callback("🎬 <b>Đang tích hợp phụ đề tiếng Việt vào video (FFmpeg Mux)...</b>")

        cmd = [
            config.FFMPEG_PATH, "-y",
            "-i", file_path,
            "-i", sub_path,
            "-map", "0:v",
            "-map", "0:a?",
            "-map", "1:s:0",
            "-c:v", "copy",
            "-c:a", "copy",
            "-c:s", "mov_text",
            "-metadata:s:s:0", "language=vie",
            "-metadata:s:s:0", "title=Tiếng Việt",
            "-disposition:s:0", "default",
            "-movflags", "+faststart",
            output_mp4
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
        if res.returncode == 0 and os.path.exists(output_mp4) and os.path.getsize(output_mp4) > 1024:
            try:
                os.replace(output_mp4, file_path)
            except Exception:
                try:
                    os.remove(file_path)
                    os.rename(output_mp4, file_path)
                except Exception:
                    file_path = output_mp4
            logger.info(f"[MuxSubtitle] Nhúng phụ đề tiếng Việt thành công vào {file_path}")
        else:
            stderr = res.stderr.decode('utf-8', errors='ignore') if res.stderr else ""
            logger.warning(f"[MuxSubtitle] FFmpeg mux thất bại (code {res.returncode}): {stderr[:200]}")
    except Exception as e:
        logger.warning(f"[MuxSubtitle] Lỗi trong quá trình mux phụ đề: {e}")
    finally:
        if os.path.exists(sub_path):
            try:
                os.remove(sub_path)
            except Exception:
                pass
        if os.path.exists(output_mp4) and output_mp4 != file_path:
            try:
                os.remove(output_mp4)
            except Exception:
                pass

    return file_path


def split_video_into_parts(file_path: str, output_dir: str = config.DOWNLOAD_DIR) -> list:
    """
    Chia nhỏ video nếu vượt quá 1.95GB (giới hạn an toàn Telegram).
    Sử dụng FFmpeg segment muxer chuẩn xác, chia theo keyframe và faststart để mọi part đều stream mượt.
    """
    if not file_path or not os.path.exists(file_path):
        return [file_path] if file_path else []

    file_size = os.path.getsize(file_path)
    if file_size <= config.MAX_SAFE_BYTES:
        return [file_path]

    total_duration = get_media_duration(file_path)
    target_part_bytes = config.MAX_SAFE_BYTES  # ~1.90 GB

    num_parts = max(2, int(file_size // target_part_bytes) + 1)
    if total_duration > 0:
        segment_duration = max(30, int(total_duration / num_parts))
    else:
        # Ước lượng dựa trên kích thước file nếu không đo được thời lượng
        segment_duration = 1800  # 30 phút mỗi phân đoạn

    base_name = os.path.splitext(os.path.basename(file_path))[0]
    out_pattern = os.path.join(output_dir, f"{base_name}_Part%02d.mp4")

    # Dọn dẹp các part cũ nếu có từ lần chạy trước
    old_parts = glob.glob(os.path.join(output_dir, f"{base_name}_Part*.mp4"))
    for op in old_parts:
        try:
            os.remove(op)
        except Exception:
            pass

    cmd = [
        config.FFMPEG_PATH, "-y",
        "-i", file_path,
        "-c", "copy",
        "-map", "0",
        "-f", "segment",
        "-segment_time", str(segment_duration),
        "-reset_timestamps", "1",
        "-movflags", "+faststart",
        out_pattern
    ]

    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600)
        created_parts = sorted(glob.glob(os.path.join(output_dir, f"{base_name}_Part*.mp4")))
        valid_parts = [p for p in created_parts if os.path.exists(p) and os.path.getsize(p) > 1024]

        if valid_parts and len(valid_parts) > 1:
            return valid_parts
    except Exception:
        pass

    # Fallback 2: Nếu segment muxer với -c copy không chia được, thử cắt từng phân đoạn
    try:
        part_files = []
        seg_dur = total_duration / num_parts if total_duration > 0 else 1800
        for i in range(num_parts):
            start_t = i * seg_dur
            p_name = os.path.join(output_dir, f"{base_name}_Part{i+1}.mp4")
            c = [
                config.FFMPEG_PATH, "-y",
                "-ss", str(start_t),
                "-i", file_path,
                "-t", str(seg_dur),
                "-c", "copy",
                "-movflags", "+faststart",
                p_name
            ]
            subprocess.run(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            if os.path.exists(p_name) and os.path.getsize(p_name) > 1024:
                part_files.append(p_name)
        if len(part_files) > 1:
            return part_files
    except Exception:
        pass

    return [file_path]


def prepare_trimmed_hls_playlist(stream_url: str, headers: dict, start_sec: float, end_sec: float,
                                 download_dir: str, output_name: str, quality: str = None) -> tuple:
    """
    Tạo playlist HLS con (.m3u8) cục bộ chỉ chứa các segment .ts trong khoảng thời gian cần cắt.
    Giúp yt-dlp tải siêu tốc bằng HlsFD (12 luồng song song) CHỈ các phân đoạn cần thiết,
    tiết kiệm 85-98% băng thông và thời gian so với việc tải cả video dài rồi mới cắt.
    Trả về (trimmed_m3u8_path, offset_start_sec, offset_end_sec) hoặc (None, None, None).
    """
    if not stream_url or start_sec is None or end_sec is None or end_sec <= start_sec:
        return None, None, None

    req_headers = dict(headers)
    if 'User-Agent' not in req_headers:
        req_headers['User-Agent'] = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'

    def fetch_text(url: str) -> str:
        resp = requests.get(url, headers=req_headers, timeout=15)
        resp.raise_for_status()
        return resp.text

    try:
        content = fetch_text(stream_url)
        current_url = stream_url

        # 1. Nếu là Master Playlist (chứa các sub-stream #EXT-X-STREAM-INF)
        if "#EXT-X-STREAM-INF:" in content:
            lines = content.splitlines()
            best_sub_url = None
            max_bw = -1
            target_h = int(quality.lower().replace('p', '')) if (quality and quality.lower().replace('p', '').isdigit()) else None

            for i, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF:"):
                    bw_m = re.search(r"BANDWIDTH=(\d+)", line)
                    bw = int(bw_m.group(1)) if bw_m else 0
                    res_m = re.search(r"RESOLUTION=\d+x(\d+)", line)
                    h = int(res_m.group(1)) if res_m else 0

                    next_idx = i + 1
                    while next_idx < len(lines) and (not lines[next_idx].strip() or lines[next_idx].startswith("#")):
                        next_idx += 1
                    if next_idx < len(lines):
                        candidate_url = lines[next_idx].strip()
                        if target_h and h == target_h:
                            best_sub_url = candidate_url
                            break
                        if bw > max_bw:
                            max_bw = bw
                            best_sub_url = candidate_url

            if best_sub_url:
                current_url = urljoin(current_url, best_sub_url)
                content = fetch_text(current_url)

        # 2. Kiểm tra Media Playlist (bắt buộc phải có #EXTINF)
        if "#EXTINF:" not in content:
            return None, None, None

        lines = content.splitlines()
        header_lines = []
        selected_segments = []

        current_key_line = None
        current_map_line = None
        current_time = 0.0
        first_selected_start = None

        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if not line:
                i += 1
                continue

            # Header metadata
            if line.startswith(("#EXTM3U", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-PLAYLIST-TYPE")):
                header_lines.append(line)
                i += 1
                continue

            # Key mã hóa (AES-128 / SAMPLE-AES)
            if line.startswith("#EXT-X-KEY:"):
                def replace_key_uri(match):
                    raw_uri = match.group(1)
                    abs_uri = urljoin(current_url, raw_uri)
                    return f'URI="{abs_uri}"'
                abs_key_line = re.sub(r'URI="([^"]+)"', replace_key_uri, line)
                current_key_line = abs_key_line
                i += 1
                continue

            # Init segment fMP4
            if line.startswith("#EXT-X-MAP:"):
                def replace_map_uri(match):
                    raw_uri = match.group(1)
                    abs_uri = urljoin(current_url, raw_uri)
                    return f'URI="{abs_uri}"'
                current_map_line = re.sub(r'URI="([^"]+)"', replace_map_uri, line)
                i += 1
                continue

            # Segment video/audio
            if line.startswith("#EXTINF:"):
                dur_m = re.search(r"#EXTINF:([\d.]+)", line)
                seg_dur = float(dur_m.group(1)) if dur_m else 0.0

                next_idx = i + 1
                while next_idx < len(lines) and (not lines[next_idx].strip() or lines[next_idx].startswith("#")):
                    if lines[next_idx].startswith("#EXT-X-KEY:"):
                        def replace_key_uri2(m):
                            return f'URI="{urljoin(current_url, m.group(1))}"'
                        current_key_line = re.sub(r'URI="([^"]+)"', replace_key_uri2, lines[next_idx].strip())
                    next_idx += 1

                if next_idx < len(lines):
                    seg_uri = lines[next_idx].strip()
                    abs_seg_uri = urljoin(current_url, seg_uri)

                    seg_start = current_time
                    seg_end = current_time + seg_dur

                    # Giữ lại các phân đoạn thuộc khung giờ cắt (cho biên độ an toàn 1.5s trước và sau)
                    if seg_end >= max(0.0, start_sec - 1.5) and seg_start <= (end_sec + 1.5):
                        if first_selected_start is None:
                            first_selected_start = seg_start
                        selected_segments.append({
                            "inf_line": line,
                            "uri": abs_seg_uri,
                            "key_line": current_key_line,
                            "map_line": current_map_line
                        })

                    current_time += seg_dur
                    i = next_idx + 1
                    continue

            i += 1

        if not selected_segments or first_selected_start is None:
            return None, None, None

        # 3. Tạo file sub-playlist cục bộ
        out_playlist_lines = []
        if not any(h.startswith("#EXTM3U") for h in header_lines):
            out_playlist_lines.append("#EXTM3U")
        out_playlist_lines.extend(header_lines)

        last_emitted_key = None
        last_emitted_map = None

        for seg in selected_segments:
            if seg["map_line"] and seg["map_line"] != last_emitted_map:
                out_playlist_lines.append(seg["map_line"])
                last_emitted_map = seg["map_line"]
            if seg["key_line"] and seg["key_line"] != last_emitted_key:
                out_playlist_lines.append(seg["key_line"])
                last_emitted_key = seg["key_line"]
            out_playlist_lines.append(seg["inf_line"])
            out_playlist_lines.append(seg["uri"])

        out_playlist_lines.append("#EXT-X-ENDLIST")

        trimmed_m3u8_path = os.path.join(download_dir, f"{output_name}_trimmed_manifest.m3u8")
        with open(trimmed_m3u8_path, "w", encoding="utf-8") as f:
            f.write("\n".join(out_playlist_lines) + "\n")

        offset_start = max(0.0, start_sec - first_selected_start)
        target_dur = end_sec - start_sec
        offset_end = offset_start + target_dur

        return trimmed_m3u8_path, offset_start, offset_end

    except Exception:
        return None, None, None


def download_stream(stream_url: str, referer_url: str, origin_url: str = "", cookie_str: str = "",
                    output_name: str = "video", download_dir: str = config.DOWNLOAD_DIR,
                    progress_callback=None, is_cancelled=None, quality: str = None,
                    cancel_cmd: str = "/stop",
                    is_audio_only: bool = False,
                    trim_start: str = None,
                    trim_end: str = None,
                    sub_url: str = None):
    """
    Thực hiện tải luồng video bằng yt-dlp với cấu hình tăng tốc Aria2c, tự động nạp cookies,
    cơ chế tự động resume khi đứt mạng, hỗ trợ tách MP3 và cắt đoạn video.
    """
    os.makedirs(download_dir, exist_ok=True)
    out_tmpl = os.path.join(download_dir, f"{output_name}.%(ext)s")

    parsed_stream = urlparse(stream_url)
    cdn_origin = f"{parsed_stream.scheme}://{parsed_stream.netloc}"

    # Tu dong dat Referer va Origin cho Surrit / Sixst / MissAV / Helvid CDN de tranh loi 403 / 404
    effective_referer = referer_url if referer_url else f"{cdn_origin}/"
    effective_origin = origin_url if origin_url else cdn_origin
    netloc_lower = (parsed_stream.netloc or "").lower()
    stream_url_lower = stream_url.lower()

    is_helvid = (
        any(k in netloc_lower for k in ["helvid", "upload18"])
        or any(k in (referer_url or "").lower() for k in ["helvid", "upload18"])
        or "d=apple" in stream_url_lower
    )

    if any(k in netloc_lower for k in ["surrit", "sixst"]) or "missav" in stream_url_lower:
        if not referer_url or "surrit" in referer_url.lower() or "sixst" in referer_url.lower():
            effective_referer = "https://missav.ai/"
        if not origin_url or "surrit" in origin_url.lower() or "sixst" in origin_url.lower():
            effective_origin = "https://missav.ai"
    elif is_helvid:
        if not referer_url or "helvid" in referer_url.lower():
            effective_referer = "https://upload18.org/"
        if not origin_url or "helvid" in origin_url.lower():
            effective_origin = "https://upload18.org"

    IOS_SAFARI_UA = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
    )

    is_facebook = any(k in netloc_lower or k in stream_url_lower for k in ["facebook.com", "fb.watch", "fb.com"])
    is_social_platform = is_facebook or any(k in netloc_lower or k in stream_url_lower for k in [
        "youtube.com", "youtu.be",
        "tiktok.com", "douyin.com",
        "instagram.com", "threads.net",
        "twitter.com", "x.com",
        "reddit.com", "bilibili.com"
    ])

    headers = {
        'User-Agent': IOS_SAFARI_UA if is_helvid else 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'vi,en-US;q=0.9,en;q=0.8',
        'Referer': effective_referer,
        'Origin': effective_origin,
    }
    if is_helvid:
        headers['Sec-Fetch-Mode'] = 'cors'
        headers['Sec-Fetch-Site'] = 'cross-site'
        headers['Sec-Fetch-Dest'] = 'empty'

    if cookie_str:
        headers['Cookie'] = cookie_str

    start_sec = parse_time_to_seconds(trim_start) if trim_start else None
    end_sec = parse_time_to_seconds(trim_end) if trim_end else None
    has_range = bool(start_sec is not None and end_sec is not None and end_sec > start_sec)

    last_update_time = [0.0]

    def ytdl_hook(d):
        if is_cancelled and is_cancelled():
            raise DownloadCancelledException("Quá trình tải đã bị hủy.")

        if not progress_callback:
            return
        status = d.get('status')
        now = time.time()
        if now - last_update_time[0] < 5.5 and status != 'finished':
            return
        last_update_time[0] = now

        if status == 'downloading':
            downloaded = d.get('downloaded_bytes', 0)
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            percent = (downloaded / total * 100) if total > 0 else 0.0
            speed = d.get('speed') or 0
            speed_mb = speed / (1024 * 1024) if speed else 0
            down_mb = downloaded / (1024 * 1024)
            tot_mb = total / (1024 * 1024) if total > 0 else 0
            eta_str = format_time(d.get('eta'))

            bar = make_progress_bar(percent)
            range_info = f"\n✂️ Đoạn tải: <code>{format_time(start_sec)} ➔ {format_time(end_sec)}</code>" if has_range else ""
            item_type = "âm thanh / MP3" if is_audio_only else "video"
            icon = "🎵" if is_audio_only else "⬇️"
            text = (
                f"{icon} <b>Đang tải {'phân đoạn ' if has_range else ''}{item_type} về máy chủ...</b>{range_info}\n"
                f"<code>{bar}</code>\n"
                f"📊 Đã tải: <code>{down_mb:.1f} MB</code> / <code>{tot_mb:.1f} MB</code>\n"
                f"⚡ Tốc độ: <code>{speed_mb:.2f} MB/s</code> | ⏱ Còn lại: <code>{eta_str}</code>\n"
                f"👉 Chạm <code>{cancel_cmd}</code> để copy lệnh hủy."
            )

            progress_callback(text)
        elif status == 'finished':
            if is_audio_only:
                progress_callback(
                    "🎵 <b>Đang trích xuất và chuyển đổi sang MP3 192k (FFmpeg)...</b>\n"
                    "⏳ Quá trình này có thể mất vài giây."
                )
            else:
                progress_callback(
                    "⚙️ <b>Đang ghép nối file hoàn chỉnh (FFmpeg)...</b>\n"
                    "⏳ Quá trình này có thể mất vài giây đến vài chục giây tùy kích thước."
                )

    # Cross-platform aria2c: local bin folder or system PATH
    aria2_path = None
    for cand in [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "aria2c.exe"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "aria2c"),
        shutil.which("aria2c")
    ]:
        if cand and os.path.exists(cand):
            aria2_path = cand
            break

    cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

    if is_audio_only:
        format_selector = "bestaudio/best"
    else:
        clean_q = str(quality).lower().replace("p", "").strip() if quality else None
        if clean_q:
            if clean_q in ("4k", "2160", "uhd"):
                clean_q = "2160"
            elif clean_q in ("2k", "1440", "qhd"):
                clean_q = "1440"
            elif clean_q in ("fhd", "1080", "fullhd"):
                clean_q = "1080"
            elif clean_q in ("hd", "720"):
                clean_q = "720"
            elif clean_q in ("sd", "480"):
                clean_q = "480"
            elif clean_q in ("360", "240"):
                clean_q = clean_q
            elif not clean_q.isdigit():
                clean_q = None

        if clean_q and clean_q.isdigit():
            format_selector = (
                f"bestvideo[height<={clean_q}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                f"bestvideo[height<={clean_q}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={clean_q}]+bestaudio/"
                f"best[height<={clean_q}]/best"
            )
        else:
            format_selector = (
                "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
                "bestvideo+bestaudio/"
                "best"
            )

    ydl_opts = {
        'net_backend': 'urllib',
        'outtmpl': out_tmpl,
        'format': format_selector,
        'merge_output_format': 'mp4' if not is_audio_only else None,
        'hls_prefer_native': True,
        'ffmpeg_location': config.FFMPEG_PATH,
        'concurrent_fragment_downloads': 12,
        'buffersize': 1024 * 1024 * 16,
        'retries': 10,
        'fragment_retries': 15,
        'skip_unavailable_fragments': True,
        'continuedl': True,
        'file_access_retries': 5,
        'quiet': True,
        'no_warnings': True,
        'postprocessor_args': {
            'merger': ['-movflags', '+faststart']
        } if not is_audio_only else {},
        'progress_hooks': [ytdl_hook],
    }

    # Đối với các nền tảng mạng xã hội (Facebook, YouTube, TikTok, Instagram...),
    # yt-dlp extractor có bộ header và User-Agent chuyên dụng riêng.
    # Không ghi đè http_headers / impersonate Chrome lên extractor để tránh lỗi "Cannot parse data".
    if not is_social_platform:
        ydl_opts['http_headers'] = headers
        if HAS_YTDLP_IMPERSONATE and not is_helvid:
            try:
                ydl_opts['impersonate'] = ImpersonateTarget.from_str('chrome')
                ydl_opts['extractor_args'] = {'generic': {'impersonate': ['chrome']}}
            except Exception as e_imp:
                logger.debug(f"[Downloader] Khong the nap yt-dlp impersonate: {e_imp}")
    elif cookie_str:
        ydl_opts['http_headers'] = {'Cookie': cookie_str}

    is_m3u8 = ".m3u8" in stream_url_lower or is_helvid or "/hls/" in stream_url_lower

    # TỐI ƯU HÓA HLS TRIMMING & HLS MANIFEST HANDLING:
    # Nếu là luồng .m3u8 và có yêu cầu cắt phân đoạn, tạo playlist HLS con cục bộ
    # và cấp phát qua local ephemeral HTTP server để yt-dlp chỉ tải đúng các segment cần thiết.
    # Nếu tải toàn bộ (không cắt) nhưng là luồng Helvid/Upload18 hoặc URL HLS không có đuôi .m3u8 tường minh trong path,
    # tự động pre-fetch manifest và cấp phát qua local server để yt-dlp nhận diện native HLS và không kích hoạt GenericIE.
    original_stream_url = stream_url
    manifest_server = None
    hls_trimmed_manifest = None
    hls_offset_start = None
    hls_offset_end = None

    if has_range and is_m3u8:
        try:
            t_m3u8, off_s, off_e = prepare_trimmed_hls_playlist(
                stream_url=stream_url,
                headers=headers,
                start_sec=start_sec,
                end_sec=end_sec,
                download_dir=download_dir,
                output_name=output_name,
                quality=quality
            )
            if t_m3u8 and os.path.exists(t_m3u8):
                hls_trimmed_manifest = t_m3u8
                hls_offset_start = off_s
                hls_offset_end = off_e

                with open(t_m3u8, "rb") as mf:
                    m_bytes = mf.read()
                manifest_server = EphemeralManifestServer(m_bytes)
                t_srv = threading.Thread(target=manifest_server.serve_forever, daemon=True)
                t_srv.start()
                local_port = manifest_server.server_address[1]
                stream_url = f"http://127.0.0.1:{local_port}/playlist.m3u8"

                if progress_callback:
                    progress_callback(f"⚡ <b>Đã kích hoạt HLS Smart Trimming:</b>\n✂️ Chỉ tải các phân đoạn từ <code>{format_time(start_sec)} ➔ {format_time(end_sec)}</code>...")
        except Exception:
            pass
    elif not has_range and (is_helvid or (is_m3u8 and not parsed_stream.path.lower().endswith('.m3u8'))):
        try:
            resp = requests.get(stream_url, headers=headers, timeout=15)
            if resp.status_code == 200 and resp.text.lstrip().startswith('#EXTM3U'):
                abs_manifest = make_manifest_absolute(resp.text, stream_url)
                manifest_server = EphemeralManifestServer(abs_manifest.encode('utf-8'))
                t_srv = threading.Thread(target=manifest_server.serve_forever, daemon=True)
                t_srv.start()
                local_port = manifest_server.server_address[1]
                stream_url = f"http://127.0.0.1:{local_port}/playlist.m3u8"
                is_m3u8 = True
                logger.info(f"[Downloader] Đã kích hoạt Local HLS Server cho {parsed_stream.netloc}: {stream_url}")
        except Exception as e_hls:
            logger.warning(f"[Downloader] Không thể pre-fetch HLS manifest: {e_hls}")

    # Lưu ý: Với luồng trực tiếp không phải HLS, dùng download_ranges
    if has_range and not is_m3u8:
        ydl_opts['download_ranges'] = yt_dlp.utils.download_range_func([], [[start_sec, end_sec]])
        ydl_opts['force_keyframes_at_cuts'] = False
        ydl_opts['external_downloader_args'] = {
            'ffmpeg_i': [
                '-reconnect', '1',
                '-reconnect_streamed', '1',
                '-reconnect_delay_max', '5'
            ]
        }

    # Nạp cookies từ kho Cookie Vault nếu tồn tại
    if os.path.exists(cookies_path) and os.path.getsize(cookies_path) > 0:
        ydl_opts['cookiefile'] = cookies_path

    # Tăng tốc Aria2 phân đoạn (multi-connection) cho direct streams
    if not has_range and aria2_path and os.path.exists(aria2_path) and not is_m3u8 and not is_audio_only:
        ydl_opts['external_downloader'] = {'default': aria2_path}
        ydl_opts['external_downloader_args'] = {
            'default': [
                '-x', '8',
                '-s', '8',
                '-j', '8',
                '-k', '1M',
                '--max-connection-per-server=8',
                '--min-split-size=1M',
                '--allow-overwrite=true',
                '--auto-file-renaming=false'
            ]
        }

    def _execute_ydl(opts, target_url):
        with yt_dlp.YoutubeDL(opts) as ydl:
            info_res = ydl.extract_info(target_url, download=True)
            t_res = info_res.get('title', output_name)
            f_res = ydl.prepare_filename(info_res)
            return t_res, f_res

    try:
        title, merged_file = _execute_ydl(ydl_opts, stream_url)
    except DownloadCancelledException:
        raise
    except Exception as e:
        err_msg = str(e)
        # 1. Nếu HLS Smart Trimming bị lỗi, tự động đóng local server và fallback về tải stream gốc rồi cắt
        if manifest_server:
            if progress_callback:
                progress_callback("⚠️ <i>Tải nhanh phân đoạn HLS gặp sự cố. Đang tự động chuyển sang tải trực tiếp...</i>")
            try:
                manifest_server.shutdown()
                manifest_server.server_close()
            except Exception:
                pass
            manifest_server = None
            if hls_trimmed_manifest and os.path.exists(hls_trimmed_manifest):
                try:
                    os.remove(hls_trimmed_manifest)
                except Exception:
                    pass
            hls_trimmed_manifest = None
            hls_offset_start = None
            hls_offset_end = None
            stream_url = original_stream_url
            title, merged_file = _execute_ydl(ydl_opts, stream_url)
        # 2. Nếu cắt từ xa gặp lỗi (FFmpeg exit code 3199971767 hoặc tương đương), tự động fallback về tải full và cắt cục bộ
        elif has_range and ('download_ranges' in ydl_opts) and ("ffmpeg exited with code" in err_msg or "3199971767" in err_msg or "DownloadError" in type(e).__name__):
            if progress_callback:
                progress_callback("⚠️ <i>Cắt trực tiếp từ xa không tương thích với luồng này. Đang chuyển sang tải nhanh và cắt chuẩn...</i>")
            ydl_opts.pop('download_ranges', None)
            ydl_opts.pop('force_keyframes_at_cuts', None)
            ydl_opts.pop('external_downloader_args', None)
            if aria2_path and os.path.exists(aria2_path) and not is_m3u8 and not is_audio_only:
                ydl_opts['external_downloader'] = {'default': aria2_path}
            title, merged_file = _execute_ydl(ydl_opts, stream_url)
        elif "cannot parse data" in err_msg.lower() or "facebook" in err_msg.lower():
            if progress_callback:
                progress_callback("🔄 <i>Đang thử lại với cấu hình trích xuất dự phòng cho Facebook...</i>")
            ydl_opts.pop('http_headers', None)
            ydl_opts.pop('impersonate', None)
            ydl_opts.pop('extractor_args', None)
            title, merged_file = _execute_ydl(ydl_opts, stream_url)
        elif "curl" in err_msg.lower() or "55" in err_msg or "transporterror" in err_msg.lower():
            if progress_callback:
                progress_callback("🔄 <i>Đang chuyển sang socket tải native để khắc phục lỗi mạng...</i>")
            ydl_opts.pop('impersonate', None)
            ydl_opts.pop('extractor_args', None)
            ydl_opts['net_backend'] = 'urllib'
            title, merged_file = _execute_ydl(ydl_opts, stream_url)
        elif "404" in err_msg or "403" in err_msg or "Cloudflare" in err_msg:
            retry_profiles = []
            # Profile A: Bỏ Referer/Origin/Cookie & impersonate (nhiều CDN trả 404/403 nếu Origin/Referer không khớp)
            clean_opts = dict(ydl_opts)
            clean_opts.pop('impersonate', None)
            clean_opts.pop('extractor_args', None)
            clean_opts['net_backend'] = 'urllib'
            clean_opts['http_headers'] = {
                'User-Agent': headers.get('User-Agent', IOS_SAFARI_UA),
                'Accept': '*/*',
            }
            retry_profiles.append(clean_opts)

            # Profile B: Dùng chính cdn_origin làm Referer/Origin
            if cdn_origin:
                self_origin_opts = dict(clean_opts)
                self_origin_opts['http_headers'] = {
                    'User-Agent': headers.get('User-Agent', IOS_SAFARI_UA),
                    'Accept': '*/*',
                    'Referer': f"{cdn_origin}/",
                    'Origin': cdn_origin,
                }
                retry_profiles.append(self_origin_opts)

            # Profile C: Chrome impersonate + 1 fragment thread (cho 403 / Cloudflare)
            if "403" in err_msg or "Cloudflare" in err_msg:
                cf_opts = dict(ydl_opts)
                try:
                    from yt_dlp.networking.impersonate import ImpersonateTarget
                    cf_opts['impersonate'] = ImpersonateTarget.from_str('chrome')
                    cf_opts['extractor_args'] = {'generic': {'impersonate': ['chrome']}}
                except Exception:
                    pass
                cf_opts['concurrent_fragment_downloads'] = 1
                retry_profiles.append(cf_opts)

            last_exc = e
            succeeded = False
            for r_opts in retry_profiles:
                try:
                    title, merged_file = _execute_ydl(r_opts, stream_url)
                    succeeded = True
                    break
                except DownloadCancelledException:
                    raise
                except Exception as re_exc:
                    last_exc = re_exc
            if not succeeded:
                raise last_exc
        else:
            raise e

    if not os.path.exists(merged_file):
        expected_file = os.path.join(download_dir, f"{output_name}.mp4")
        if os.path.exists(expected_file):
            merged_file = expected_file

    if not os.path.exists(merged_file):
        # Tìm bất kỳ file nào có prefix này trong thư mục
        for f in os.listdir(download_dir):
            if f.startswith(output_name) and not f.endswith(('.part', '.ytdl')):
                merged_file = os.path.join(download_dir, f)
                break

    if is_cancelled and is_cancelled():
        raise DownloadCancelledException("Quá trình tải đã bị hủy.")

    try:
        if is_audio_only:
            # Cắt phân đoạn nếu có yêu cầu
            if hls_offset_start is not None and hls_offset_end is not None and os.path.exists(merged_file):
                if progress_callback:
                    progress_callback(f"✂️ <b>Đang hoàn tất phân đoạn {format_time(start_sec)} ➔ {format_time(end_sec)}...</b>")
                merged_file = trim_video(merged_file, str(hls_offset_start), str(hls_offset_end))
            elif has_range and os.path.exists(merged_file):
                actual_dur = get_media_duration(merged_file)
                expected_dur = end_sec - start_sec
                if actual_dur > expected_dur + 3:
                    if progress_callback:
                        progress_callback(f"✂️ <b>Đang cắt phân đoạn {format_time(start_sec)} ➔ {format_time(end_sec)}...</b>")
                    merged_file = trim_video(merged_file, str(start_sec), str(end_sec))
            elif trim_start and trim_end and os.path.exists(merged_file):
                merged_file = trim_video(merged_file, str(trim_start), str(trim_end))

            if progress_callback:
                progress_callback("🎵 <b>Đang chuyển đổi sang định dạng MP3 192k (FFmpeg)...</b>")
            merged_file = convert_to_mp3(merged_file, title=title or output_name)
        else:
            # Cắt phân đoạn nếu có yêu cầu TRƯỚC KHI tối ưu MP4 để xử lý cực nhanh (chỉ xử lý đúng đoạn cần cắt)
            if hls_offset_start is not None and hls_offset_end is not None and os.path.exists(merged_file):
                if progress_callback:
                    progress_callback(f"✂️ <b>Đang hoàn tất phân đoạn {format_time(start_sec)} ➔ {format_time(end_sec)} (FFmpeg Copy)...</b>")
                merged_file = trim_video(merged_file, str(hls_offset_start), str(hls_offset_end))
            elif has_range and os.path.exists(merged_file):
                actual_dur = get_media_duration(merged_file)
                expected_dur = end_sec - start_sec
                # Nếu thời lượng thực tế lớn hơn thời lượng mong muốn (ví dụ lệch trên 3 giây),
                # tức là file được tải full hoặc chưa cắt, thực hiện cắt bằng trim_video (-c copy cực nhanh)
                if actual_dur > expected_dur + 3:
                    if progress_callback:
                        progress_callback(f"✂️ <b>Đang cắt phân đoạn {format_time(start_sec)} ➔ {format_time(end_sec)} (FFmpeg Copy)...</b>")
                    merged_file = trim_video(merged_file, str(start_sec), str(end_sec))
            elif trim_start and trim_end and os.path.exists(merged_file):
                merged_file = trim_video(merged_file, str(trim_start), str(trim_end))

            # Đảm bảo file đầu ra đạt chuẩn MP4 (H.264/AAC với faststart) để Telegram stream mượt mà
            merged_file = ensure_streamable_mp4(merged_file, progress_callback)

            # Tự động trích xuất phụ đề VSMov nếu chưa có sẵn từ caller
            if not sub_url and not is_audio_only:
                sub_url = resolve_vsmov_sub_url(original_stream_url, referer_url)

            # Nếu có phụ đề rời (nguồn VSMov), tự động tải và mux vào container MP4 trước khi upload
            if sub_url and merged_file and os.path.exists(merged_file) and merged_file.lower().endswith(".mp4"):
                merged_file = mux_subtitle_to_mp4(merged_file, sub_url, referer_url=referer_url, progress_callback=progress_callback)
    finally:
        if manifest_server:
            try:
                manifest_server.shutdown()
                manifest_server.server_close()
            except Exception:
                pass
            manifest_server = None
        if hls_trimmed_manifest and os.path.exists(hls_trimmed_manifest):
            try:
                os.remove(hls_trimmed_manifest)
            except Exception:
                pass

    if is_cancelled and is_cancelled():
        raise DownloadCancelledException("Quá trình tải đã bị hủy.")

    if is_audio_only:
        return [merged_file], title

    actual_size = os.path.getsize(merged_file) if os.path.exists(merged_file) else 0
    if actual_size > config.MAX_SAFE_BYTES:
        if progress_callback:
            progress_callback("✂️ <b>File vượt 1.95GB! Đang tự động chia nhỏ (FFmpeg)...</b>")
        split_files = split_video_into_parts(merged_file, download_dir)

        # CHỈ xóa file gốc KHI VÀ CHỈ KHI chia nhỏ thực sự thành công thành >= 2 part hợp lệ
        if split_files and len(split_files) > 1 and merged_file not in split_files:
            if all(os.path.exists(p) and os.path.getsize(p) > 1024 for p in split_files):
                try:
                    os.remove(merged_file)
                except Exception:
                    pass
        return split_files, title
    else:
        return [merged_file], title