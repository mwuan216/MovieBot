# 📖 HƯỚNG DẪN SETUP & VẬN HÀNH MOVIEBOT (WINDOWS & UBUNTU / LINUX)

Dự án **MovieBot (Dual-Engine)** hỗ trợ chạy mượt mà trên cả **Windows** (Laptop, PC, Windows Server VPS) và **Ubuntu / Debian** (Linux VPS).

---

## 🛠 1. YÊU CẦU HỆ THỐNG
* **Python**: `3.10` trở lên (Khuyên dùng `Python 3.11` hoặc `3.12`).
* **RAM**: Tối thiểu 1GB (Khuyên dùng 2GB+).
* **Disk**: Còn trống tối thiểu 5GB để lưu cache video.
* **Tài khoản Telegram**:
  * 1 Bot Token (tạo từ `@BotFather`).
  * 1 Tài khoản Telegram người dùng (lấy `api_id` và `api_hash` tại [my.telegram.org](https://my.telegram.org)).
  * ID nhóm quản lý / nhận thông báo (`CONTROL_GROUP_ID`).

---

## ⚡ CÀI ĐẶT NHANH NHẤT (1-CLICK SETUP)

### 💻 Trên Windows:
Chỉ cần tải/clone repo về và click đúp vào file:
```cmd
setup.bat
```
*(File này sẽ tự động: tạo venv, cài full thư viện `requirements.txt`, cài Playwright Chromium và chạy bot ngay lập tức).*

---

### 🐧 Trên Ubuntu / Linux VPS:
Chạy 1 dòng lệnh duy nhất trong thư mục dự án:
```bash
chmod +x setup.sh && ./setup.sh
```
*(Script sẽ tự động: cài FFmpeg, Aria2, Python venv, cài toàn bộ thư viện và khởi động bot).*

---

## 💻 2. CÀI ĐẶT THỦ CÔNG TRÊN WINDOWS

### Bước 1: Mở PowerShell và clone dự án
```powershell
git clone https://github.com/mwuan216/MovieBot.git tele_movie
cd tele_movie
```

### Bước 2: Tạo Virtual Environment & cài đặt thư viện
```powershell
python -m venv venv
.\venv\Scripts\pip install --upgrade pip
.\venv\Scripts\pip install -r requirements.txt
.\venv\Scripts\playwright install chromium
```

### Bước 3: Đăng nhập lần đầu & Chạy Bot
Lần đầu chạy, Pyrogram sẽ yêu cầu nhập số điện thoại và mã OTP gửi qua Telegram để lưu session cho Userbot:
```powershell
.\venv\Scripts\python main.py
```
*(Những lần sau chỉ cần click `run.bat` để chạy bot).*

### Bước 4 (Tùy chọn): Cài đặt chạy ngầm tự động 24/7 (Windows Service)
Sử dụng công cụ NSSM:
```powershell
# Tải nssm nếu chưa có hoặc dùng lệnh:
nssm install MovieBot "C:\Users\Administrator\Downloads\tele_movie\venv\Scripts\python.exe" "main.py"
nssm set MovieBot AppDirectory "C:\Users\Administrator\Downloads\tele_movie"
nssm set MovieBot AppStdout "C:\Users\Administrator\Downloads\tele_movie\bot_stdout.log"
nssm set MovieBot AppStderr "C:\Users\Administrator\Downloads\tele_movie\bot_stderr.log"
nssm start MovieBot
```

---

## 🐧 3. CÀI ĐẶT TRÊN UBUNTU / LINUX VPS

### Bước 1: Cài đặt các gói hệ thống cần thiết (FFmpeg, Aria2c)
```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip git ffmpeg aria2
```

### Bước 2: Clone dự án
```bash
git clone https://github.com/mwuan216/MovieBot.git tele_movie
cd tele_movie
```

### Bước 3: Tạo môi trường ảo & cài đặt thư viện
```bash
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# Cài đặt Playwright Chromium & dependencies hệ thống cho Linux
playwright install chromium
playwright install-deps
```

### Bước 4: Thiết lập biến môi trường (Environment Variables)
Bạn có thể cấu hình trực tiếp vào file `/etc/environment` hoặc export:
```bash
export TELEGRAM_API_ID="36456902"
export TELEGRAM_API_HASH="4c43586f2c2eaa14f6e2d8e90b9cbf67"
export TELEGRAM_BOT_TOKEN="8918652646:AAH_htJd3yoe35_2L3YWFdXtVLZ3PErKdec"
export CONTROL_GROUP_ID="-1004495574377"
```
*(Hoặc chỉnh sửa trực tiếp giá trị mặc định trong `config.py`)*.

### Bước 5: Chạy lần đầu để xác thực Telegram Userbot
```bash
python3 main.py
```
> Nhập số điện thoại (ví dụ: `+84xxxxxxxxx`), nhập OTP và mật khẩu 2FA (nếu có). Sau khi tạo thành công file `.session`, bạn có thể bấm `Ctrl + C` để dừng.

### Bước 6: Cấu hình chạy nền tự động 24/7 bằng Systemd Service
Tạo file service:
```bash
sudo nano /etc/systemd/system/moviebot.service
```

Dán nội dung sau vào file (thay đổi `root` hoặc username của bạn, và đúng đường dẫn thư mục):
```ini
[Unit]
Description=MovieBot Telegram Downloader Service
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/tele_movie
ExecStart=/root/tele_movie/venv/bin/python main.py
Restart=always
RestartSec=5
StandardOutput=append:/root/tele_movie/bot_stdout.log
StandardError=append:/root/tele_movie/bot_stderr.log

[Install]
WantedBy=multi-user.target
```

Kích hoạt và khởi động service:
```bash
sudo systemctl daemon-reload
sudo systemctl enable moviebot
sudo systemctl start moviebot

# Kiểm tra trạng thái
sudo systemctl status moviebot
```

Xem log theo thời gian thực:
```bash
journalctl -u moviebot -f
```

---

## ⚙️ 4. TÍNH NĂNG & DANH SÁCH LỆNH ĐIỀU KHIỂN

| Lệnh | Ý nghĩa |
| :--- | :--- |
| **Gửi Link trực tiếp** | Tự động quét và hiển thị menu chọn tải độ phân giải (720p, 480p, 360p, MP3) |
| `/cut <start> <end>` | Chọn tải nhanh đoạn video mong muốn (Ví dụ: `/cut 10:00 25:00` hoặc `/cut 1h15m 1h45m`) |
| `/queue` hoặc `/q` | Xem danh sách các tác vụ đang tải và hàng đợi |
| `/cancel_1` hoặc nút bấm | Hủy tác vụ cụ thể đang chạy |
| `/cancel_all` | Hủy toàn bộ hàng đợi tải |
| `/dest <ID/me>` | Chọn nơi lưu phim: `/dest me` (Saved Messages) hoặc `/dest -100xxxxxxxxxx` (Kênh riêng) |
| `/status` | Kiểm tra tài nguyên VPS (CPU, RAM, Ổ cứng còn trống) |
| `/clean` | Dọn dẹp nhanh các file tạm trong ổ cứng |
| `/id` | Lấy nhanh ID nhóm, kênh hoặc user |
| `/cookies` | Quản lý Cookie Vault để tải các trang giới hạn |

---

## 🔒 5. BẢO MẬT & LƯU Ý KHI CHUYỂN MÁY
* **File `.session`**: Tuyệt đối **không** chia sẻ các file `*.session` ra bên ngoài vì đây là quyền truy cập tài khoản Telegram của bạn.
* **File `cookies.txt`**: Nếu tải video ở các trang chặn IP hoặc yêu cầu tài khoản, gửi file `cookies.txt` trực tiếp vào khung chat của bot để nạp tự động.

