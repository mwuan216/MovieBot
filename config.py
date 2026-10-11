import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

API_ID = int(os.getenv("TELEGRAM_API_ID", "36456902"))
API_HASH = os.getenv("TELEGRAM_API_HASH", "4c43586f2c2eaa14f6e2d8e90b9cbf67")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8918652646:AAH_htJd3yoe35_2L3YWFdXtVLZ3PErKdec")

DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
FFMPEG_TEMP_DIR = os.path.join(BASE_DIR, "ffmpeg_temp")

FFMPEG_PATH = os.path.join(BASE_DIR, "ffmpeg.exe")
FFPROBE_PATH = os.path.join(BASE_DIR, "ffprobe.exe")

CONTROL_GROUP_ID = int(os.getenv("CONTROL_GROUP_ID", "-1004495574377"))
MAX_SAFE_BYTES = int(os.getenv("MAX_SAFE_BYTES", str(1950 * 1024 * 1024)))
