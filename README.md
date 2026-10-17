# 📖 HƯỚNG DẪN CÀI ĐẶT & SỬ DỤNG MOVIEBOT

Bot hỗ trợ chạy tự động trên cả **Windows** (Laptop, PC, Windows Server) và **Ubuntu / Debian** (Linux VPS).

---

## ⚡ CÀI ĐẶT 1-CLICK TỰ ĐỘNG

### 💻 1. Dành cho Windows (PC / Laptop / Windows VPS)

1. Clone hoặc tải project về máy:
   ```cmd
   git clone https://github.com/mwuan216/MovieBot.git tele_movie
   cd tele_movie
   ```
2. **Click đúp vào file `setup.bat`** để cài đặt tự động từ A-Z.
3. Nhập Số điện thoại Telegram và mã OTP xác thực lần đầu.
4. Những lần sau muốn bật bot, chỉ cần click đúp vào **`run.bat`**.

---

### 🐧 2. Dành cho Ubuntu / Linux VPS

1. Clone project về VPS:
   ```bash
   git clone https://github.com/mwuan216/MovieBot.git tele_movie
   cd tele_movie
   ```
2. **Chạy 1 lệnh duy nhất để cài đặt toàn bộ**:
   ```bash
   chmod +x setup.sh && ./setup.sh
   ```
3. Nhập Số điện thoại Telegram và mã OTP xác thực lần đầu.

*(Tùy chọn: Chạy ngầm 24/7 bằng Systemd)*:
```bash
sudo cp moviebot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now moviebot
```

---

## 🎮 DANH SÁCH LỆNH ĐIỀU KHIỂN

| Thao tác / Lệnh | Chức năng |
| :--- | :--- |
| **Gửi Link trực tiếp** | Tự động quét và hiển thị menu chọn tải thông minh (Video hoặc MP3 theo Mode) |
| `🎬 Movie Mode` / `🎵 MP3 Mode` | Chuyển đổi nhanh giữa chế độ tải Video đầy đủ hoặc chỉ tách Audio MP3 (192kbps) |
| `✂️ Cắt phân đoạn` | Tải nhanh phân đoạn tùy chọn (User click ✂️ -> chọn chất lượng -> nhập thời gian -> xử lý) |
| `/cut <start> <end> [quality]` | Cắt nhanh phân đoạn siêu tốc: `/cut 20p00 40p50 720`, `/cut 10:00 25:00 1080p`, `/cut 20p00-40p50 mp3` hoặc Reply thẳng `20p00 40p50 720` |
| `/queue` hoặc `/q` | Xem tiến trình tải và danh sách hàng đợi bất đồng bộ |
| `/cancel_1` hoặc Nút bấm | Hủy tác vụ đang tải |
| `/cancel_all` | Hủy toàn bộ hàng đợi |
| `/dest <me/ID_kênh>` | Chọn nơi lưu: `/dest me` (Saved Messages) hoặc `/dest -100xxxxxxxxxx` |
| `/sync_vid` | Đồng bộ / Forward video tự động từ kênh/topic cũ sang topic mới |
| `/status` | Kiểm tra tài nguyên máy (CPU, RAM, Ổ cứng) |
| `/clean` | Dọn rác và file tạm trong ổ đĩa |
| `/id` | Xem ID nhóm, kênh hoặc tài khoản |
| `/cookies` | Xem trạng thái kho Cookie vượt tường lửa |

---

## 🌟 TÍNH NĂNG NỔI BẬT GẦN ĐÂY

- 🚀 **Hàng đợi bất đồng bộ & Khử nghẽn RAM**: Xử lý mượt mà khi nhận liên tiếp nhiều link mà không gây đơ lag hay tràn bộ nhớ.
- 🎵 **Chế độ MP3 chuyên sâu**:
  - Tự động gán metadata ID3 (Title, Artist, Cover Art / Thumbnail).
  - Đặt tên file chuẩn (`file_name.mp3`) để khi lưu về điện thoại/máy tính giữ nguyên tên gốc, không bị Telegram đổi thành dãy số ngẫu nhiên.
- 🎬 **Chế độ Movie nâng cao**:
  - Lọc bỏ tự động các luồng rác/quảng cáo dung lượng nhỏ (< 10MB).
  - Đặt tên file video (`.mp4`) kèm thumbnail hiển thị trực quan và hỗ trợ streaming.
- ✂️ **Giao diện Cắt nhanh tối giản**: Tích hợp nút icon ✂️ trực tiếp trong danh sách luồng, thao tác mượt mà và trực quan.
- 📂 **Hỗ trợ Telegram Supergroup Forum & Topics**: Tùy biến linh hoạt lưu trữ video/audio vào từng Topic chuyên biệt.

---

## 🤖 DÙNG AI (ANTIGRAVITY) ĐỂ SỬA & UPDATE CODE TRỰC TIẾP TRÊN VPS

MovieBot được tích hợp sẵn cầu nối với **Google Antigravity Agentic AI**, cho phép bạn ra lệnh cho AI tự động sửa lỗi, thêm tính năng mới và tự khởi động lại bot ngay trên VPS (cả Windows lẫn Ubuntu).

### 🛠️ 1. Cài đặt Antigravity CLI trên Ubuntu VPS
Nếu bạn đang dùng Ubuntu / Linux VPS và muốn AI có thể code trực tiếp:
```bash
# Cài đặt Antigravity CLI trên Linux
curl -fsSL https://antigravity.google/install.sh | bash

# Đăng nhập tài khoản Google Antigravity
agy auth login
```

### 💬 2. Ra lệnh cho AI trực tiếp từ Telegram (`/anti`)
Bạn không cần phải mở Terminal SSH hay sửa code thủ công, chỉ cần gõ lệnh trong nhóm Telegram:

* **Thêm tính năng mới:**
  ```text
  /anti Thêm lệnh /ping để kiểm tra độ trễ mạng của VPS
  ```
* **Sửa lỗi / Tinh chỉnh:**
  ```text
  /anti Đọc file bot_runtime.log và sửa lỗi tải mp3 vừa xảy ra
  ```
* **Tối ưu tốc độ:**
  ```text
  /anti Tăng giới hạn tải đồng thời từ 2 luồng lên 3 luồng
  ```

**Quy trình AI tự động thực hiện:**
1. AI nhận lệnh và đọc toàn bộ codebase trên VPS.
2. AI viết code, sửa file và lưu lại.
3. Bot tự động biên dịch kiểm tra lỗi cú pháp (`py_compile`). Nếu an toàn, dịch vụ (`moviebot.service` hoặc `MovieBot`) sẽ **tự động khởi động lại trong 3 giây** để áp dụng tính năng mới!

---

## 🔒 LƯU Ý BẢO MẬT
* **File `*.session`**: Không chia sẻ ra ngoài vì chứa phiên đăng nhập tài khoản Telegram.
* **File `cookies.txt`**: Gửi file trực tiếp vào bot nếu tải ở web yêu cầu đăng nhập.
* **File `bot_runtime.log`**: Lưu 500 dòng log gần nhất để AI dễ dàng kiểm tra khi có lỗi.


