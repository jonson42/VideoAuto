"""
uploader.py - Module tự động đăng video lên TikTok và Facebook (Reels / Page Video).

Hướng dẫn cấu hình thông tin xác thực (Token / Cookie):
1. TikTok:
   - Cách A (Playwright - mặc định, không cần duyệt app):
     * Cài trình duyệt Playwright: `playwright install chromium`
     * Đăng nhập TikTok trên Chrome, dùng extension "Cookie-Editor" xuất cookie dạng JSON
       và lưu vào file `secrets/tiktok_cookies.json` (đường dẫn cấu hình tại `upload.tiktok.cookies_path`).
   - Cách B (TikTok Content Posting API v2 chính thức):
     * Tạo ứng dụng tại https://developers.tiktok.com/, bật scope `video.publish`.
     * Lấy OAuth2 Access Token và điền vào `upload.tiktok.access_token` trong `config.json`
       (hoặc đặt biến môi trường `TIKTOK_ACCESS_TOKEN`), đổi `upload.tiktok.method` thành `"api"`.

2. Facebook (Meta Graph API v21.0):
   - Tạo ứng dụng tại https://developers.facebook.com/, cấp quyền `pages_manage_posts`,
     `pages_read_engagement`, `publish_video`.
   - Lấy `Page ID` và `Page Access Token` (khuyến nghị đổi sang Long-lived Page Token).
   - Điền vào `upload.facebook.page_id` và `upload.facebook.page_access_token` trong `config.json`
     (hoặc biến môi trường `FACEBOOK_PAGE_ID`, `FACEBOOK_PAGE_ACCESS_TOKEN`).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"


@dataclass
class UploadResult:
    """Kết quả đăng bài của từng nền tảng."""

    platform: str
    success: bool
    message: str
    post_id: str | None = None


class VideoUploader:
    """Điều phối đăng video lên TikTok và Facebook dựa trên cấu hình config.json."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.upload_cfg = config.get("upload", {})
        self.auto_upload: bool = bool(self.upload_cfg.get("auto_upload", False))
        self.platforms: dict[str, bool] = self.upload_cfg.get("platforms", {})
        self.tiktok_cfg: dict[str, Any] = self.upload_cfg.get("tiktok", {})
        self.facebook_cfg: dict[str, Any] = self.upload_cfg.get("facebook", {})

    @staticmethod
    def _build_full_caption(caption: str, hashtags: list[str]) -> str:
        tags_str = " ".join(hashtags).strip()
        if tags_str:
            return f"{caption.strip()}\n\n{tags_str}"
        return caption.strip()

    def upload_all(
        self,
        video_path: Path,
        caption: str,
        hashtags: list[str],
        force_no_upload: bool = False,
        platform_videos: dict[str, Path] | None = None,
        platform_captions: dict[str, tuple[str, list[str]]] | None = None,
    ) -> dict[str, UploadResult]:
        """Kiểm tra cấu hình và đăng đúng file video/caption riêng lên TikTok và Facebook."""
        results: dict[str, UploadResult] = {}

        if force_no_upload or not self.auto_upload:
            logger.info(
                "Chế độ auto_upload đang TẮT. Video đã lưu sẵn để bạn tự đăng tại: %s",
                video_path.resolve(),
            )
            return results

        if self.platforms.get("tiktok", False):
            tt_video = (platform_videos or {}).get("tiktok", video_path)
            tt_cap, tt_tags = (platform_captions or {}).get("tiktok", (caption, hashtags))
            if not tt_video.is_file():
                results["tiktok"] = UploadResult(
                    platform="tiktok",
                    success=False,
                    message=f"Không tìm thấy file video TikTok: {tt_video}",
                )
            else:
                results["tiktok"] = self.upload_to_tiktok(
                    tt_video, self._build_full_caption(tt_cap, tt_tags)
                )
        else:
            logger.info("Bỏ qua TikTok (platforms.tiktok = false).")

        if self.platforms.get("facebook", False):
            fb_video = (platform_videos or {}).get("facebook", video_path)
            fb_cap, fb_tags = (platform_captions or {}).get("facebook", (caption, hashtags))
            if not fb_video.is_file():
                results["facebook"] = UploadResult(
                    platform="facebook",
                    success=False,
                    message=f"Không tìm thấy file video Facebook: {fb_video}",
                )
            else:
                results["facebook"] = self.upload_to_facebook(
                    fb_video, self._build_full_caption(fb_cap, fb_tags)
                )
        else:
            logger.info("Bỏ qua Facebook (platforms.facebook = false).")

        return results

    # =========================================================================
    # TIKTOK UPLOADER (Playwright Cookie hoặc TikTok Official API v2)
    # =========================================================================

    def upload_to_tiktok(self, video_path: Path, caption: str) -> UploadResult:
        method = str(self.tiktok_cfg.get("method", "playwright")).lower().strip()
        try:
            if method == "api":
                return self._upload_tiktok_api(video_path, caption)
            if method == "playwright":
                return self._upload_tiktok_playwright(video_path, caption)
            return UploadResult(
                platform="tiktok",
                success=False,
                message=f"Phương thức TikTok không hợp lệ: '{method}' (chọn 'playwright' hoặc 'api').",
            )
        except Exception as exc:
            logger.exception("Lỗi không mong muốn khi đăng TikTok: %s", exc)
            return UploadResult(platform="tiktok", success=False, message=str(exc))

    def _upload_tiktok_api(self, video_path: Path, caption: str) -> UploadResult:
        """Đăng video bằng TikTok Content Posting API v2 chính thức."""
        access_token = os.getenv("TIKTOK_ACCESS_TOKEN") or self.tiktok_cfg.get(
            "access_token", ""
        )
        if not access_token or "YOUR_TIKTOK_ACCESS_TOKEN" in access_token:
            return UploadResult(
                platform="tiktok",
                success=False,
                message="Chưa điền TIKTOK_ACCESS_TOKEN trong config.json hoặc biến môi trường.",
            )

        file_size = video_path.stat().st_size
        privacy_level = self.tiktok_cfg.get("privacy_level", "PUBLIC_TO_EVERYONE")

        # Bước 1: Khởi tạo phiên upload (Direct Post - FILE_UPLOAD)
        init_url = "https://open.tiktokapis.com/v2/post/publish/video/init/"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        payload = {
            "post_info": {
                "title": caption[:2200],
                "privacy_level": privacy_level,
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": file_size,
                "chunk_size": file_size,
                "total_chunk_count": 1,
            },
        }

        logger.info("Đang khởi tạo phiên đăng TikTok API...")
        init_resp = requests.post(init_url, headers=headers, json=payload, timeout=30)
        init_data = init_resp.json()
        if init_resp.status_code != 200 or init_data.get("error", {}).get("code") != "ok":
            return UploadResult(
                platform="tiktok",
                success=False,
                message=f"TikTok Init API lỗi: {init_data}",
            )

        upload_url = init_data["data"]["upload_url"]
        publish_id = init_data["data"].get("publish_id")

        # Bước 2: Đẩy binary file MP4 lên upload_url
        logger.info("Đang tải video (%.2f MB) lên TikTok...", file_size / (1024 * 1024))
        put_headers = {
            "Content-Type": "video/mp4",
            "Content-Length": str(file_size),
            "Content-Range": f"bytes 0-{file_size - 1}/{file_size}",
        }
        with open(video_path, "rb") as vf:
            put_resp = requests.put(upload_url, headers=put_headers, data=vf, timeout=180)

        if put_resp.status_code not in (200, 201, 206):
            return UploadResult(
                platform="tiktok",
                success=False,
                message=f"TikTok PUT upload lỗi ({put_resp.status_code}): {put_resp.text}",
            )

        logger.info("Đăng TikTok API thành công! publish_id=%s", publish_id)
        return UploadResult(
            platform="tiktok",
            success=True,
            message="Đăng TikTok qua API thành công.",
            post_id=publish_id,
        )

    @staticmethod
    def _normalize_cookies(raw_cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Chuẩn hóa định dạng cookie từ extension Cookie-Editor sang chuẩn Playwright."""
        same_site_map = {
            "strict": "Strict",
            "lax": "Lax",
            "no_restriction": "None",
            "none": "None",
        }
        normalized: list[dict[str, Any]] = []
        for c in raw_cookies:
            if not c.get("name") or c.get("value") is None:
                continue
            item: dict[str, Any] = {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": str(c.get("domain", ".tiktok.com")),
                "path": str(c.get("path", "/")),
                "secure": bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False)),
            }
            same_site = str(c.get("sameSite", "")).lower()
            if same_site in same_site_map:
                item["sameSite"] = same_site_map[same_site]
            if c.get("expirationDate"):
                item["expires"] = float(c["expirationDate"])
            normalized.append(item)
        return normalized

    def _upload_tiktok_playwright(self, video_path: Path, caption: str) -> UploadResult:
        """Đăng video lên TikTok Studio bằng Playwright sử dụng cookie phiên đăng nhập."""
        cookies_path = Path(
            self.tiktok_cfg.get("cookies_path", "secrets/tiktok_cookies.json")
        )
        if not cookies_path.is_file():
            return UploadResult(
                platform="tiktok",
                success=False,
                message=(
                    f"Không tìm thấy file cookie TikTok tại '{cookies_path}'. "
                    "Hãy xuất cookie trình duyệt (JSON) và lưu đúng đường dẫn trên."
                ),
            )

        from playwright.sync_api import sync_playwright

        headless = bool(self.tiktok_cfg.get("headless", False))
        raw_cookies = json.loads(cookies_path.read_text(encoding="utf-8"))
        cookies = self._normalize_cookies(raw_cookies)

        logger.info("Khởi chạy Playwright để đăng video lên TikTok Studio...")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                locale="vi-VN",
            )
            context.add_cookies(cookies)
            page = context.new_page()

            try:
                page.goto(
                    "https://www.tiktok.com/tiktokstudio/upload?from=webapp",
                    wait_until="domcontentloaded",
                    timeout=45_000,
                )
                page.wait_for_timeout(4000)

                if "login" in page.url.lower():
                    return UploadResult(
                        platform="tiktok",
                        success=False,
                        message="Cookie TikTok đã hết hạn, vui lòng xuất lại cookie mới.",
                    )

                # Chọn file video
                file_input = page.locator('input[type="file"]').first
                file_input.set_input_files(str(video_path.resolve()))
                logger.info("Đã chọn file video trên TikTok Studio, đang chờ tải lên...")

                # Chờ ô nhập mô tả xuất hiện (dấu hiệu video đã bắt đầu xử lý)
                caption_box = page.locator(
                    'div[contenteditable="true"], div.public-DraftEditor-content'
                ).first
                caption_box.wait_for(state="visible", timeout=60_000)
                caption_box.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                page.keyboard.type(caption[:2200], delay=15)

                # Chờ nút Đăng / Post khả dụng
                post_btn = page.locator(
                    'button[data-e2e="post_video_button"], button:has-text("Đăng"), button:has-text("Post")'
                ).last
                post_btn.wait_for(state="visible", timeout=90_000)
                page.wait_for_timeout(3000)
                post_btn.click()

                page.wait_for_timeout(8000)
                logger.info("Đã nhấn nút đăng video trên TikTok Studio.")
                return UploadResult(
                    platform="tiktok",
                    success=True,
                    message="Đã gửi yêu cầu đăng video lên TikTok Studio qua Playwright.",
                )
            except Exception as exc:
                debug_shot = Path("logs") / "tiktok_upload_error.png"
                debug_shot.parent.mkdir(parents=True, exist_ok=True)
                try:
                    page.screenshot(path=str(debug_shot))
                    logger.error("Đã lưu ảnh chụp lỗi TikTok tại: %s", debug_shot)
                except Exception:
                    pass
                return UploadResult(
                    platform="tiktok",
                    success=False,
                    message=f"Lỗi Playwright TikTok: {exc}",
                )
            finally:
                browser.close()

    # =========================================================================
    # FACEBOOK UPLOADER (Meta Graph API v21.0 - Reels & Page Video)
    # =========================================================================

    def upload_to_facebook(
        self,
        video_path: Path,
        caption: str,
        scheduled_publish_time: int | None = None,
    ) -> UploadResult:
        """
        Đăng video lên Facebook Page dạng Reels (mặc định) hoặc Video thường.
        Hỗ trợ hẹn giờ đăng gốc của Facebook qua `scheduled_publish_time` (Unix timestamp,
        từ 10 phút đến 29 ngày tới).
        """
        page_id = os.getenv("FACEBOOK_PAGE_ID") or self.facebook_cfg.get("page_id", "")
        access_token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN") or self.facebook_cfg.get(
            "page_access_token", ""
        )

        if (
            not page_id
            or "YOUR_FACEBOOK_PAGE_ID" in page_id
            or not access_token
            or "YOUR_FACEBOOK_PAGE_ACCESS_TOKEN" in access_token
        ):
            return UploadResult(
                platform="facebook",
                success=False,
                message=(
                    "Chưa điền FACEBOOK_PAGE_ID hoặc FACEBOOK_PAGE_ACCESS_TOKEN "
                    "trong config.json / biến môi trường."
                ),
            )

        publish_as_reel = bool(self.facebook_cfg.get("publish_as_reel", True))
        try:
            if publish_as_reel:
                return self._upload_facebook_reel(
                    video_path,
                    caption,
                    page_id,
                    access_token,
                    scheduled_publish_time=scheduled_publish_time,
                )
            return self._upload_facebook_video(
                video_path,
                caption,
                page_id,
                access_token,
                scheduled_publish_time=scheduled_publish_time,
            )
        except Exception as exc:
            logger.exception("Lỗi khi đăng Facebook: %s", exc)
            return UploadResult(platform="facebook", success=False, message=str(exc))

    def _upload_facebook_reel(
        self,
        video_path: Path,
        caption: str,
        page_id: str,
        access_token: str,
        scheduled_publish_time: int | None = None,
    ) -> UploadResult:
        """Đăng hoặc hẹn giờ Facebook Reels 3 bước chuẩn theo Meta Graph API."""
        base_url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{page_id}/video_reels"

        # Bước 1: Khởi tạo phiên upload Reels
        logger.info("Đang khởi tạo phiên đăng Facebook Reels...")
        start_resp = requests.post(
            base_url,
            data={"upload_phase": "start", "access_token": access_token},
            timeout=30,
        )
        start_data = start_resp.json()
        if start_resp.status_code != 200 or "video_id" not in start_data:
            return UploadResult(
                platform="facebook",
                success=False,
                message=f"Facebook Reels Start lỗi: {start_data}",
            )

        video_id = start_data["video_id"]
        upload_url = start_data["upload_url"]
        file_size = video_path.stat().st_size

        # Bước 2: Tải binary video lên rupload.facebook.com
        logger.info(
            "Đang tải video (%.2f MB) lên Facebook Reels (video_id=%s)...",
            file_size / (1024 * 1024),
            video_id,
        )
        upload_headers = {
            "Authorization": f"OAuth {access_token}",
            "offset": "0",
            "file_size": str(file_size),
        }
        with open(video_path, "rb") as vf:
            up_resp = requests.post(
                upload_url, headers=upload_headers, data=vf, timeout=180
            )
        if up_resp.status_code != 200:
            return UploadResult(
                platform="facebook",
                success=False,
                message=f"Facebook Reels Upload lỗi ({up_resp.status_code}): {up_resp.text}",
            )

        # Bước 3: Xuất bản (PUBLISHED) hoặc Hẹn giờ (SCHEDULED)
        finish_payload: dict[str, Any] = {
            "upload_phase": "finish",
            "video_id": video_id,
            "description": caption,
            "access_token": access_token,
        }
        if scheduled_publish_time is not None:
            finish_payload["video_state"] = "SCHEDULED"
            finish_payload["scheduled_publish_time"] = str(int(scheduled_publish_time))
        else:
            finish_payload["video_state"] = "PUBLISHED"

        finish_resp = requests.post(base_url, data=finish_payload, timeout=60)
        finish_data = finish_resp.json()
        if finish_resp.status_code != 200 or not finish_data.get("success", False):
            return UploadResult(
                platform="facebook",
                success=False,
                message=f"Facebook Reels Publish lỗi: {finish_data}",
            )

        action_label = "Hẹn giờ Facebook Reels" if scheduled_publish_time else "Đăng Facebook Reels"
        logger.info("%s thành công! video_id=%s", action_label, video_id)
        return UploadResult(
            platform="facebook",
            success=True,
            message=f"{action_label} thành công.",
            post_id=video_id,
        )

    def _upload_facebook_video(
        self,
        video_path: Path,
        caption: str,
        page_id: str,
        access_token: str,
        scheduled_publish_time: int | None = None,
    ) -> UploadResult:
        """Đăng hoặc hẹn giờ video thường lên Facebook Page qua Graph Video API."""
        url = f"https://graph-video.facebook.com/{GRAPH_API_VERSION}/{page_id}/videos"
        logger.info("Đang tải video lên Facebook Page %s...", page_id)
        form_data: dict[str, Any] = {
            "description": caption,
            "access_token": access_token,
        }
        if scheduled_publish_time is not None:
            form_data["published"] = "false"
            form_data["scheduled_publish_time"] = str(int(scheduled_publish_time))

        with open(video_path, "rb") as vf:
            resp = requests.post(
                url,
                data=form_data,
                files={"source": (video_path.name, vf, "video/mp4")},
                timeout=180,
            )
        data = resp.json()
        if resp.status_code != 200 or "id" not in data:
            return UploadResult(
                platform="facebook",
                success=False,
                message=f"Facebook Video API lỗi: {data}",
            )

        action_label = "Hẹn giờ Facebook Video" if scheduled_publish_time else "Đăng Facebook Video"
        logger.info("%s thành công! post_id=%s", action_label, data["id"])
        return UploadResult(
            platform="facebook",
            success=True,
            message=f"{action_label} thành công.",
            post_id=str(data["id"]),
        )
