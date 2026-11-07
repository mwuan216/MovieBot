import os
import shutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Tự động nạp cấu hình từ file .env nếu có
_env_path = os.path.join(BASE_DIR, ".env")
if os.path.exists(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip())
    except Exception:
        pass

API_ID = int(os.getenv("TELEGRAM_API_ID", "36456902"))
API_HASH = os.getenv("TELEGRAM_API_HASH", "4c43586f2c2eaa14f6e2d8e90b9cbf67")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8918652646:AAH_htJd3yoe35_2L3YWFdXtVLZ3PErKdec")

# Danh sách ID Telegram của Admin được phép dùng lệnh nhạy cảm (/anti, /clean, /dest...)
_raw_admins = os.getenv("ADMIN_USER_IDS", "")
ADMIN_USER_IDS = [int(x.strip()) for x in _raw_admins.split(",") if x.strip().isdigit()]

BOT_SESSION_NAME = os.getenv("BOT_SESSION_NAME", "my_bot_ui")
USERBOT_SESSION_NAME = os.getenv("USERBOT_SESSION_NAME", "my_movie_vault")

DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", os.path.join(BASE_DIR, "downloads"))
FFMPEG_TEMP_DIR = os.getenv("FFMPEG_TEMP_DIR", os.path.join(BASE_DIR, "ffmpeg_temp"))
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(FFMPEG_TEMP_DIR, exist_ok=True)

# Cross-platform ffmpeg/ffprobe: Check local project dir first, then system PATH
def _find_binary(name: str) -> str:
    # 1. Local executable with exact name or .exe
    for candidate in [os.path.join(BASE_DIR, name), os.path.join(BASE_DIR, f"{name}.exe")]:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK or os.R_OK):
            return candidate
    # 2. System PATH (Ubuntu: /usr/bin/ffmpeg, Windows: PATH env)
    which_path = shutil.which(name)
    if which_path:
        return which_path
    # 2.1 Check WinGet / LocalAppData on Windows
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            winget_pkgs = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
            if os.path.isdir(winget_pkgs):
                for root, dirs, files in os.walk(winget_pkgs):
                    if f"{name}.exe" in files:
                        p = os.path.join(root, f"{name}.exe")
                        if os.path.isfile(p):
                            return p
    # 3. Fallback to default
    return os.path.join(BASE_DIR, f"{name}.exe" if os.name == "nt" else name)

FFMPEG_PATH = _find_binary("ffmpeg")
FFPROBE_PATH = _find_binary("ffprobe")

CONTROL_GROUP_ID = int(os.getenv("CONTROL_GROUP_ID", "-1004495574377"))
MAX_SAFE_BYTES = int(os.getenv("MAX_SAFE_BYTES", str(1950 * 1024 * 1024)))

# Che do tai tuan tu chat che: Tai 1 -> Up xong -> Don dia -> Moi tai tap tiep theo
STRICT_SEQUENTIAL_MODE = os.getenv("STRICT_SEQUENTIAL_MODE", "true").lower() in ("true", "1", "yes")

API_SERVER_HOST = os.getenv("API_SERVER_HOST", "0.0.0.0")
API_SERVER_PORT = int(os.getenv("API_SERVER_PORT", "8088"))
