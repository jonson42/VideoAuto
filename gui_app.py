"""
gui_app.py - Giao diện Desktop hiện đại (WebView2 / Neon Glassmorphism) cho
Auto News Video Studio 9:16 (TikTok / Facebook Reels).

Tính năng chính:
  1. Dán 1 hoặc nhiều link bài báo để tạo video hot ngay theo phong cách Viral/News/Story.
  2. Tự động quét RSS báo Việt Nam & dựng video ngay hoặc bật lịch chạy tự động hàng ngày.
  3. Quản lý danh sách video đã tạo, lịch sử xử lý SQLite, mở xem video, copy caption + hashtag.
  4. Chỉnh sửa & lưu trực tiếp cấu hình API Key, giọng đọc, khung giờ, nguồn RSS ngay trên app.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import webview
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)

from main import (
    load_config,
    run_custom_content_pipeline,
    run_pipeline,
    run_url_pipeline,
    setup_logging,
)

CONFIG_FILE = BASE_DIR / "config.json"
UI_HTML_FILE = BASE_DIR / "ui" / "index.html"


# =============================================================================
# Windows Clipboard Helper (Unicode UTF-16 safe, không mở cửa sổ console)
# =============================================================================

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _win_get_clipboard() -> str:
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_wchar_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

        if not user32.OpenClipboard(None):
            return ""
        try:
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            text = str(ptr) if ptr else ""
            kernel32.GlobalUnlock(handle)
            return text
        finally:
            user32.CloseClipboard()
    except Exception:
        return ""


def _win_set_clipboard(text: str) -> bool:
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p

        data = text.encode("utf-16-le") + b"\x00\x00"
        if not user32.OpenClipboard(None):
            return False
        try:
            user32.EmptyClipboard()
            h_mem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
            if not h_mem:
                return False
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                return False
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(h_mem)
            user32.SetClipboardData(_CF_UNICODETEXT, h_mem)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


class QueueLogHandler(logging.Handler):
    """Đẩy log Python sang hàng đợi để giao diện HTML đọc trực tiếp."""

    def __init__(self, log_queue: queue.Queue[dict[str, str]]) -> None:
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.log_queue.put({"level": record.levelname, "msg": msg})
        except Exception:
            pass


class StudioAPI:
    """Cầu nối Python ↔ JavaScript cho giao diện Auto News Video Studio 9:16."""

    def __init__(self) -> None:
        load_dotenv(BASE_DIR / ".env")
        self.config: dict[str, Any] = load_config(CONFIG_FILE)
        setup_logging(self.config.get("general", {}).get("log_dir", "logs"))

        self.log_queue: queue.Queue[dict[str, str]] = queue.Queue()
        self.toast_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._attach_gui_logger()

        self.state_lock = threading.Lock()
        self.is_running = False
        self.progress_pct = 0
        self.status_msg = "Sẵn sàng. Hãy dán link bài báo hoặc bấm Quét RSS để bắt đầu!"

        self.scheduler: BackgroundScheduler | None = None
        self.scheduler_active = False

        logging.getLogger("gui").info(
            "Auto News Video Studio 9:16 đã sẵn sàng (AI: %s / %s).",
            self.config.get("ai", {}).get("provider", "gemini"),
            self._current_model_name(),
        )

    def _attach_gui_logger(self) -> None:
        handler = QueueLogHandler(self.log_queue)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-7s | %(message)s",
                datefmt="%H:%M:%S",
            )
        )
        logging.getLogger().addHandler(handler)

    def _current_model_name(self) -> str:
        ai = self.config.get("ai", {})
        provider = str(ai.get("provider", "gemini")).lower()
        if provider == "openai":
            return str(ai.get("openai_model", "gpt-4o-mini"))
        return str(ai.get("gemini_model", "gemini-3.5-flash-lite"))

    def _get_output_dir(self) -> Path:
        out_dir = Path(self.config.get("general", {}).get("output_dir", "output"))
        if not out_dir.is_absolute():
            out_dir = BASE_DIR / out_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _get_db_path(self) -> Path:
        db_path = Path(self.config.get("general", {}).get("db_path", "data/history.db"))
        if not db_path.is_absolute():
            db_path = BASE_DIR / db_path
        return db_path

    def _set_progress(self, pct: int, msg: str) -> None:
        with self.state_lock:
            self.progress_pct = max(0, min(100, int(pct)))
            self.status_msg = str(msg)

    def _push_toast(
        self,
        msg: str,
        toast_type: str = "info",
        refresh_outputs: bool = False,
        switch_to: str | None = None,
    ) -> None:
        self.toast_queue.put(
            {
                "msg": msg,
                "type": toast_type,
                "refresh_outputs": refresh_outputs,
                "switch_to": switch_to,
            }
        )

    def _scheduler_label(self) -> str:
        if not self.scheduler_active or not self.scheduler:
            return "LỊCH TỰ ĐỘNG: ĐANG TẮT"
        jobs = self.scheduler.get_jobs()
        next_runs = [j.next_run_time for j in jobs if j.next_run_time]
        if next_runs:
            nearest = min(next_runs).strftime("%H:%M %d/%m")
            return f"LỊCH TỰ ĐỘNG: BẬT (Kế tiếp: {nearest})"
        return "LỊCH TỰ ĐỘNG: ĐANG CHẠY"

    def _count_outputs(self) -> int:
        try:
            return len(list(self._get_output_dir().glob("*.mp4")))
        except Exception:
            return 0

    def _validate_api_key_ready(self) -> tuple[bool, str]:
        self.config = load_config(CONFIG_FILE)
        ai_cfg = self.config.get("ai", {})
        provider = str(ai_cfg.get("provider", "gemini")).lower()
        if provider == "gemini":
            key = os.getenv("GEMINI_API_KEY") or ai_cfg.get("gemini_api_key", "")
            if not key or "YOUR_GEMINI_API_KEY" in key:
                return (
                    False,
                    "Bạn chưa điền Gemini API Key! Hãy vào Cài Đặt Nhanh, dán API Key và bấm LƯU.",
                )
        else:
            key = os.getenv("OPENAI_API_KEY") or ai_cfg.get("openai_api_key", "")
            if not key or "YOUR_OPENAI_API_KEY" in key:
                return (
                    False,
                    "Bạn chưa điền OpenAI API Key! Hãy vào Cài Đặt Nhanh, dán API Key và bấm LƯU.",
                )
        return True, ""

    # =========================================================================
    # API Methods exposed to JS
    # =========================================================================

    def poll_state(self) -> dict[str, Any]:
        new_logs: list[dict[str, str]] = []
        try:
            for _ in range(120):
                new_logs.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass

        toasts: list[dict[str, Any]] = []
        try:
            for _ in range(20):
                toasts.append(self.toast_queue.get_nowait())
        except queue.Empty:
            pass

        with self.state_lock:
            running = self.is_running
            pct = self.progress_pct
            msg = self.status_msg

        ai_provider = str(self.config.get("ai", {}).get("provider", "gemini")).capitalize()
        model_label = f"AI: {ai_provider} ({self._current_model_name()})"

        return {
            "is_running": running,
            "progress_pct": pct,
            "status_msg": msg,
            "scheduler_active": self.scheduler_active,
            "scheduler_label": self._scheduler_label(),
            "video_count": self._count_outputs(),
            "model_label": model_label,
            "new_logs": new_logs,
            "toasts": toasts,
        }

    def get_settings(self) -> dict[str, Any]:
        self.config = load_config(CONFIG_FILE)
        general = self.config.get("general", {})
        ai = self.config.get("ai", {})
        tts = self.config.get("tts", {})
        video = self.config.get("video", {})
        upload = self.config.get("upload", {})
        platforms = upload.get("platforms", {})
        sched = self.config.get("schedule", {})
        feeds = self.config.get("crawler", {}).get("rss_feeds", [])

        rss_lines = [
            f"{f.get('name', 'News')} | {f.get('url', '')}"
            for f in feeds
            if f.get("url")
        ]

        return {
            "provider": ai.get("provider", "gemini"),
            "gemini_api_key": ai.get("gemini_api_key", ""),
            "gemini_model": ai.get("gemini_model", "gemini-3.5-flash-lite"),
            "openai_api_key": ai.get("openai_api_key", ""),
            "openai_model": ai.get("openai_model", "gpt-4o-mini"),
            "tts_provider": tts.get("provider", "viettel"),
            "viettel_api_key": tts.get("viettel_api_key", ""),
            "viettel_voice": tts.get("viettel_voice", "hn-quynhanh"),
            "viettel_speed": str(tts.get("viettel_speed", 1.0)),
            "voice": tts.get("voice", "vi-VN-HoaiMyNeural"),
            "rate": tts.get("rate", "+5%"),
            "bg_mode": video.get("bg_mode", "cover"),
            "header_badge": video.get("header_badge", "TIN NÓNG 24H"),
            "enable_logo": bool(video.get("enable_logo", True)),
            "logo_position": video.get("logo_position", "top_right"),
            "outro_enabled": bool(video.get("outro_enabled", True)),
            "outro_video_path": video.get("outro_video_path", "data/video_ended.mp4"),
            "outro_mode": video.get("outro_mode", "blur_bg"),
            "export_platforms": video.get("export_platforms", ["tiktok", "facebook"]),
            "facebook_format": video.get("facebook_format", "reel"),
            "facebook_bg_mode": video.get("facebook_bg_mode", "cover"),
            "facebook_header_badge": video.get("facebook_header_badge", "BẢN TIN 24H"),
            "facebook_footer": video.get(
                "facebook_footer", "Theo dõi Page để cập nhật tin nóng mỗi ngày"
            ),
            "auto_upload": bool(upload.get("auto_upload", False)),
            "tiktok": bool(platforms.get("tiktok", False)),
            "facebook": bool(platforms.get("facebook", False)),
            "schedule_times": ", ".join(
                sched.get("schedule_times", ["07:00", "11:00", "14:00", "21:00"])
            ),
            "rss_text": "\n".join(rss_lines),
            "videos_per_run": int(general.get("videos_per_run", 1)),
        }

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            self.config = load_config(CONFIG_FILE)
            self.config.setdefault("ai", {})
            self.config["ai"]["provider"] = str(payload.get("provider", "gemini")).strip()
            self.config["ai"]["gemini_api_key"] = str(
                payload.get("gemini_api_key", "")
            ).strip()
            self.config["ai"]["gemini_model"] = (
                str(payload.get("gemini_model", "gemini-3.5-flash-lite")).strip()
                or "gemini-3.5-flash-lite"
            )
            self.config["ai"]["openai_api_key"] = str(
                payload.get("openai_api_key", "")
            ).strip()
            self.config["ai"]["openai_model"] = (
                str(payload.get("openai_model", "gpt-4o-mini")).strip() or "gpt-4o-mini"
            )

            self.config.setdefault("tts", {})
            self.config["tts"]["provider"] = (
                str(payload.get("tts_provider", "viettel")).strip().lower() or "viettel"
            )
            self.config["tts"]["viettel_api_key"] = str(
                payload.get("viettel_api_key", "")
            ).strip()
            self.config["tts"]["viettel_voice"] = (
                str(payload.get("viettel_voice", "hn-quynhanh")).strip() or "hn-quynhanh"
            )
            try:
                spd = float(payload.get("viettel_speed", 1.0))
                self.config["tts"]["viettel_speed"] = max(0.8, min(1.2, spd))
            except (TypeError, ValueError):
                self.config["tts"]["viettel_speed"] = 1.0
            self.config["tts"]["voice"] = str(
                payload.get("voice", "vi-VN-HoaiMyNeural")
            ).strip()
            self.config["tts"]["rate"] = str(payload.get("rate", "+5%")).strip()

            self.config.setdefault("video", {})
            self.config["video"]["bg_mode"] = str(
                payload.get("bg_mode", "cover")
            ).strip()
            self.config["video"]["header_badge"] = (
                str(payload.get("header_badge", "")).strip() or "TIN NÓNG 24H"
            )
            if "enable_logo" in payload:
                self.config["video"]["enable_logo"] = bool(payload.get("enable_logo"))
            if "logo_position" in payload:
                self.config["video"]["logo_position"] = (
                    str(payload.get("logo_position", "top_right")).strip().lower()
                    or "top_right"
                )
            if "outro_enabled" in payload:
                self.config["video"]["outro_enabled"] = bool(payload.get("outro_enabled"))
            if "outro_video_path" in payload:
                self.config["video"]["outro_video_path"] = (
                    str(payload.get("outro_video_path", "data/video_ended.mp4")).strip()
                    or "data/video_ended.mp4"
                )
            if "outro_mode" in payload:
                self.config["video"]["outro_mode"] = (
                    str(payload.get("outro_mode", "blur_bg")).strip().lower()
                    or "blur_bg"
                )
            self.config["video"]["facebook_format"] = (
                str(payload.get("facebook_format", "reel")).strip().lower() or "reel"
            )
            self.config["video"]["facebook_bg_mode"] = (
                str(payload.get("facebook_bg_mode", "cover")).strip().lower() or "cover"
            )
            self.config["video"]["facebook_header_badge"] = (
                str(payload.get("facebook_header_badge", "")).strip() or "BẢN TIN 24H"
            )
            self.config["video"]["facebook_footer"] = str(
                payload.get("facebook_footer", "")
            ).strip()
            raw_plats = payload.get("export_platforms")
            if isinstance(raw_plats, list) and raw_plats:
                self.config["video"]["export_platforms"] = [
                    str(p).lower().strip()
                    for p in raw_plats
                    if str(p).lower().strip() in ("tiktok", "facebook")
                ] or ["tiktok", "facebook"]

            self.config.setdefault("upload", {})
            self.config["upload"]["auto_upload"] = bool(payload.get("auto_upload", False))
            self.config["upload"].setdefault("platforms", {})
            self.config["upload"]["platforms"]["tiktok"] = bool(
                payload.get("tiktok", False)
            )
            self.config["upload"]["platforms"]["facebook"] = bool(
                payload.get("facebook", False)
            )

            raw_times = [
                t.strip()
                for t in str(payload.get("schedule_times", "")).split(",")
                if t.strip()
            ]
            valid_times: list[str] = []
            for t in raw_times:
                parts = t.split(":")
                if len(parts) != 2 or not (
                    0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59
                ):
                    raise ValueError(
                        f"Khung giờ không hợp lệ: '{t}' (cần dạng HH:MM, VD: 07:30)"
                    )
                valid_times.append(f"{int(parts[0]):02d}:{int(parts[1]):02d}")
            self.config.setdefault("schedule", {})
            self.config["schedule"]["schedule_times"] = valid_times

            feeds: list[dict[str, str]] = []
            for line in str(payload.get("rss_text", "")).splitlines():
                line = line.strip()
                if not line:
                    continue
                if "|" in line:
                    name, url = [p.strip() for p in line.split("|", 1)]
                else:
                    name, url = "RSS", line
                if url.startswith(("http://", "https://")):
                    feeds.append({"name": name or "RSS", "url": url})
            if feeds:
                self.config.setdefault("crawler", {})
                self.config["crawler"]["rss_feeds"] = feeds

            CONFIG_FILE.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            logging.getLogger("gui").info("Đã lưu cấu hình mới vào config.json thành công.")
            return {"ok": True, "message": "Đã lưu cài đặt thành công!"}
        except Exception as exc:
            logging.getLogger("gui").error("Lỗi lưu cài đặt: %s", exc)
            return {"ok": False, "message": str(exc)}

    def run_from_urls(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.state_lock:
            if self.is_running:
                return {"ok": False, "message": "Hệ thống đang dựng video, vui lòng đợi."}
        ok, err = self._validate_api_key_ready()
        if not ok:
            return {"ok": False, "message": err, "switch_to": "settings"}

        urls = [str(u).strip() for u in (payload.get("urls") or []) if str(u).strip()]
        if not urls:
            return {"ok": False, "message": "Vui lòng dán ít nhất 1 đường link bài báo!"}

        style_code = str(payload.get("style", "viral"))
        ignore_history = bool(payload.get("ignore_history", True))
        force_no_upload = not bool(payload.get("auto_upload", False))
        target_platforms = [
            str(p).lower().strip()
            for p in (payload.get("platforms") or ["tiktok", "facebook"])
            if str(p).lower().strip() in ("tiktok", "facebook")
        ]
        if not target_platforms:
            return {"ok": False, "message": "Hãy chọn ít nhất 1 nền tảng (TikTok hoặc Facebook)!"}

        with self.state_lock:
            self.is_running = True
        self._set_progress(
            2,
            f"Đang chuẩn bị tạo video ({' + '.join(p.upper() for p in target_platforms)}) từ {len(urls)} link...",
        )

        def worker() -> None:
            try:
                cfg = load_config(CONFIG_FILE)
                if not force_no_upload:
                    cfg.setdefault("upload", {})["auto_upload"] = True
                videos = run_url_pipeline(
                    config=cfg,
                    urls=urls,
                    force_no_upload=force_no_upload,
                    ignore_history=ignore_history,
                    script_style=style_code,
                    target_platforms=target_platforms,
                    progress_callback=self._set_progress,
                )
                if videos:
                    self._set_progress(
                        100,
                        f"Hoàn tất! Đã tạo {len(videos)} video hot -> xem trong mục Video Đã Tạo.",
                    )
                    self._push_toast(
                        f"Tạo thành công {len(videos)} video 9:16!",
                        "success",
                        refresh_outputs=True,
                    )
                else:
                    self._set_progress(
                        100, "Không tạo được video nào. Hãy kiểm tra Nhật ký bên dưới."
                    )
                    self._push_toast(
                        "Không tạo được video nào. Xem Nhật ký để biết chi tiết.",
                        "warning",
                    )
            except Exception as exc:
                logging.getLogger("gui").exception("Lỗi tạo video từ link: %s", exc)
                self._set_progress(0, f"Lỗi: {exc}")
                self._push_toast(f"Lỗi: {exc}", "error")
            finally:
                with self.state_lock:
                    self.is_running = False

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True}

    def run_from_custom_content(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.state_lock:
            if self.is_running:
                return {"ok": False, "message": "Hệ thống đang dựng video, vui lòng đợi."}

        content = str(payload.get("content", "")).strip()
        if not content:
            return {"ok": False, "message": "Vui lòng nhập nội dung / kịch bản video!"}

        image_urls = [
            str(u).strip()
            for u in (payload.get("image_urls") or [])
            if str(u).strip()
        ]
        if not image_urls:
            return {"ok": False, "message": "Vui lòng dán ít nhất 1 link ảnh!"}

        use_ai = bool(payload.get("use_ai", False))
        if use_ai:
            ok, err = self._validate_api_key_ready()
            if not ok:
                return {"ok": False, "message": err, "switch_to": "settings"}

        title = str(payload.get("title", "")).strip()
        source = str(payload.get("source", "Bản Tin")).strip() or "Bản Tin"
        style_code = str(payload.get("style", "viral"))
        append_outro = bool(payload.get("append_outro", True))
        force_no_upload = not bool(payload.get("auto_upload", False))
        target_platforms = [
            str(p).lower().strip()
            for p in (payload.get("platforms") or ["tiktok", "facebook"])
            if str(p).lower().strip() in ("tiktok", "facebook")
        ]
        if not target_platforms:
            return {
                "ok": False,
                "message": "Hãy chọn ít nhất 1 nền tảng (TikTok hoặc Facebook)!",
            }

        with self.state_lock:
            self.is_running = True
        self._set_progress(
            2,
            f"Đang chuẩn bị tạo video từ nội dung & {len(image_urls)} ảnh ({' + '.join(p.upper() for p in target_platforms)})...",
        )

        def worker() -> None:
            try:
                cfg = load_config(CONFIG_FILE)
                if not force_no_upload:
                    cfg.setdefault("upload", {})["auto_upload"] = True
                videos = run_custom_content_pipeline(
                    config=cfg,
                    content=content,
                    image_urls=image_urls,
                    title=title,
                    source=source,
                    use_ai=use_ai,
                    force_no_upload=force_no_upload,
                    script_style=style_code,
                    target_platforms=target_platforms,
                    append_outro=append_outro,
                    outro_video_path=str(
                        cfg.get("video", {}).get("outro_video_path", "data/video_ended.mp4")
                    ),
                    progress_callback=self._set_progress,
                )
                if videos:
                    self._set_progress(
                        100,
                        f"Hoàn tất! Đã tạo {len(videos)} video từ nội dung & ảnh -> xem trong Video Đã Tạo.",
                    )
                    self._push_toast(
                        f"Tạo thành công {len(videos)} video từ nội dung & ảnh!",
                        "success",
                        refresh_outputs=True,
                    )
                else:
                    self._set_progress(
                        100, "Không tạo được video nào. Hãy kiểm tra Nhật ký bên dưới."
                    )
                    self._push_toast(
                        "Không tạo được video nào. Xem Nhật ký để biết chi tiết.",
                        "warning",
                    )
            except Exception as exc:
                logging.getLogger("gui").exception(
                    "Lỗi tạo video từ nội dung & ảnh: %s", exc
                )
                self._set_progress(0, f"Lỗi: {exc}")
                self._push_toast(f"Lỗi: {exc}", "error")
            finally:
                with self.state_lock:
                    self.is_running = False

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True}

    def run_rss_now(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.state_lock:
            if self.is_running:
                return {"ok": False, "message": "Hệ thống đang dựng video, vui lòng đợi."}
        ok, err = self._validate_api_key_ready()
        if not ok:
            return {"ok": False, "message": err, "switch_to": "settings"}

        limit = max(1, min(10, int(payload.get("limit", 1))))
        style_code = str(payload.get("style", "viral"))
        force_no_upload = not bool(payload.get("auto_upload", False))
        target_platforms = [
            str(p).lower().strip()
            for p in (payload.get("platforms") or ["tiktok", "facebook"])
            if str(p).lower().strip() in ("tiktok", "facebook")
        ]
        if not target_platforms:
            return {"ok": False, "message": "Hãy chọn ít nhất 1 nền tảng (TikTok hoặc Facebook)!"}

        with self.state_lock:
            self.is_running = True
        self._set_progress(
            2,
            f"Đang quét RSS để tạo video ({' + '.join(p.upper() for p in target_platforms)})...",
        )

        def worker() -> None:
            try:
                cfg = load_config(CONFIG_FILE)
                if not force_no_upload:
                    cfg.setdefault("upload", {})["auto_upload"] = True
                videos = run_pipeline(
                    config=cfg,
                    force_no_upload=force_no_upload,
                    limit=limit,
                    script_style=style_code,
                    target_platforms=target_platforms,
                    progress_callback=self._set_progress,
                )
                if videos:
                    self._set_progress(
                        100, f"Hoàn tất! Đã tạo {len(videos)} video từ RSS."
                    )
                    self._push_toast(
                        f"Quét RSS thành công: {len(videos)} video 9:16!",
                        "success",
                        refresh_outputs=True,
                    )
                else:
                    self._set_progress(100, "Không có bài mới chưa xử lý trong RSS.")
                    self._push_toast("Không tìm thấy bài mới trong RSS.", "warning")
            except Exception as exc:
                logging.getLogger("gui").exception("Lỗi quét RSS: %s", exc)
                self._set_progress(0, f"Lỗi: {exc}")
                self._push_toast(f"Lỗi: {exc}", "error")
            finally:
                with self.state_lock:
                    self.is_running = False

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True}

    def _scheduled_job_wrapper(self) -> None:
        with self.state_lock:
            if self.is_running:
                logging.getLogger("scheduler").warning(
                    "Bỏ qua lịch chạy vì đang có tiến trình dựng video khác."
                )
                return
            self.is_running = True
        try:
            cfg = load_config(CONFIG_FILE)
            videos = run_pipeline(
                config=cfg,
                force_no_upload=False,
                progress_callback=self._set_progress,
            )
            if videos:
                self._push_toast(
                    f"Lịch tự động đã xuất {len(videos)} video mới!",
                    "success",
                    refresh_outputs=True,
                )
        except Exception as exc:
            logging.getLogger("scheduler").exception("Lỗi khi chạy theo lịch: %s", exc)
        finally:
            with self.state_lock:
                self.is_running = False

    def toggle_scheduler(self) -> dict[str, Any]:
        if self.scheduler_active:
            if self.scheduler:
                self.scheduler.shutdown(wait=False)
                self.scheduler = None
            self.scheduler_active = False
            logging.getLogger("scheduler").info("Đã TẮT lịch chạy tự động.")
            return {"ok": True, "active": False, "message": "Đã tắt lịch chạy tự động."}

        ok, err = self._validate_api_key_ready()
        if not ok:
            return {"ok": False, "active": False, "message": err, "switch_to": "settings"}

        cfg = load_config(CONFIG_FILE)
        tz_name = cfg.get("general", {}).get("timezone", "Asia/Ho_Chi_Minh")
        tz = ZoneInfo(tz_name)
        times = cfg.get("schedule", {}).get(
            "schedule_times", ["07:30", "12:00", "19:30"]
        )

        sched = BackgroundScheduler(timezone=tz)
        added = 0
        for t_str in times:
            parts = str(t_str).strip().split(":")
            if len(parts) != 2:
                continue
            h, m = int(parts[0]), int(parts[1])
            sched.add_job(
                self._scheduled_job_wrapper,
                trigger=CronTrigger(hour=h, minute=m, timezone=tz),
                id=f"gui_news_{h:02d}_{m:02d}",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            added += 1

        if added == 0:
            return {
                "ok": False,
                "active": False,
                "message": "Vui lòng cấu hình khung giờ hợp lệ (VD: 07:30, 12:00, 19:30).",
                "switch_to": "settings",
            }

        sched.start()
        self.scheduler = sched
        self.scheduler_active = True
        logging.getLogger("scheduler").info(
            "Đã BẬT lịch chạy tự động hàng ngày (%s) theo múi giờ %s.",
            ", ".join(times),
            tz_name,
        )
        return {
            "ok": True,
            "active": True,
            "message": f"Đã bật lịch chạy tự động ({', '.join(times)})!",
        }

    def list_outputs(self) -> list[dict[str, str]]:
        out_dir = self._get_output_dir()
        mp4_files = sorted(
            out_dir.glob("*.mp4"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        items: list[dict[str, str]] = []
        for mp4 in mp4_files:
            meta_file = mp4.with_name(f"{mp4.stem}_meta.json")
            headline = "(Chưa có metadata)"
            title = ""
            full_caption = ""
            platform = ""
            resolution = ""
            source = ""
            topic = ""
            facebook_topics: list[str] = []
            pinned_comment = ""
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    headline = meta.get("headline") or headline
                    title = str(meta.get("title", "")).strip()
                    source = str(meta.get("source", "")).strip()
                    full_caption = meta.get("full_caption") or meta.get("caption", "")
                    platform = str(meta.get("platform", "")).lower().strip()
                    resolution = str(meta.get("resolution", "")).strip()
                    topic = str(meta.get("topic", "")).strip()
                    raw_topics = meta.get("facebook_topics") or []
                    if isinstance(raw_topics, list):
                        facebook_topics = [str(t).strip() for t in raw_topics if str(t).strip()]
                    pinned_comment = str(meta.get("pinned_comment", "")).strip()
                except Exception:
                    pass
            if not platform:
                lower_name = mp4.stem.lower()
                if lower_name.endswith("_tiktok"):
                    platform = "tiktok"
                elif lower_name.endswith("_facebook"):
                    platform = "facebook"
                else:
                    platform = "common"
            if not title and headline != "(Chưa có metadata)":
                if platform == "tiktok":
                    title = f"🔥 {headline}"
                elif platform == "facebook" and source:
                    title = f"[{source}] {headline}"
                else:
                    title = headline
            mtime = datetime.fromtimestamp(mp4.stat().st_mtime).strftime(
                "%Y-%m-%d %H:%M"
            )
            size_mb = f"{mp4.stat().st_size / (1024 * 1024):.1f} MB"
            items.append(
                {
                    "path": str(mp4.resolve()),
                    "filename": mp4.name,
                    "title": title,
                    "headline": headline,
                    "full_caption": full_caption,
                    "platform": platform,
                    "resolution": resolution,
                    "topic": topic,
                    "facebook_topics": ", ".join(facebook_topics),
                    "pinned_comment": pinned_comment,
                    "created": mtime,
                    "size": size_mb,
                }
            )
        return items

    def list_history(self) -> list[dict[str, str]]:
        db_path = self._get_db_path()
        if not db_path.is_file():
            return []
        try:
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT source, title, processed_at, status
                    FROM processed_articles
                    ORDER BY processed_at DESC
                    LIMIT 100
                    """
                ).fetchall()
            result: list[dict[str, str]] = []
            for source, title, processed_at, status in rows:
                ts_label = str(processed_at or "")[:16].replace("T", " ")
                result.append(
                    {
                        "source": str(source or ""),
                        "title": str(title or ""),
                        "processed_at": ts_label,
                        "status": str(status or "done"),
                    }
                )
            return result
        except Exception:
            return []

    def open_video(self, video_path: str) -> None:
        p = Path(video_path)
        if p.is_file():
            os.startfile(p.resolve())

    def open_output_dir(self) -> None:
        os.startfile(self._get_output_dir().resolve())

    def open_config_json(self) -> None:
        os.startfile(CONFIG_FILE.resolve())

    def get_clipboard(self) -> str:
        return _win_get_clipboard()

    def set_clipboard(self, text: str) -> bool:
        return _win_set_clipboard(str(text))

    def clear_logs(self) -> None:
        while not self.log_queue.empty():
            try:
                self.log_queue.get_nowait()
            except queue.Empty:
                break

    def shutdown(self) -> None:
        if self.scheduler:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:
                pass
            self.scheduler = None


def main() -> None:
    api = StudioAPI()
    window = webview.create_window(
        title="Auto News Video Studio 9:16 - TikTok / Reels",
        url=str(UI_HTML_FILE.resolve()),
        js_api=api,
        width=1220,
        height=770,
        min_size=(1040, 680),
        background_color="#050817",
    )
    window.events.closed += api.shutdown
    webview.start(debug=False)


if __name__ == "__main__":
    main()
