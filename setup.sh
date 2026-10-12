#!/bin/bash
set -e

echo "========================================================"
echo "        🚀 SETUP MOVIEBOT TỰ ĐỘNG (UBUNTU / LINUX)"
echo "========================================================"
echo ""

# 1. Cài đặt các gói hệ thống cần thiết (FFmpeg, Aria2, Python3 venv)
echo "[*] Đang cập nhật hệ thống và cài đặt FFmpeg, Aria2..."
sudo apt update -y
sudo apt install -y python3 python3-venv python3-pip git ffmpeg aria2

# 2. Tạo môi trường ảo venv
if [ ! -d "venv" ]; then
    echo "[*] Đang tạo môi trường ảo Python venv..."
    python3 -m venv venv
else
    echo "[OK] Đã có thư mục venv."
fi

# 3. Kích hoạt venv và cài đặt dependencies
echo "[*] Đang cài đặt các thư viện Python..."
./venv/bin/python -m pip install --upgrade pip --quiet
./venv/bin/pip install -r requirements.txt --quiet

# 4. Cài đặt Chromium & dependencies cho Playwright
echo "[*] Đang cài đặt trình duyệt Chromium cho Playwright..."
./venv/bin/playwright install chromium
./venv/bin/playwright install-deps chromium || true

echo ""
echo "========================================================"
echo "          🎉 CÀI ĐẶT HOÀN TẤT THÀNH CÔNG!"
echo "========================================================"
echo ""
echo "[*] Bot sẽ chạy ngay bây giờ để xác thực Telegram Userbot lần đầu."
echo "[*] Hãy nhập Số điện thoại (+84...) và mã OTP Telegram gửi về."
echo ""
read -p "Nhấn [Enter] để bắt đầu chạy Bot..."

./venv/bin/python main.py

