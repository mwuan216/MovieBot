"""
MovieBot - Common Utility & Formatting Helpers
Pure, reusable functions with zero external bot dependencies.
"""
import re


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


def format_duration(seconds: float) -> str:
    """Format số giây thành chuỗi thời gian thân thiện (vd: 1m 25s, 45s, 1h 10m 05s)"""
    if seconds is None or seconds < 0:
        return "0s"
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}m {s:02d}s"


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


def parse_time_to_seconds(val) -> float:
    """
    Chuyển đổi chuỗi thời gian sang giây (float).
    Hỗ trợ đa dạng và linh hoạt các định dạng:
    - HH:MM:SS hoặc MM:SS (ví dụ '01:30:00' -> 5400.0, '10:30' -> 630.0)
    - Dạng dấu chấm: '10.30' -> 630.0, '01.30.00' -> 5400.0
    - Dạng tiếng Việt có 'p' (phút): '20p00' -> 1200.0, '40p50' -> 2450.0, '5p30' -> 330.0
    - Dạng giờ phút: '1h20p30', '1h20p30s', '1h20p', '1h30' -> 5400.0
    - Dạng đơn vị đơn: '20p', '15m', '45s', '45g', '2h'
    - Dạng tiếng Anh chuẩn: '1h30m45s'
    - Số giây thuần túy: '120' -> 120.0
    """
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    val = str(val).strip().lower()
    if not val:
        return None

    # 1. Dạng giờ + phút + giây: 1h20p30, 1h20p30s, 1h20m30s
    m_hms = re.match(r'^(\d+)\s*h\s*(\d{1,2})\s*(?:p|m)\s*(\d{1,2})\s*(?:s|g)?$', val)
    if m_hms:
        h, m, s = map(int, m_hms.groups())
        return float(h * 3600 + m * 60 + s)

    # 2. Dạng giờ + phút: 1h20p, 1h20m, 1h30
    m_hm = re.match(r'^(\d+)\s*h\s*(\d{1,2})\s*(?:p|m)?$', val)
    if m_hm:
        h, m = int(m_hm.group(1)), int(m_hm.group(2))
        return float(h * 3600 + m * 60)

    # 3. Dạng phút + giây: 20p00, 40p50, 5p30, 20p00s, 20m30s
    m_ms = re.match(r'^(\d+)\s*(?:p|m)\s*(\d{1,2})\s*(?:s|g)?$', val)
    if m_ms:
        m, s = int(m_ms.group(1)), int(m_ms.group(2))
        return float(m * 60 + s)

    # 4. Dạng đơn vị đơn: 2h, 20p, 20m, 45s, 45g
    m_single = re.match(r'^(\d+)\s*([hmsspg])$', val)
    if m_single:
        num, unit = int(m_single.group(1)), m_single.group(2)
        if unit == 'h':
            return float(num * 3600)
        elif unit in ('m', 'p'):
            return float(num * 60)
        elif unit in ('s', 'g'):
            return float(num)

    # 5. Dạng chuẩn kết hợp: 1h30m, 1h45s, 20m30s
    m_std = re.match(r'^(?:(\d+)h)?\s*(?:(\d+)[mp])?\s*(?:(\d+)[sg])?$', val, re.IGNORECASE)
    if m_std and any(m_std.groups()):
        h = int(m_std.group(1) or 0)
        m = int(m_std.group(2) or 0)
        s = int(m_std.group(3) or 0)
        if h > 0 or m > 0 or s > 0:
            return float(h * 3600 + m * 60 + s)

    # 6. Dấu hai chấm (HH:MM:SS hoặc MM:SS)
    if ':' in val:
        parts = val.split(':')
        try:
            if len(parts) == 3:
                return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
            elif len(parts) == 2:
                return float(parts[0]) * 60 + float(parts[1])
        except ValueError:
            pass

    # 7. Dấu chấm thay cho hai chấm: 10.30 hoặc 01.30.00
    if '.' in val:
        parts = val.split('.')
        try:
            if len(parts) == 3:
                return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
            elif len(parts) == 2 and len(parts[1]) == 2:
                return float(parts[0]) * 60 + float(parts[1])
        except ValueError:
            pass

    # 8. Dạng số thuần túy (giây)
    try:
        return float(val)
    except ValueError:
        return None
