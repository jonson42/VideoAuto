# Auto News Video Studio 9:16 (TikTok / Facebook Reels)

Công cụ Python tự động tổng hợp tin tức báo chí Việt Nam (hoặc nhận trực tiếp link bài báo), viết kịch bản bản tin ngắn bằng AI (Gemini / OpenAI), tạo giọng đọc + phụ đề tiếng Việt bằng `edge-tts`, dựng video dọc 9:16 (`1080x1920`) bằng `MoviePy` + `Pillow`, và hỗ trợ hẹn giờ / tự động đăng lên TikTok & Facebook Reels.

## Tính năng chính
- **Tạo video hot từ Link bài báo**: Dán 1 hoặc nhiều đường link bất kỳ (VnExpress, Tuổi Trẻ, Dân Trí, Kenh14, CafeF...) và chọn phong cách kịch bản (`viral`, `news`, `story`).
- **Tự động quét RSS & chống trùng tin**: Lưu lịch sử URL bằng SQLite (`data/history.db`), tự tải 2–3 ảnh chất lượng cao trong bài.
- **AI biên tập kịch bản**: Hỗ trợ Google Gemini (`google-genai`) và OpenAI (`openai`).
- **Giọng đọc & Hardsub tiếng Việt**: Dùng `edge-tts` (`vi-VN-HoaiMyNeural` / `vi-VN-NamMinhNeural`), tự động tạo `.mp3` + `.srt` và đốt phụ đề nổi bật không cần ImageMagick.
- **Dựng video dọc 9:16**: Hiệu ứng Ken Burns (zoom/pan), chuyển cảnh crossfade, thanh tiêu đề tin nóng phía trên.
- **Giao diện Desktop (`gui_app.py`) & Hẹn giờ (`APScheduler`)**: Chạy nền theo khung giờ hàng ngày và quản lý danh sách video đã xuất.

## Cài đặt & Sử dụng nhanh (Windows)
1. Clone repository về máy:
   ```bash
   git clone https://github.com/jonson42/VideoAuto.git
   cd VideoAuto
   ```
2. Bấm đúp vào **`Mo_App.bat`** để tự động tạo môi trường ảo Python `.venv`, cài thư viện và mở giao diện App Desktop.
3. Trong App, mở tab **Cài Đặt Nhanh**, điền `Gemini API Key` hoặc `OpenAI API Key` rồi bấm **LƯU CÀI ĐẶT** (`config.json` được tự tạo từ `config.example.json` và không bị commit lên Git để bảo mật key).

### Hoặc chạy qua dòng lệnh
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy config.example.json config.json

# Mở giao diện App
python gui_app.py

# Hoặc chạy CLI tạo ngay 1 video (chỉ xuất ra output/)
python main.py --now --no-upload

# Hoặc tạo video trực tiếp từ 1 link bài báo
python main.py --url "https://vnexpress.net/..." --style viral --no-upload

# Chạy tự động theo lịch hàng ngày
python main.py
```
