import os
import time
import subprocess
from urllib.parse import urlparse
import yt_dlp

MAX_SAFE_BYTES = 1950 * 1024 * 1024  # Ngưỡng an toàn 1.95 GB cho Telegram

def make_progress_bar(percent: float, length: int = 10) -> str:
    """Tạo thanh tiến trình trực quan [■■■□□□]"""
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
    return float(result.stdout)

def split_video_into_parts(file_path: str, output_dir: str = "downloads") -> list:
    """Cắt file thành các phần < 1.95GB bằng stream copy cực nhanh"""
    file_size = os.path.getsize(file_path)
    total_duration = get_media_duration(file_path)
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

def extract_available_resolutions(stream_url: str, referer_url: str):
    """Quét các độ phân giải có trong luồng m3u8"""
    parsed_stream = urlparse(stream_url)
    cdn_origin = f"{parsed_stream.scheme}://{parsed_stream.netloc}"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
        'Referer': referer_url if referer_url else f"{cdn_origin}/",
        'Origin': cdn_origin,
    }

    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'http_headers': headers,
        'impersonate': 'chrome',  # 💡 DÒNG NÀY ĐỂ VƯỢT CLOUDFLARE ANTI-BOT
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(stream_url, download=False)
        duration = info.get('duration') or 0
        formats = info.get('formats', [])
        
        seen_res = set()
        resolutions = []

        for f in formats:
            height = f.get('height')
            format_id = f.get('format_id')
            if not height or not format_id:
                continue

            res_label = f"{height}p"
            if res_label in seen_res:
                continue
            seen_res.add(res_label)

            tbr = f.get('tbr') or f.get('vbr') or 0
            est_size_mb = 0.0
            if tbr and duration:
                est_size_mb = (tbr * 1024 * duration / 8) / (1024 * 1024)

            resolutions.append({
                'format_id': str(format_id),
                'resolution': res_label,
                'height': height,
                'est_size_mb': round(est_size_mb, 1),
            })

        resolutions.sort(key=lambda x: x['height'], reverse=True)
        return info.get('title', 'Video'), resolutions

def download_with_format_id(stream_url: str, referer_url: str, format_id: str, output_name: str, download_dir: str = "downloads", progress_callback=None):
    """Tải luồng theo format chỉ định và báo tiến trình theo thời gian thực"""
    os.makedirs(download_dir, exist_ok=True)
    out_tmpl = os.path.join(download_dir, f"{output_name}.%(ext)s")

    parsed_stream = urlparse(stream_url)
    cdn_origin = f"{parsed_stream.scheme}://{parsed_stream.netloc}"

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
        'Referer': referer_url if referer_url else f"{cdn_origin}/",
        'Origin': cdn_origin,
    }

    last_update_time = [0.0]

    def ytdl_hook(d):
        if not progress_callback:
            return
        
        status = d.get('status')
        now = time.time()
        
        # Cập nhật mỗi 3.5s để chống Telegram FloodWait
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
            total_mb = total / (1024 * 1024) if total > 0 else 0
            
            bar = make_progress_bar(percent)
            text = (
                f"⬇️ **Đang tải video về máy chủ...**\n"
                f"{bar}\n"
                f"📊 Đã tải: `{down_mb:.1f} MB` / `{total_mb:.1f} MB`\n"
                f"⚡ Tốc độ: `{speed_mb:.2f} MB/s`"
            )
            progress_callback(text)

        elif status == 'finished':
            progress_callback("⚙️ Đang ghép nối file hoàn chỉnh (FFmpeg)...")

    format_selector = f"{format_id}+bestaudio/best" if format_id else "best"

    ydl_opts = {
        'outtmpl': out_tmpl,
        'format': format_selector,
        'merge_output_format': 'mp4',
        'http_headers': headers,
        'impersonate': 'chrome',  # 💡 DÒNG NÀY ĐỂ VƯỢT CLOUDFLARE ANTI-BOT
        'concurrent_fragment_downloads': 6,
        'quiet': True,
        'no_warnings': True,
        'progress_hooks': [ytdl_hook],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(stream_url, download=True)
        title = info.get('title', output_name)
        
        expected_file = os.path.join(download_dir, f"{output_name}.mp4")
        merged_file = expected_file if os.path.exists(expected_file) else ydl.prepare_filename(info)

        actual_size = os.path.getsize(merged_file)
        if actual_size > MAX_SAFE_BYTES:
            if progress_callback:
                progress_callback("✂️ File vượt trần 2GB! Đang tự động chia nhỏ thành các phần...")
            split_files = split_video_into_parts(merged_file, download_dir)
            os.remove(merged_file)
            return split_files, title
        else:
            return [merged_file], title