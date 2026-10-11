import os
import time
import json
import subprocess
from urllib.parse import urlparse
import yt_dlp
import config


class DownloadCancelledException(Exception):
    """Exception ném ra khi người dùng chủ động bấm dừng"""
    pass


def make_progress_bar(percent: float, length: int = 10) -> str:
    """Tạo thanh tiến trình trực quan dạng unicode block"""
    percent = max(0.0, min(100.0, percent))
    filled = int(length * (percent / 100))
    bar = "█" * filled + "░" * (length - filled)
    return f"[{bar}] {percent:.1f}%"


def format_time(seconds: float) -> str:
    """Format số giây thành chuỗi thời gian MM:SS hoặc HH:MM:SS"""
    if seconds is None or seconds < 0:
        return "--:--"
    sec = int(seconds)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"



def format_bytes(bytes_num: float) -> str:

    """Format số byte thành dạng KB, MB, GB dễ đọc"""
    if not bytes_num or bytes_num <= 0:
        return "0 MB"
    if bytes_num >= 1024 ** 3:
        return f"{bytes_num / (1024 ** 3):.2f} GB"
    elif bytes_num >= 1024 ** 2:
        return f"{bytes_num / (1024 ** 2):.1f} MB"
    else:
        return f"{bytes_num / 1024:.1f} KB"



def get_media_duration(file_path: str) -> float:
    """Lấy thời lượng video bằng FFprobe"""
    cmd = [
        config.FFPROBE_PATH, "-v", "error", "-show_entries",
        "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return float(result.stdout.strip())
    except Exception:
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
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            if res.returncode == 0 and os.path.exists(target_mp4) and os.path.getsize(target_mp4) > 0:
                try:
                    os.remove(file_path)
                except Exception:
                    pass
                try:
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
                os.remove(file_path)
            except Exception:
                pass
            return target_mp4
    except Exception:
        pass

    return file_path


def split_video_into_parts(file_path: str, output_dir: str = config.DOWNLOAD_DIR) -> list:
    """
    Chia nhỏ video nếu vượt quá 1.95GB (giới hạn Telegram).
    Sử dụng -avoid_negative_ts make_zero và -movflags +faststart để đảm bảo mọi part đều stream mượt.
    """
    file_size = os.path.getsize(file_path)
    total_duration = get_media_duration(file_path)
    if total_duration <= 0:
        return [file_path]

    num_parts = int(file_size // config.MAX_SAFE_BYTES) + 1
    segment_duration = total_duration / num_parts
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    part_files = []

    for i in range(num_parts):
        start_time = i * segment_duration
        part_name = os.path.join(output_dir, f"{base_name}_Part{i+1}.mp4")
        cmd = [
            config.FFMPEG_PATH, "-y",
            "-ss", str(start_time),
            "-i", file_path,
            "-t", str(segment_duration),
            "-avoid_negative_ts", "make_zero",
            "-c", "copy",
            "-movflags", "+faststart",
            part_name
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(part_name):
            part_files.append(part_name)
    return part_files if part_files else [file_path]


def download_stream(stream_url: str, referer_url: str, origin_url: str = "", cookie_str: str = "",
                    output_name: str = "video", download_dir: str = config.DOWNLOAD_DIR,
                    progress_callback=None, is_cancelled=None, quality: str = None,
                    cancel_cmd: str = "/stop"):
    """
    Thực hiện tải luồng video bằng yt-dlp với cấu hình tối ưu tốc độ và ffmpeg nội bộ.
    """
    os.makedirs(download_dir, exist_ok=True)
    out_tmpl = os.path.join(download_dir, f"{output_name}.%(ext)s")

    parsed_stream = urlparse(stream_url)
    cdn_origin = f"{parsed_stream.scheme}://{parsed_stream.netloc}"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': '*/*',
        'Accept-Language': 'vi,en-US;q=0.9,en;q=0.8',
        'Referer': referer_url if referer_url else f"{cdn_origin}/",
        'Origin': origin_url if origin_url else cdn_origin,
    }
    if cookie_str:
        headers['Cookie'] = cookie_str

    last_update_time = [0.0]

    def ytdl_hook(d):
        if is_cancelled and is_cancelled():
            raise DownloadCancelledException("Quá trình tải đã bị hủy.")

        if not progress_callback:
            return
        status = d.get('status')
        now = time.time()
        if now - last_update_time[0] < 3.0 and status != 'finished':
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
            text = (
                f"⬇️ <b>Đang tải video về máy chủ...</b>\n"
                f"<code>{bar}</code>\n"
                f"📊 Đã tải: <code>{down_mb:.1f} MB</code> / <code>{tot_mb:.1f} MB</code>\n"
                f"⚡ Tốc độ: <code>{speed_mb:.2f} MB/s</code> | ⏱ Còn lại: <code>{eta_str}</code>\n"
                f"👉 Chạm <code>{cancel_cmd}</code> để copy lệnh hủy."
            )

            progress_callback(text)
        elif status == 'finished':
            progress_callback(
                "⚙️ <b>Đang ghép nối file hoàn chỉnh (FFmpeg)...</b>\n"
                "⏳ Quá trình này có thể mất vài giây đến vài chục giây tùy kích thước."
            )


    # Cấu hình lựa chọn độ phân giải:
    # Ưu tiên tuyệt đối H.264 (avc1) + AAC (mp4a) trong container MP4 để Telegram có thể Stream ngay lập tức
    clean_q = quality.lower().replace("p", "").strip() if quality else None
    if clean_q and clean_q != "best":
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
        'outtmpl': out_tmpl,
        'format': format_selector,
        'merge_output_format': 'mp4',
        'http_headers': headers,
        'ffmpeg_location': config.FFMPEG_PATH,
        'concurrent_fragment_downloads': 12,
        'buffersize': 1024 * 1024 * 16,
        'retries': 5,
        'quiet': True,
        'no_warnings': True,
        'postprocessor_args': {
            'merger': ['-movflags', '+faststart']
        },
        'progress_hooks': [ytdl_hook],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(stream_url, download=True)
            title = info.get('title', output_name)
            merged_file = ydl.prepare_filename(info)
    except DownloadCancelledException:
        raise
    except Exception as e:
        if "403" in str(e) or "Cloudflare" in str(e):
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget
                ydl_opts['impersonate'] = ImpersonateTarget.from_str('chrome')
            except Exception:
                pass
            ydl_opts['concurrent_fragment_downloads'] = 1
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(stream_url, download=True)
                title = info.get('title', output_name)
                merged_file = ydl.prepare_filename(info)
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

    # Đảm bảo file đầu ra đạt chuẩn MP4 (H.264/AAC với faststart) để Telegram stream mượt mà
    merged_file = ensure_streamable_mp4(merged_file, progress_callback)

    if is_cancelled and is_cancelled():
        raise DownloadCancelledException("Quá trình tải đã bị hủy.")

    actual_size = os.path.getsize(merged_file) if os.path.exists(merged_file) else 0
    if actual_size > config.MAX_SAFE_BYTES:
        if progress_callback:
            progress_callback("✂️ <b>File vượt 1.95GB! Đang tự động chia nhỏ (FFmpeg)...</b>")
        split_files = split_video_into_parts(merged_file, download_dir)

        try:
            os.remove(merged_file)
        except Exception:
            pass
        return split_files, title
    else:
        return [merged_file], title