---
name: auto-git-push
description: >-
  Automatically verifies modified code, checks that no secrets or runtime artifacts
  are staged, commits with a clear message, and pushes changes to the remote Git
  repository (origin main) right after finishing code edits or creating new code.
  Use this skill whenever code changes are completed in this workspace or when the
  user asks to push code to Git.
---

# Auto Git Push Workflow

Thực hiện quy trình này sau khi tạo mới hoặc chỉnh sửa mã nguồn xong để đưa code lên GitHub an toàn, không lộ API key/token.

## Các bước thực hiện

### 1. Kiểm tra mã nguồn trước khi commit
- Nếu có sửa file `.py`, chạy kiểm tra cú pháp bằng Python trong `.venv` (hoặc `python`):
  ```powershell
  .\.venv\Scripts\python.exe -m py_compile <cac_file_py_da_sua>
  ```
- Nếu có sửa `config.example.json` hoặc file JSON khác, kiểm tra JSON hợp lệ trước khi commit.

### 2. Kiểm tra an toàn & chống lộ bí mật (BẮT BUỘC)
Chạy `git status -uall` và kiểm tra danh sách file thay đổi:
- **TUYỆT ĐỐI KHÔNG** commit hoặc push các file/thư mục nhạy cảm hoặc file tạm sau:
  - `config.json`, `.env`, `secrets/`, `*.key`, `*cookies*.json`
  - `.venv/`, `venv/`, `__pycache__/`, `output/`, `temp/`, `logs/`, `data/`
- Nếu phát hiện bất kỳ API key, token, hoặc mật khẩu thật nào trong diff (`git diff`), phải dừng lại và gỡ khỏi file theo dõi (chỉ giữ giá trị mẫu trong `config.example.json`).

### 3. Commit & Push lên GitHub
- Nếu không có thay đổi nào cần commit (`git status` sạch), bỏ qua bước commit/push.
- Stage đúng các file mã nguồn hợp lệ (tránh `git add -A` mù quáng nếu có file rác chưa nằm trong `.gitignore`), tạo commit với thông điệp rõ ràng, ngắn gọn, rồi push lên nhánh hiện tại (mặc định `origin main`):
  ```powershell
  git add <cac_file_hop_le>
  git commit -m "<mo ta ngan gon thay doi>"
  git push origin main
  ```
- Lưu ý trên Windows PowerShell 5.1: dùng `;` và kiểm tra `$LASTEXITCODE` (không dùng `&&`).

### 4. Xác nhận kết quả
- Kiểm tra lại bằng `git status -s` và `git log -n 1 --oneline` để đảm bảo push thành công và working tree sạch.
- Báo lại mã commit ngắn gọn và danh sách file đã push cho người dùng.
