import os
import time
import subprocess
from urllib.parse import urlparse
import yt_dlp

MAX_SAFE_BYTES = 1950 * 1024 * 1024

def make_progress_bar(percent: float, length: int = 10) -> str:
    filled = int(length * (percent / 100))
    bar = "■" * filled + "□" * (length - filled)
    return f"[{bar}] {percent:.1f}%"

def get_media_duration(file_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        return float(result.stdout)
    except Exception:
        return 0.0

def split_video_into_parts(file_path: str, output_dir: str = "downloads") -> list:
    file_size = os.path.getsize(file_path)
    total_duration = get_media_duration(file_path)
    if total_duration <= 0:
        return [file_path]

    num_parts = int(file_size // MAX_SAFE_BYTES) + 1
    segment_duration = total_duration / num_parts
    base_name = os.path.splitext(os.path.basename(file_path))[0]
    part_files = []

    for i in range(num_parts):
        start_time = i * segment_duration
        part_name = os.path.join(output_dir, f"{base_name}_Part{i+1}.mp4")
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(start_time),
            "-i", file_path,
            "-t", str(segment_duration),
            "-c", "copy",
            part_name
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(part_name):
            part_files.append(part_name)
    return part_files

def download_stream(stream_url: str, referer_url: str, origin_url: str = "", cookie_str: str = "", output_name: str = "video", download_dir: str = "downloads", progress_callback=None):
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
        if not progress_callback:
            return
        status = d.get('status')
        now = time.time()
        if now - last_update_time[0] < 3.5 and status != 'finished':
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

            bar = make_progress_bar(percent)
            text = (
                f"⬇️ **Đang tải video về server...**\n"
                f"{bar}\n"
                f"📊 Đã tải: `{down_mb:.1f} MB` / `{tot_mb:.1f} MB`\n"
                f"⚡ Tốc độ: `{speed_mb:.2f} MB/s`"
            )
            progress_callback(text)
        elif status == 'finished':
            progress_callback("⚙️ Đang ghép nối file hoàn chỉnh (FFmpeg)...")

    # Dùng bộ tải native tiêu chuẩn (không bật impersonate để tránh bug AssertionError)
    ydl_opts = {
        'outtmpl': out_tmpl,
        'format': 'best',
        'http_headers': headers,
        'concurrent_fragment_downloads': 8,
        'quiet': True,
        'no_warnings': True,
        'progress_hooks': [ytdl_hook],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(stream_url, download=True)
            title = info.get('title', output_name)
            merged_file = ydl.prepare_filename(info)
    except Exception as e:
        # Nếu gặp lỗi Cloudflare 403 thì mới thử kích hoạt impersonate dự phòng
        if "403" in str(e) or "Cloudflare" in str(e):
            ydl_opts['impersonate'] = 'chrome'
            ydl_opts['concurrent_fragment_downloads'] = 1  # Giảm về 1 luồng để tránh AssertionError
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

    actual_size = os.path.getsize(merged_file)
    if actual_size > MAX_SAFE_BYTES:
        if progress_callback:
            progress_callback("✂️ File vượt 2GB! Đang tự động chia nhỏ...")
        split_files = split_video_into_parts(merged_file, download_dir)
        os.remove(merged_file)
        return split_files, title
    else:
        return [merged_file], title