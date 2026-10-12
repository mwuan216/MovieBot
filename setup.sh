#!/bin/bash
set -e

echo "========================================================"
echo "        🚀 SETUP MOVIEBOT TỰ ĐỘNG (UBUNTU / LINUX)"
echo "========================================================"
echo ""

CURRENT_DIR="$(pwd)"
CURRENT_USER="$(whoami)"

# ----------------------------------------------------
# 🔍 1. KIỂM TRA MÔI TRƯỜNG & PHIÊN BẢN HIỆN TẠI (CHỐNG CONFLICT)
# ----------------------------------------------------
echo "🔍 [*] BƯỚC 1: KIỂM TRA MÔI TRƯỜNG HỆ THỐNG HIỆN TẠI..."
echo "  • Thư mục cài đặt: $CURRENT_DIR"
echo "  • Tài khoản chạy : $CURRENT_USER"

# Kiểm tra Python 3
if command -v python3 &>/dev/null; then
    PY_VER=$(python3 --version 2>&1)
    echo "  • [OK] Đã phát hiện: $PY_VER"
else
    echo "  • [!] Chưa có Python3. Sẽ được cài đặt bổ sung."
fi

# Kiểm tra FFmpeg
if command -v ffmpeg &>/dev/null; then
    FF_VER=$(ffmpeg -version 2>&1 | head -n 1)
    echo "  • [OK] Đã có FFmpeg: $FF_VER (Giữ nguyên, không cài đè)"
else
    echo "  • [!] Chưa có FFmpeg. Sẽ cài đặt gói hệ thống."
fi

# Kiểm tra Aria2
if command -v aria2c &>/dev/null; then
    ARIA_VER=$(aria2c --version 2>&1 | head -n 1)
    echo "  • [OK] Đã có Aria2: $ARIA_VER (Giữ nguyên, không cài đè)"
else
    echo "  • [!] Chưa có Aria2. Sẽ cài đặt gói hệ thống."
fi

# Kiểm tra Git
if command -v git &>/dev/null; then
    echo "  • [OK] Đã có Git."
fi

echo ""

# ----------------------------------------------------
# 📦 2. CÀI ĐẶT CÁC GÓI THIẾU (CHỈ CÀI NHỮNG GÓI CHƯA CÓ)
# ----------------------------------------------------
echo "📦 [*] BƯỚC 2: CẬP NHẬT CÁC GÓI CÒN THIẾU..."
PACKAGES_TO_INSTALL=()

command -v python3 &>/dev/null || PACKAGES_TO_INSTALL+=("python3")
dpkg -s python3-venv &>/dev/null || PACKAGES_TO_INSTALL+=("python3-venv")
dpkg -s python3-pip &>/dev/null || PACKAGES_TO_INSTALL+=("python3-pip")
command -v git &>/dev/null || PACKAGES_TO_INSTALL+=("git")
command -v ffmpeg &>/dev/null || PACKAGES_TO_INSTALL+=("ffmpeg")
command -v aria2c &>/dev/null || PACKAGES_TO_INSTALL+=("aria2")

if [ ${#PACKAGES_TO_INSTALL[@]} -gt 0 ]; then
    echo "  • Cần cài thêm: ${PACKAGES_TO_INSTALL[*]}"
    sudo apt update -y
    sudo apt install -y "${PACKAGES_TO_INSTALL[@]}"
else
    echo "  • [Tuyệt vời] Tất cả công cụ hệ thống cần thiết đã có sẵn. Bỏ qua bước cài đặt gói để tránh ảnh hưởng bot khác!"
fi

echo ""

# ----------------------------------------------------
# 🛡️ 3. MÔI TRƯỜNG ẢO VENV RIÊNG BIỆT (CÁCH LY HOÀN TOÀN)
# ----------------------------------------------------
echo "🛡️ [*] BƯỚC 3: THIẾT LẬP MÔI TRƯỜNG ẢO ĐỘC LẬP (VIRTUALENV)..."
echo "  • Thư mục venv: $CURRENT_DIR/venv"
echo "  • Lưu ý: Thư viện của MovieBot được cô lập 100% trong thư mục này, KHÔNG động chạm đến Python global hay bot khác!"

if [ ! -d "venv" ]; then
    echo "  • Đang khởi tạo venv độc lập..."
    python3 -m venv venv
else
    echo "  • [OK] Đã tồn tại venv riêng của MovieBot."
fi

# ----------------------------------------------------
# 📚 4. CÀI ĐẶT THƯ VIỆN BÊN TRONG VENV CỦA DỰ ÁN
# ----------------------------------------------------
echo "📚 [*] BƯỚC 4: CÀI ĐẶT DEPENDENCIES VÀO VENV RIÊNG..."
./venv/bin/python -m pip install --upgrade pip --quiet
./venv/bin/pip install -r requirements.txt --quiet

# ----------------------------------------------------
# 🌐 5. CÀI ĐẶT CHROMIUM CHO PLAYWRIGHT (ISOLATED)
# ----------------------------------------------------
echo "🌐 [*] BƯỚC 5: KIỂM TRA CHROMIUM BROWSER (CHO CÁC WEB CHẶN CLOUDFLARE)..."
./venv/bin/playwright install chromium
./venv/bin/playwright install-deps chromium 2>/dev/null || true

# ----------------------------------------------------
# ⚙️ 6. TỰ ĐỘNG TẠO FILE SERVICE SYSTEMD CHUẨN ĐƯỜNG DẪN HIỆN TẠI
# ----------------------------------------------------
echo "⚙️ [*] BƯỚC 6: TẠO CẤU HÌNH SYSTEMD TỰ ĐỘNG (MOVIEBOT.SERVICE)..."
cat <<EOF > moviebot.service
[Unit]
Description=MovieBot Telegram Downloader Service
After=network.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$CURRENT_DIR
ExecStart=$CURRENT_DIR/venv/bin/python main.py
Restart=always
RestartSec=5
StandardOutput=append:$CURRENT_DIR/bot_stdout.log
StandardError=append:$CURRENT_DIR/bot_stderr.log

[Install]
WantedBy=multi-user.target
EOF
echo "  • [OK] Đã sinh file moviebot.service khớp chính xác với user ($CURRENT_USER) và thư mục ($CURRENT_DIR) hiện tại."

echo ""
echo "========================================================"
echo "          🎉 CÀI ĐẶT HOÀN TẤT AN TOÀN & THÀNH CÔNG!"
echo "========================================================"
echo ""
echo "💡 Bạn có 2 lựa chọn để chạy bot:"
echo " 1. Chạy trực tiếp để đăng nhập Telegram lần đầu (nhập SĐT & OTP):"
echo "    ./venv/bin/python main.py"
echo ""
echo " 2. Chạy ngầm 24/7 bằng Systemd (sau khi đã đăng nhập):"
echo "    sudo cp moviebot.service /etc/systemd/system/"
echo "    sudo systemctl daemon-reload && sudo systemctl enable --now moviebot"
echo ""
read -p "Nhấn [Enter] để chạy thử và xác thực tài khoản Telegram ngay bây giờ..."

./venv/bin/python main.py
