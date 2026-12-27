"""
telegram_notifier.py - Module gửi video đã dựng kèm đầy đủ Title, Caption,
Hashtag, 3 Chủ đề Facebook Reels và Bình luận ghim gợi ý qua Telegram Bot API.

Cấu hình qua biến môi trường (khuyên dùng cho GitHub Actions / Cloud):
  - TELEGRAM_BOT_TOKEN
  - TELEGRAM_CHAT_ID
Hoặc trong config.json mục "telegram".
"""

from __future__ import annotations

import html
import json
import logging
import os
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

# Giới hạn tối đa của Telegram Bot API cho sendVideo là 50 MB
TELEGRAM_MAX_VIDEO_BYTES = 49 * 1024 * 1024


class TelegramNotifier:
    """Gửi video MP4 và gói metadata copy-nhanh về Telegram chat/group/channel."""

    def __init__(self, config: dict[str, Any]) -> None:
        tg_cfg = config.get("telegram", {})
        self.enabled: bool = bool(tg_cfg.get("enabled", False))
        self.bot_token: str = (
            os.getenv("TELEGRAM_BOT_TOKEN")
            or str(tg_cfg.get("bot_token", ""))
        ).strip()
        self.chat_id: str = (
            os.getenv("TELEGRAM_CHAT_ID")
            or str(tg_cfg.get("chat_id", ""))
        ).strip()

    def is_configured(self) -> bool:
        return bool(
            self.bot_token
            and "YOUR_TELEGRAM_BOT_TOKEN" not in self.bot_token
            and self.chat_id
            and "YOUR_TELEGRAM_CHAT_ID" not in self.chat_id
        )

    def _safe_error(self, text: str) -> str:
        if self.bot_token:
            return text.replace(self.bot_token, "***")
        return text

    def send_message(
        self,
        text: str,
        parse_mode: str = "HTML",
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        if not self.is_configured():
            logger.warning("Chưa cấu hình TELEGRAM_BOT_TOKEN hoặc TELEGRAM_CHAT_ID.")
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text[:4096],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = str(reply_to_message_id)
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        try:
            resp = requests.post(url, data=payload, timeout=30)
            data = resp.json()
            if resp.status_code != 200 or not data.get("ok"):
                logger.error(
                    "Telegram sendMessage lỗi: %s",
                    self._safe_error(str(data)),
                )
                return False
            return True
        except Exception as exc:
            logger.error("Telegram sendMessage thất bại: %s", self._safe_error(str(exc)))
            return False

    def send_video_package(
        self,
        video_path: Path,
        platform: str,
        title: str,
        full_caption: str,
        topic: str = "",
        facebook_topics: list[str] | None = None,
        pinned_comment: str = "",
        article_url: str = "",
        duration: float = 0.0,
        resolution: str = "1080x1920",
    ) -> bool:
        """
        Gửi 1 video MP4 kèm 1 tin nhắn copy-nhanh chứa Title, Caption, Hashtag,
        3 Chủ đề gắn Facebook Reels và Bình luận ghim gợi ý.
        """
        if not self.is_configured():
            logger.warning(
                "Bỏ qua gửi Telegram: chưa điền TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID."
            )
            return False

        if not video_path.is_file():
            logger.error("Không tìm thấy file video để gửi Telegram: %s", video_path)
            return False

        file_size = video_path.stat().st_size
        size_mb = file_size / (1024 * 1024)
        if file_size > TELEGRAM_MAX_VIDEO_BYTES:
            logger.error(
                "File video %s nặng %.1f MB vượt giới hạn 50 MB của Telegram Bot API! "
                "Hãy giảm video.bitrate (VD: '5000k') để gửi qua Telegram.",
                video_path.name,
                size_mb,
            )
            self.send_message(
                f"⚠️ Video <b>{html.escape(video_path.name)}</b> nặng {size_mb:.1f} MB "
                f"(vượt giới hạn 50 MB của Telegram). Hãy hạ bitrate xuống <code>5000k</code>."
            )
            return False

        width, height = 1080, 1920
        if "x" in resolution:
            try:
                w_s, h_s = resolution.lower().split("x", 1)
                width, height = int(w_s), int(h_s)
            except ValueError:
                pass

        plat_label = "FACEBOOK REELS" if platform == "facebook" else "TIKTOK"
        short_caption = (
            f"🎬 <b>[{plat_label}]</b> {html.escape(title)}\n"
            f"🏷 Chủ đề: <b>{html.escape(topic or 'Tin tức & Thời sự')}</b> | ⏱ {int(round(duration))}s | 📦 {size_mb:.1f} MB"
        )

        url = f"https://api.telegram.org/bot{self.bot_token}/sendVideo"
        logger.info(
            "Đang gửi video [%s] (%.1f MB) qua Telegram...",
            plat_label,
            size_mb,
        )
        try:
            with open(video_path, "rb") as vf:
                resp = requests.post(
                    url,
                    data={
                        "chat_id": self.chat_id,
                        "caption": short_caption[:1024],
                        "parse_mode": "HTML",
                        "supports_streaming": "true",
                        "width": str(width),
                        "height": str(height),
                        "duration": str(max(1, int(round(duration)))),
                    },
                    files={"video": (video_path.name, vf, "video/mp4")},
                    timeout=180,
                )
            data = resp.json()
            if resp.status_code != 200 or not data.get("ok"):
                logger.error(
                    "Telegram sendVideo lỗi: %s",
                    self._safe_error(str(data)),
                )
                return False
            video_msg_id = data.get("result", {}).get("message_id")
        except Exception as exc:
            logger.error("Telegram sendVideo thất bại: %s", self._safe_error(str(exc)))
            return False

        # Gửi tin nhắn thứ 2 trả lời trực tiếp vào video (giúp Bot lấy được file_id khi bạn bấm nút!)
        topics_str = ", ".join(facebook_topics or ([topic] if topic else []))
        lines = [
            f"📋 <b>GÓI ĐĂNG BÀI [{plat_label}]</b>",
            "",
            "📝 <b>Title:</b>",
            f"<code>{html.escape(title)}</code>",
            "",
            "✍️ <b>Caption &amp; Hashtag:</b>",
            f"<code>{html.escape(full_caption)}</code>",
        ]
        if topics_str:
            lines.extend(
                [
                    "",
                    "🏷 <b>Chọn 3 Chủ đề Facebook Reels (Thêm chủ đề):</b>",
                    f"<code>{html.escape(topics_str)}</code>",
                ]
            )
        if pinned_comment:
            lines.extend(
                [
                    "",
                    "💬 <b>Bình luận ghim gợi ý (Tăng tương tác):</b>",
                    f"<code>{html.escape(pinned_comment)}</code>",
                ]
            )
        if article_url:
            lines.extend(["", f"🔗 Nguồn bài báo: {html.escape(article_url)}"])

        # Gắn nút bấm tương tác cho từng video để chọn video ưng ý -> Đăng ngay hoặc Hẹn giờ lên Facebook
        inline_keyboard = {
            "inline_keyboard": [
                [
                    {"text": "🚀 Đăng FB ngay", "callback_data": "fb:now"},
                    {"text": "⏰ Nhập giờ đăng FB...", "callback_data": "fb:sched"},
                ],
                [
                    {"text": "⏱ +30 phút", "callback_data": "fb:delay30"},
                    {"text": "⏱ +1 giờ", "callback_data": "fb:delay60"},
                    {"text": "🌙 21:00 hôm nay", "callback_data": "fb:at21"},
                ],
                [
                    {"text": "⏭ Bỏ qua video này", "callback_data": "fb:skip"},
                ],
            ]
        }

        self.send_message(
            "\n".join(lines),
            parse_mode="HTML",
            reply_to_message_id=video_msg_id,
            reply_markup=inline_keyboard,
        )
        logger.info("Đã gửi video & gói đăng bài [%s] kèm nút đăng FB qua Telegram thành công!", plat_label)
        return True
