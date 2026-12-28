"""
telegram_fb_bot.py - Bot Telegram tương tác lắng nghe nút bấm đăng / hẹn giờ đăng
từng video bạn chọn lên Facebook Page (Reels / Video) qua Meta Graph API.

Hoạt động với CẢ video do GitHub Actions gửi về:
  - Khi bạn bấm nút dưới bất kỳ video nào trong Telegram:
    * 🚀 Đăng FB ngay       -> Tải video từ Telegram & đăng ngay lên Facebook Page.
    * ⏱ +30 phút / +1 giờ   -> Hẹn giờ đăng gốc của Facebook (Facebook tự đăng đúng giờ).
    * 🌙 21:00 hôm nay      -> Hẹn đăng lúc 21:00 giờ Việt Nam.
    * ⏰ Nhập giờ đăng FB   -> Nhập giờ bất kỳ (VD: 20:45 hoặc 28/12 07:30) để Facebook tự đăng.
    * ⏭ Bỏ qua video này    -> Ẩn nút bấm, không đăng.

Chạy bằng:
  python telegram_fb_bot.py
  (hoặc bấm đúp Chay_Bot_Dang_FB.bat)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from uploader import VideoUploader

logger = logging.getLogger("telegram_fb_bot")


def _load_config(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    if not path.is_file():
        example_path = path.with_name("config.example.json")
        if example_path.is_file():
            shutil.copyfile(example_path, path)
        else:
            return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _setup_logging(log_dir: str | Path) -> None:
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    fh = RotatingFileHandler(
        log_path / "telegram_fb_bot.log",
        maxBytes=3 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(ch)
    root.addHandler(fh)

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
MIN_SCHEDULE_LEAD_SECONDS = 11 * 60  # Meta yêu cầu hẹn trước tối thiểu 10 phút
MAX_SCHEDULE_LEAD_SECONDS = 29 * 24 * 3600  # Meta cho phép tối đa 29 ngày


def extract_caption_from_package_text(msg_text: str) -> str:
    """Trích xuất đúng đoạn Caption & Hashtag từ tin nhắn Gói đăng bài Telegram."""
    if not msg_text:
        return ""
    # Khớp đoạn giữa "Caption & Hashtag:" và mục kế tiếp (🏷 / 💬 / 🔗)
    match = re.search(
        r"Caption\s*&\s*Hashtag:\s*\n(.+?)(?:\n\s*\n\s*[🏷💬🔗]|\Z)",
        msg_text,
        re.DOTALL,
    )
    if match:
        return match.group(1).strip()

    # Fallback: lấy Title nếu không khớp format chuẩn
    title_match = re.search(r"Title:\s*\n(.+?)(?:\n\s*\n|\Z)", msg_text, re.DOTALL)
    if title_match:
        return title_match.group(1).strip()
    return msg_text[:1000].strip()


def parse_vn_schedule_time(raw_text: str, now_vn: datetime | None = None) -> datetime:
    """
    Phân tích chuỗi giờ người dùng nhập trên Telegram theo múi giờ Việt Nam (UTC+7):
      - "21:30" hoặc "21h30" hoặc "21h" -> hôm nay (nếu đã qua giờ đó thì tự đẩy sang ngày mai)
      - "28/12 08:30" hoặc "28-12 08:30" -> ngày/tháng năm hiện tại
      - "2026-12-28 08:30" -> ngày giờ đầy đủ
      - "+45m" hoặc "+2h" -> cộng thêm phút/giờ từ hiện tại
    """
    now = now_vn or datetime.now(VN_TZ)
    s = raw_text.strip().lower()

    # Dạng tương đối: +30m / +2h
    rel = re.fullmatch(r"\+\s*(\d+)\s*(m|p|phut|phút|h|gio|giờ)", s)
    if rel:
        val = int(rel.group(1))
        unit = rel.group(2)
        delta = timedelta(hours=val) if unit.startswith(("h", "g")) else timedelta(minutes=val)
        return now + delta

    # Dạng đầy đủ: YYYY-MM-DD HH:MM
    full_iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2})[:h](\d{2})?", s)
    if full_iso:
        y, mo, d, hh, mm = (
            int(full_iso.group(1)),
            int(full_iso.group(2)),
            int(full_iso.group(3)),
            int(full_iso.group(4)),
            int(full_iso.group(5) or 0),
        )
        return datetime(y, mo, d, hh, mm, tzinfo=VN_TZ)

    # Dạng DD/MM HH:MM hoặc DD-MM HH:MM
    dm = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})\s+(\d{1,2})[:h](\d{2})?", s)
    if dm:
        d, mo, hh, mm = (
            int(dm.group(1)),
            int(dm.group(2)),
            int(dm.group(3)),
            int(dm.group(4) or 0),
        )
        dt = datetime(now.year, mo, d, hh, mm, tzinfo=VN_TZ)
        if dt < now - timedelta(days=1):
            dt = datetime(now.year + 1, mo, d, hh, mm, tzinfo=VN_TZ)
        return dt

    # Dạng HH:MM hoặc HHhMM hoặc HHh
    hm = re.fullmatch(r"(\d{1,2})[:h](\d{2})?", s)
    if hm:
        hh, mm = int(hm.group(1)), int(hm.group(2) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("Giờ phải từ 00:00 đến 23:59.")
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now + timedelta(minutes=10):
            dt += timedelta(days=1)
        return dt

    raise ValueError(
        "Không hiểu định dạng giờ. Hãy nhập dạng: 21:30, 28/12 08:30, hoặc +45m"
    )


class TelegramFacebookBot:
    """Bot lắng nghe nút bấm chọn video và đăng/hẹn giờ lên Facebook Page (local & GitHub Actions)."""

    def __init__(
        self,
        config_path: str | Path = "config.json",
        state_path: str | Path = "data/telegram_bot_state.json",
        synchronous: bool = False,
    ) -> None:
        self.config_path = Path(config_path)
        self.state_path = Path(state_path)
        self.synchronous = synchronous
        self.config = _load_config(self.config_path)
        tg_cfg = self.config.get("telegram", {})

        self.bot_token: str = (
            os.getenv("TELEGRAM_BOT_TOKEN") or str(tg_cfg.get("bot_token", ""))
        ).strip()
        self.allowed_chat_id: str = (
            os.getenv("TELEGRAM_CHAT_ID") or str(tg_cfg.get("chat_id", ""))
        ).strip()

        if not self.bot_token or "YOUR_TELEGRAM_BOT_TOKEN" in self.bot_token:
            raise ValueError("Chưa cấu hình TELEGRAM_BOT_TOKEN trong config.json hoặc biến môi trường.")

        self.api_base = f"https://api.telegram.org/bot{self.bot_token}"
        self.file_base = f"https://api.telegram.org/file/bot{self.bot_token}"
        self.offset = 0
        # Lưu phiên đang chờ người dùng nhập giờ: chat_id -> {file_id, caption, pkg_msg_id}
        self.pending_schedule: dict[str, dict[str, Any]] = {}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.offset = int(data.get("offset", 0) or 0)
            pending = data.get("pending_schedule") or {}
            if isinstance(pending, dict):
                self.pending_schedule = pending
            logger.info(
                "Đã nạp trạng thái bot: offset=%d, pending_schedule=%d",
                self.offset,
                len(self.pending_schedule),
            )
        except Exception as exc:
            logger.warning("Không đọc được state bot (%s): %s", self.state_path, exc)

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "offset": self.offset,
                "pending_schedule": self.pending_schedule,
                "updated_at": datetime.now(VN_TZ).isoformat(),
            }
            self.state_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning("Không lưu được state bot (%s): %s", self.state_path, exc)

    def _dispatch_publish(
        self,
        chat_id: str,
        pkg_msg_id: int,
        file_id: str,
        caption: str,
        scheduled_dt: datetime | None,
    ) -> None:
        if self.synchronous:
            self._publish_job(chat_id, pkg_msg_id, file_id, caption, scheduled_dt)
        else:
            threading.Thread(
                target=self._publish_job,
                args=(chat_id, pkg_msg_id, file_id, caption, scheduled_dt),
                daemon=True,
            ).start()

    def _tg_post(self, method: str, data: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
        resp = requests.post(f"{self.api_base}/{method}", data=data, timeout=timeout)
        return resp.json()

    def _answer_callback(self, callback_id: str, text: str = "", show_alert: bool = False) -> None:
        try:
            self._tg_post(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback_id,
                    "text": text[:200],
                    "show_alert": "true" if show_alert else "false",
                },
                timeout=15,
            )
        except Exception:
            pass

    def _send_text(
        self,
        chat_id: str,
        text: str,
        reply_to_message_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = str(reply_to_message_id)
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        self._tg_post("sendMessage", payload)

    def _clear_buttons(self, chat_id: str, message_id: int) -> None:
        try:
            self._tg_post(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": str(message_id),
                    "reply_markup": json.dumps({"inline_keyboard": []}),
                },
                timeout=15,
            )
        except Exception:
            pass

    def _download_telegram_video(self, file_id: str) -> Path:
        info = self._tg_post("getFile", {"file_id": file_id}, timeout=30)
        if not info.get("ok") or not info.get("result", {}).get("file_path"):
            desc = str(info.get("description") or info)
            if "file is too big" in desc.lower():
                raise RuntimeError(
                    "File video vượt quá giới hạn tải về 20 MB của Telegram Bot API (getFile). "
                    "Hãy hạ VIDEO_BITRATE xuống khoảng 2200k để video dưới 20 MB."
                )
            raise RuntimeError(f"Không lấy được đường dẫn file từ Telegram: {desc}")
        file_path = info["result"]["file_path"]
        download_url = f"{self.file_base}/{file_path}"

        tmp_file = Path(tempfile.gettempdir()) / f"tg_fb_{int(time.time())}.mp4"
        with requests.get(download_url, stream=True, timeout=180) as r:
            r.raise_for_status()
            with open(tmp_file, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
        return tmp_file

    def _publish_job(
        self,
        chat_id: str,
        pkg_msg_id: int,
        file_id: str,
        caption: str,
        scheduled_dt: datetime | None,
    ) -> None:
        """Tải video từ Telegram và đăng/hẹn giờ lên Facebook Page trên luồng nền."""
        tmp_video: Path | None = None
        try:
            # Reload config mới nhất để nhận ngay token mới nếu bạn vừa cập nhật config.json
            cfg = _load_config(self.config_path)
            uploader = VideoUploader(cfg)

            if scheduled_dt is not None:
                now = datetime.now(VN_TZ)
                lead = (scheduled_dt - now).total_seconds()
                if lead < MIN_SCHEDULE_LEAD_SECONDS:
                    self._send_text(
                        chat_id,
                        "⚠️ Facebook yêu cầu hẹn giờ trước ít nhất <b>10 phút</b> so với hiện tại. Hãy chọn giờ muộn hơn nhé!",
                        reply_to_message_id=pkg_msg_id,
                    )
                    return
                if lead > MAX_SCHEDULE_LEAD_SECONDS:
                    self._send_text(
                        chat_id,
                        "⚠️ Facebook chỉ cho phép hẹn giờ tối đa <b>29 ngày</b> tới.",
                        reply_to_message_id=pkg_msg_id,
                    )
                    return
                sched_ts = int(scheduled_dt.timestamp())
                when_str = scheduled_dt.strftime("%H:%M ngày %d/%m/%Y")
                self._send_text(
                    chat_id,
                    f"⏳ Đang tải video & đặt lịch đăng Facebook Reels lúc <b>{when_str}</b>...",
                    reply_to_message_id=pkg_msg_id,
                )
            else:
                sched_ts = None
                when_str = ""
                self._send_text(
                    chat_id,
                    "⏳ Đang tải video & đăng ngay lên Facebook Reels...",
                    reply_to_message_id=pkg_msg_id,
                )

            tmp_video = self._download_telegram_video(file_id)
            res = uploader.upload_to_facebook(
                video_path=tmp_video,
                caption=caption,
                scheduled_publish_time=sched_ts,
            )

            if res.success:
                self._clear_buttons(chat_id, pkg_msg_id)
                if scheduled_dt is not None:
                    self._send_text(
                        chat_id,
                        f"✅ <b>ĐÃ HẸN GIỜ ĐĂNG FACEBOOK REELS THÀNH CÔNG!</b>\n"
                        f"🗓 Thời gian đăng: <b>{when_str}</b>\n"
                        f"🆔 Video ID: <code>{res.post_id}</code>\n"
                        f"<i>Facebook sẽ tự động đăng đúng giờ kể cả khi tắt máy tính.</i>",
                        reply_to_message_id=pkg_msg_id,
                    )
                else:
                    self._send_text(
                        chat_id,
                        f"✅ <b>ĐÃ ĐĂNG FACEBOOK REELS THÀNH CÔNG!</b>\n"
                        f"🆔 Video ID: <code>{res.post_id}</code>",
                        reply_to_message_id=pkg_msg_id,
                    )
            else:
                self._send_text(
                    chat_id,
                    f"❌ <b>Đăng Facebook thất bại:</b>\n<code>{res.message}</code>",
                    reply_to_message_id=pkg_msg_id,
                )
        except Exception as exc:
            logger.exception("Lỗi xử lý đăng Facebook từ Telegram: %s", exc)
            self._send_text(
                chat_id,
                f"❌ <b>Có lỗi khi đăng Facebook:</b>\n<code>{exc}</code>",
                reply_to_message_id=pkg_msg_id,
            )
        finally:
            if tmp_video and tmp_video.exists():
                try:
                    tmp_video.unlink()
                except OSError:
                    pass

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb.get("id", "")
        data = str(cb.get("data", ""))
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        pkg_msg_id = int(msg.get("message_id", 0))

        if self.allowed_chat_id and chat_id != self.allowed_chat_id:
            self._answer_callback(cb_id, "Bạn không có quyền điều khiển bot này.", show_alert=True)
            return

        if not data.startswith("fb:"):
            self._answer_callback(cb_id)
            return

        action = data.split(":", 1)[1]
        if action == "skip":
            self._clear_buttons(chat_id, pkg_msg_id)
            self._answer_callback(cb_id, "Đã bỏ qua video này!")
            self._send_text(chat_id, "⏭ Đã bỏ qua video này.", reply_to_message_id=pkg_msg_id)
            return

        replied = msg.get("reply_to_message") or {}
        video_obj = replied.get("video") or replied.get("document")
        if not video_obj or not video_obj.get("file_id"):
            self._answer_callback(
                cb_id,
                "Không tìm thấy file video gốc gắn với tin nhắn này.",
                show_alert=True,
            )
            return

        file_id = str(video_obj["file_id"])
        caption = extract_caption_from_package_text(str(msg.get("text", "")))

        if action == "sched":
            self.pending_schedule[chat_id] = {
                "file_id": file_id,
                "caption": caption,
                "pkg_msg_id": pkg_msg_id,
            }
            self._answer_callback(cb_id, "Hãy nhập giờ muốn đăng!")
            self._send_text(
                chat_id,
                "⏰ <b>Nhập giờ bạn muốn đăng video này lên Facebook (giờ VN):</b>\n"
                "• <code>21:30</code> (hôm nay, nếu qua giờ sẽ tự sang ngày mai)\n"
                "• <code>28/12 08:30</code> (ngày/tháng + giờ)\n"
                "• <code>+45m</code> hoặc <code>+2h</code> (sau 45 phút / 2 giờ)\n\n"
                "<i>Gửi <code>huy</code> để hủy.</i>",
                reply_to_message_id=pkg_msg_id,
                reply_markup={"force_reply": True, "selective": True},
            )
            return

        now = datetime.now(VN_TZ)
        scheduled_dt: datetime | None = None
        if action == "now":
            scheduled_dt = None
            self._answer_callback(cb_id, "Đang đăng ngay lên Facebook...")
        elif action == "delay30":
            scheduled_dt = now + timedelta(minutes=30)
            self._answer_callback(cb_id, "Đang hẹn đăng sau 30 phút...")
        elif action == "delay60":
            scheduled_dt = now + timedelta(hours=1)
            self._answer_callback(cb_id, "Đang hẹn đăng sau 1 giờ...")
        elif action == "at21":
            target = now.replace(hour=21, minute=0, second=0, microsecond=0)
            if target <= now + timedelta(minutes=15):
                target += timedelta(days=1)
            scheduled_dt = target
            self._answer_callback(cb_id, f"Đang hẹn đăng lúc {target.strftime('%H:%M %d/%m')}...")
        else:
            self._answer_callback(cb_id)
            return

        self._dispatch_publish(chat_id, pkg_msg_id, file_id, caption, scheduled_dt)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = str(msg.get("text") or "").strip()
        if not text:
            return
        if self.allowed_chat_id and chat_id != self.allowed_chat_id:
            return

        if text.lower() in ("/status", "/start"):
            cfg = _load_config(self.config_path)
            fb = cfg.get("upload", {}).get("facebook", {})
            page_id = os.getenv("FACEBOOK_PAGE_ID") or fb.get("page_id", "")
            has_page = bool(page_id and "YOUR_FACEBOOK_PAGE_ID" not in page_id)
            token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN") or fb.get("page_access_token", "")
            has_token = bool(token and "YOUR_FACEBOOK_PAGE_ACCESS_TOKEN" not in token)
            self._send_text(
                chat_id,
                f"🐧 <b>Bot Đăng Facebook đang hoạt động!</b>\n"
                f"• Page ID: {'✅ ' + page_id if has_page else '❌ Chưa điền'}\n"
                f"• Page Token: {'✅ Đã cấu hình' if has_token else '❌ Chưa điền'}\n\n"
                f"Hãy bấm nút <b>🚀 Đăng FB ngay</b> hoặc <b>⏰ Nhập giờ đăng FB...</b> dưới bất kỳ video nào để đăng!",
            )
            return

        if chat_id in self.pending_schedule:
            if text.lower() in ("huy", "hủy", "cancel", "/cancel"):
                self.pending_schedule.pop(chat_id, None)
                self._send_text(chat_id, "Đã hủy hẹn giờ đăng.")
                return

            try:
                scheduled_dt = parse_vn_schedule_time(text)
            except ValueError as exc:
                self._send_text(chat_id, f"⚠️ {exc}")
                return

            job = self.pending_schedule.pop(chat_id)
            self._save_state()
            self._dispatch_publish(
                chat_id,
                job["pkg_msg_id"],
                job["file_id"],
                job["caption"],
                scheduled_dt,
            )

    def process_update(self, update: dict[str, Any]) -> None:
        """Xử lý 1 bản ghi update từ Telegram (dùng chung cho polling & repository_dispatch)."""
        if "update_id" in update:
            next_offset = int(update["update_id"]) + 1
            if next_offset > self.offset:
                self.offset = next_offset
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
        elif "message" in update:
            self._handle_message(update["message"])
        self._save_state()

    def run_once(self, max_batches: int = 10) -> int:
        """
        Chế độ chạy 1 lượt (dùng cho GitHub Actions):
        Rút toàn bộ nút bấm / tin nhắn đang chờ trên Telegram, xử lý đồng bộ rồi lưu state và thoát.
        """
        processed = 0
        for _ in range(max_batches):
            resp = requests.get(
                f"{self.api_base}/getUpdates",
                params={
                    "offset": self.offset,
                    "timeout": 0,
                    "limit": 50,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                },
                timeout=30,
            ).json()
            if not resp.get("ok"):
                err = str(resp.get("description") or resp)
                if "webhook" in err.lower():
                    logger.warning(
                        "Bot đang gắn Webhook nên không dùng được getUpdates: %s", err
                    )
                else:
                    logger.error("Telegram getUpdates lỗi: %s", err)
                break

            updates = resp.get("result") or []
            if not updates:
                break

            for update in updates:
                self.process_update(update)
                processed += 1

        self._save_state()
        logger.info("Hoàn tất phiên --once: đã xử lý %d sự kiện Telegram.", processed)
        return processed

    def run_forever(self) -> None:
        logger.info("=" * 60)
        logger.info("BOT TELEGRAM -> FACEBOOK ĐANG CHẠY (Chat ID cho phép: %s)", self.allowed_chat_id)
        logger.info("Bấm nút dưới bất kỳ video nào trên Telegram để đăng/hẹn giờ FB!")
        logger.info("=" * 60)

        while True:
            try:
                resp = requests.get(
                    f"{self.api_base}/getUpdates",
                    params={
                        "offset": self.offset,
                        "timeout": 25,
                        "allowed_updates": json.dumps(["message", "callback_query"]),
                    },
                    timeout=35,
                ).json()
                if not resp.get("ok"):
                    time.sleep(3)
                    continue

                for update in resp.get("result", []):
                    self.process_update(update)
            except KeyboardInterrupt:
                logger.info("Đã dừng Bot Telegram -> Facebook.")
                break
            except Exception as exc:
                logger.warning("Lỗi polling Telegram (thử lại sau 3s): %s", exc)
                time.sleep(3)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bot Telegram lắng nghe nút bấm đăng / hẹn giờ Facebook Reels."
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Đường dẫn file cấu hình (mặc định: config.json).",
    )
    parser.add_argument(
        "--state-file",
        default="data/telegram_bot_state.json",
        help="File lưu offset & trạng thái hẹn giờ (mặc định: data/telegram_bot_state.json).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Chạy 1 lượt rút hết nút bấm đang chờ trên Telegram rồi thoát (cho GitHub Actions).",
    )
    parser.add_argument(
        "--update-env",
        default="",
        help="Tên biến môi trường chứa JSON 1 Telegram update (cho GitHub Actions repository_dispatch).",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    cfg = _load_config(args.config)
    _setup_logging(cfg.get("general", {}).get("log_dir", "logs"))

    if args.update_env:
        raw_json = os.getenv(args.update_env, "").strip()
        if not raw_json:
            logger.warning("Biến môi trường %s rỗng -> không có update để xử lý.", args.update_env)
            return
        update = json.loads(raw_json)
        bot = TelegramFacebookBot(
            config_path=args.config,
            state_path=args.state_file,
            synchronous=True,
        )
        bot.process_update(update)
        return

    if args.once:
        bot = TelegramFacebookBot(
            config_path=args.config,
            state_path=args.state_file,
            synchronous=True,
        )
        bot.run_once()
        return

    bot = TelegramFacebookBot(
        config_path=args.config,
        state_path=args.state_file,
        synchronous=False,
    )
    bot.run_forever()


if __name__ == "__main__":
    main()
