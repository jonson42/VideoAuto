# Workspace Rules - VideoAuto

## Tự động push code lên Git sau khi sửa/tạo mã nguồn
- Sau khi hoàn tất việc tạo mới hoặc chỉnh sửa mã nguồn trong workspace này và đã kiểm tra code chạy/biên dịch không lỗi, hãy **tự động thực hiện theo skill [auto-git-push](.agents/skills/auto-git-push/SKILL.md)** để commit và push lên `origin main` (trừ khi người dùng yêu cầu rõ ràng là không push hoặc chỉ chỉnh sửa riêng file `config.json` chứa API key cá nhân).
- Luôn đảm bảo `config.json`, `.env`, `secrets/`, `output/`, `logs/`, `temp/`, `data/` và `.venv/` không bao giờ được commit lên Git.
