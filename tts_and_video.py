"""
tts_and_video.py - Module tạo giọng đọc tiếng Việt + phụ đề SRT bằng edge-tts
và dựng video dọc 9:16 (1080x1920) có hiệu ứng zoom/pan, thanh tiêu đề và hardsub
bằng MoviePy + Pillow (không cần cài ImageMagick).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import edge_tts
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Tương thích mượt mà cả MoviePy 2.x và 1.x
try:
    from moviepy import (
        AudioFileClip,
        CompositeAudioClip,
        CompositeVideoClip,
        ImageClip,
        VideoClip,
        concatenate_audioclips,
        vfx,
    )

    MOVIEPY_V2 = True
except ImportError:
    from moviepy.editor import (  # type: ignore[no-redef]
        AudioFileClip,
        CompositeAudioClip,
        CompositeVideoClip,
        ImageClip,
        VideoClip,
        concatenate_audioclips,
        vfx,
    )

    MOVIEPY_V2 = False

logger = logging.getLogger(__name__)


@dataclass
class SubtitleCue:
    """Một đoạn phụ đề với thời gian bắt đầu/kết thúc tính bằng giây."""

    start: float
    end: float
    text: str


@dataclass
class RenderResult:
    """Đường dẫn các sản phẩm đầu ra sau khi dựng video."""

    video_path: Path
    audio_path: Path
    srt_path: Path
    duration: float
    platform: str = "tiktok"
    resolution: str = "1080x1920"


@dataclass
class VideoProfile:
    """Cấu hình hình ảnh, tỷ lệ và phong cách riêng cho từng nền tảng."""

    platform: str
    width: int
    height: int
    bg_mode: str
    zoom_ratio: float
    transition_duration: float
    badge_text: str
    badge_fill: tuple[int, int, int, int]
    title_bg: tuple[int, int, int, int]
    title_border: tuple[int, int, int, int]
    sub_text_color: tuple[int, int, int, int]
    sub_box_fill: tuple[int, int, int, int]
    sub_y_ratio: float
    footer_text: str
    suffix: str
    top_margin_y: int = 115
    top_grad_ratio: float = 0.28
    bot_grad_ratio: float = 0.32
    title_font_size: int = 54
    sub_font_size: int = 56
    badge_font_size: int = 34


# === MoviePy 1.x / 2.x compatibility helpers ===
def _set_duration(clip, duration: float):
    return clip.with_duration(duration) if MOVIEPY_V2 else clip.set_duration(duration)


def _set_start(clip, start: float):
    return clip.with_start(start) if MOVIEPY_V2 else clip.set_start(start)


def _set_audio(clip, audio):
    return clip.with_audio(audio) if MOVIEPY_V2 else clip.set_audio(audio)


def _set_position(clip, pos):
    return clip.with_position(pos) if MOVIEPY_V2 else clip.set_position(pos)


def _scale_volume(audio_clip, factor: float):
    if MOVIEPY_V2:
        from moviepy import afx

        return audio_clip.with_effects([afx.MultiplyVolume(factor)])
    return audio_clip.volumex(factor)


def _apply_crossfade_in(clip, duration: float):
    if duration <= 0:
        return clip
    if MOVIEPY_V2:
        return clip.with_effects([vfx.CrossFadeIn(duration)])
    return clip.crossfadein(duration)


class TTSAndVideoBuilder:
    """Tạo giọng đọc Edge-TTS, file SRT và dựng video ngắn 9:16 bằng MoviePy."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.general_cfg = config.get("general", {})
        self.tts_cfg = config.get("tts", {})
        self.video_cfg = config.get("video", {})

        self.output_dir = Path(self.general_cfg.get("output_dir", "output"))
        self.temp_dir = Path(self.general_cfg.get("temp_dir", "temp"))
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        # TTS settings (ưu tiên Viettel AI nếu có token, tự chuyển Edge-TTS khi lỗi/hết quota)
        self.tts_provider: str = str(self.tts_cfg.get("provider", "edge")).lower().strip()
        self.viettel_api_key: str = (
            os.getenv("VIETTEL_TTS_TOKEN")
            or str(self.tts_cfg.get("viettel_api_key", ""))
        ).strip()
        self.viettel_voice: str = str(
            self.tts_cfg.get("viettel_voice", "hn-quynhanh")
        ).strip() or "hn-quynhanh"
        try:
            self.viettel_speed: float = float(self.tts_cfg.get("viettel_speed", 1.0))
        except (TypeError, ValueError):
            self.viettel_speed = 1.0
        self.viettel_without_filter: bool = bool(
            self.tts_cfg.get("viettel_without_filter", False)
        )

        self.voice: str = self.tts_cfg.get("voice", "vi-VN-HoaiMyNeural")
        self.rate: str = self.tts_cfg.get("rate", "+5%")
        self.volume: str = self.tts_cfg.get("volume", "+0%")
        self.pitch: str = self.tts_cfg.get("pitch", "+0Hz")
        self.subtitle_max_words: int = int(self.tts_cfg.get("subtitle_max_words", 7))

        # Video settings
        self.width: int = int(self.video_cfg.get("width", 1080))
        self.height: int = int(self.video_cfg.get("height", 1920))
        self.fps: int = int(self.video_cfg.get("fps", 30))
        self.bg_mode: str = str(self.video_cfg.get("bg_mode", "cover")).lower()
        self.zoom_ratio: float = float(self.video_cfg.get("zoom_ratio", 0.10))
        self.transition_duration: float = float(
            self.video_cfg.get("transition_duration", 0.5)
        )
        self.header_badge: str = self.video_cfg.get("header_badge", "TIN NÓNG 24H")
        self.bg_music_path: str = self.video_cfg.get("bg_music_path", "")
        self.bg_music_volume: float = float(
            self.video_cfg.get("bg_music_volume", 0.08)
        )
        self.font_path: str = self._resolve_font_path(
            self.video_cfg.get("font_path", "")
        )

    @staticmethod
    def _resolve_font_path(custom_path: str) -> str:
        """Tự động tìm font chữ hỗ trợ đầy đủ dấu tiếng Việt trên Windows/Linux/macOS."""
        candidates = [
            custom_path,
            "fonts/Roboto-Bold.ttf",
            "fonts/BeVietnamPro-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/tahomabd.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        ]
        for path_str in candidates:
            if path_str and Path(path_str).is_file():
                logger.debug("Sử dụng font: %s", path_str)
                return path_str
        logger.warning(
            "Không tìm thấy font TrueType tiếng Việt, dùng font mặc định của Pillow."
        )
        return ""

    def _load_font(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if self.font_path:
            try:
                return ImageFont.truetype(self.font_path, size=size)
            except OSError:
                pass
        return ImageFont.load_default()

    # =========================================================================
    # BƯỚC 3: TẠO GIỌNG ĐỌC EDGE-TTS & PHỤ ĐỀ SRT
    # =========================================================================

    @staticmethod
    def _format_srt_timestamp(seconds: float) -> str:
        ms_total = max(0, int(round(seconds * 1000)))
        hours, rem = divmod(ms_total, 3_600_000)
        minutes, rem = divmod(rem, 60_000)
        secs, ms = divmod(rem, 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"

    def _save_srt(self, cues: list[SubtitleCue], srt_path: Path) -> None:
        lines: list[str] = []
        for idx, cue in enumerate(cues, start=1):
            start_str = self._format_srt_timestamp(cue.start)
            end_str = self._format_srt_timestamp(cue.end)
            lines.append(f"{idx}\n{start_str} --> {end_str}\n{cue.text}\n")
        srt_path.write_text("\n".join(lines), encoding="utf-8")

    def _group_word_events(self, events: list[dict[str, Any]]) -> list[SubtitleCue]:
        """Gom các mốc WordBoundary thành các dòng phụ đề ngắn 5-7 từ dễ đọc."""
        cues: list[SubtitleCue] = []
        buf_words: list[str] = []
        buf_start: float | None = None
        buf_end: float = 0.0

        def flush() -> None:
            nonlocal buf_words, buf_start, buf_end
            if buf_words and buf_start is not None:
                text = " ".join(buf_words).strip()
                text = re.sub(r"\s+([,.;:?!])", r"\1", text)
                if text:
                    cues.append(
                        SubtitleCue(
                            start=buf_start,
                            end=max(buf_end, buf_start + 0.25),
                            text=text,
                        )
                    )
            buf_words = []
            buf_start = None

        for ev in events:
            word = str(ev["text"]).strip()
            if not word:
                continue
            start_s = float(ev["offset"]) / 10_000_000.0
            end_s = start_s + (float(ev["duration"]) / 10_000_000.0)

            # Nếu khoảng lặng > 0.45s thì ngắt câu mới
            if buf_words and (start_s - buf_end) > 0.45:
                flush()

            if buf_start is None:
                buf_start = start_s
            buf_words.append(word)
            buf_end = end_s

            ends_punctuation = bool(re.search(r"[.!?;:,]$", word))
            if len(buf_words) >= self.subtitle_max_words or (
                ends_punctuation and len(buf_words) >= 3
            ):
                flush()

        flush()
        return cues

    def _split_sentence_events(self, events: list[dict[str, Any]]) -> list[SubtitleCue]:
        """Chia các mốc SentenceBoundary dài thành nhiều đoạn ngắn hơn theo tỷ lệ từ."""
        cues: list[SubtitleCue] = []
        for ev in events:
            sentence = str(ev["text"]).strip()
            if not sentence:
                continue
            start_s = float(ev["offset"]) / 10_000_000.0
            dur_s = max(0.3, float(ev["duration"]) / 10_000_000.0)
            words = sentence.split()
            if len(words) <= self.subtitle_max_words:
                cues.append(SubtitleCue(start=start_s, end=start_s + dur_s, text=sentence))
                continue

            chunks = [
                words[i : i + self.subtitle_max_words]
                for i in range(0, len(words), self.subtitle_max_words)
            ]
            total_words = len(words)
            cursor = start_s
            for chunk in chunks:
                part_dur = dur_s * (len(chunk) / total_words)
                cues.append(
                    SubtitleCue(
                        start=cursor,
                        end=cursor + part_dur,
                        text=" ".join(chunk),
                    )
                )
                cursor += part_dur
        return cues

    def _fallback_cues_from_text(
        self, text: str, total_duration: float
    ) -> list[SubtitleCue]:
        """Chia thời gian phụ đề thông minh theo dấu câu (dùng cho Viettel AI & dự phòng)."""
        # Tách cụm theo dấu câu trước để khớp nhịp nghỉ tự nhiên của giọng đọc
        raw_phrases = [
            seg.strip()
            for seg in re.split(r"(?<=[.!?;:,])\s+", text.strip())
            if seg.strip()
        ]
        if not raw_phrases:
            return []

        chunks: list[tuple[str, float]] = []
        for phrase in raw_phrases:
            words = phrase.split()
            if not words:
                continue
            sub_parts = [
                " ".join(words[i : i + self.subtitle_max_words])
                for i in range(0, len(words), self.subtitle_max_words)
            ]
            for idx, part in enumerate(sub_parts):
                weight = float(max(len(part), 3))
                # Thêm trọng số nhẹ ở dấu câu cuối cụm để khớp khoảng nghỉ giọng đọc
                if idx == len(sub_parts) - 1:
                    if part.endswith((".", "!", "?")):
                        weight += 5.0
                    elif part.endswith((",", ";", ":")):
                        weight += 2.5
                chunks.append((part, weight))

        total_weight = sum(w for _, w in chunks) or 1.0
        cues: list[SubtitleCue] = []
        cursor = 0.0
        for chunk_text, weight in chunks:
            dur = total_duration * (weight / total_weight)
            cues.append(SubtitleCue(start=cursor, end=cursor + dur, text=chunk_text))
            cursor += dur
        return cues

    def _synthesize_viettel_tts(self, text: str, audio_path: Path) -> None:
        """Gọi Viettel AI TTS API (trả về file MP3)."""
        if not self.viettel_api_key or "YOUR_VIETTEL_TTS_TOKEN" in self.viettel_api_key:
            raise ValueError("Chưa cấu hình Viettel AI TTS API key.")

        url = "https://viettelai.vn/tts/speech_synthesis"
        speed = max(0.8, min(1.2, self.viettel_speed))
        payload = {
            "text": text,
            "voice": self.viettel_voice,
            "speed": speed,
            "tts_return_option": 3,  # 3 = MP3
            "token": self.viettel_api_key,
            "without_filter": self.viettel_without_filter,
        }
        headers = {"accept": "*/*", "Content-Type": "application/json"}

        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        ctype = (resp.headers.get("Content-Type") or "").lower()

        if resp.status_code != 200 or "json" in ctype or "html" in ctype:
            err_detail = resp.text[:200].replace(self.viettel_api_key, "***")
            raise RuntimeError(
                f"Viettel AI TTS lỗi HTTP {resp.status_code}: {err_detail}"
            )
        if len(resp.content) < 512:
            raise RuntimeError(
                f"Viettel AI TTS trả về dữ liệu âm thanh quá nhỏ ({len(resp.content)} bytes)."
            )

        audio_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path.write_bytes(resp.content)

    async def _synthesize_tts_async(
        self,
        text: str,
        audio_path: Path,
        voice: str | None = None,
        boundary: str | None = "WordBoundary",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        kwargs: dict[str, Any] = {
            "text": text,
            "voice": voice or self.voice,
            "rate": self.rate,
            "volume": self.volume,
            "pitch": self.pitch,
        }
        # edge-tts >= 7.x hỗ trợ tham số boundary để lấy timestamp phụ đề
        sig = inspect.signature(edge_tts.Communicate.__init__)
        if boundary and "boundary" in sig.parameters:
            kwargs["boundary"] = boundary

        communicator = edge_tts.Communicate(**kwargs)
        word_events: list[dict[str, Any]] = []
        sentence_events: list[dict[str, Any]] = []

        audio_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(audio_path, "wb") as audio_file:
                async for chunk in communicator.stream():
                    ctype = chunk.get("type")
                    if ctype == "audio":
                        audio_file.write(chunk["data"])
                    elif ctype == "WordBoundary":
                        word_events.append(chunk)
                    elif ctype == "SentenceBoundary":
                        sentence_events.append(chunk)
        except Exception:
            if audio_path.exists():
                try:
                    audio_path.unlink()
                except OSError:
                    pass
            raise

        return word_events, sentence_events

    def generate_voice_and_subtitles(
        self, text: str, audio_path: Path, srt_path: Path
    ) -> tuple[Path, Path, list[SubtitleCue], float]:
        """Tạo file MP3 giọng đọc & SRT: ưu tiên Viettel AI (nếu bật), hết quota/lỗi thì chuyển sang Edge-TTS."""
        word_events: list[dict[str, Any]] = []
        sentence_events: list[dict[str, Any]] = []
        used_provider = "edge"

        # 1. Thử Viettel AI TTS trước nếu được cấu hình
        has_viettel_key = bool(
            self.viettel_api_key and "YOUR_VIETTEL_TTS_TOKEN" not in self.viettel_api_key
        )
        if self.tts_provider == "viettel" and has_viettel_key:
            try:
                logger.info(
                    "Đang tạo giọng đọc Viettel AI TTS (%s, speed=%.1f)...",
                    self.viettel_voice,
                    self.viettel_speed,
                )
                self._synthesize_viettel_tts(text, audio_path)
                used_provider = "viettel"
            except Exception as exc:
                if audio_path.exists():
                    try:
                        audio_path.unlink()
                    except OSError:
                        pass
                logger.warning(
                    "Viettel AI TTS không khả dụng (%s) -> tự động chuyển sang Microsoft Edge-TTS!",
                    exc,
                )
        elif self.tts_provider == "viettel" and not has_viettel_key:
            logger.warning(
                "Chưa có Viettel TTS API key -> tự động dùng Microsoft Edge-TTS."
            )

        # 2. Fallback sang Microsoft Edge-TTS nếu chưa tạo được audio
        if used_provider != "viettel":
            alt_voice = (
                "vi-VN-NamMinhNeural"
                if self.voice == "vi-VN-HoaiMyNeural"
                else "vi-VN-HoaiMyNeural"
            )
            attempts: list[tuple[str, str]] = [
                (self.voice, "WordBoundary"),
                (self.voice, "SentenceBoundary"),
                (self.voice, "SentenceBoundary"),
                (alt_voice, "SentenceBoundary"),
            ]

            last_error: Exception | None = None
            for idx, (try_voice, try_boundary) in enumerate(attempts, start=1):
                try:
                    if idx == 1:
                        logger.info("Đang tạo giọng đọc Edge-TTS (%s)...", try_voice)
                    else:
                        logger.warning(
                            "Thử lại Edge-TTS lần %d (%s, %s)...",
                            idx,
                            try_voice,
                            try_boundary,
                        )
                    word_events, sentence_events = asyncio.run(
                        self._synthesize_tts_async(
                            text,
                            audio_path,
                            voice=try_voice,
                            boundary=try_boundary,
                        )
                    )
                    if audio_path.is_file() and audio_path.stat().st_size > 0:
                        last_error = None
                        break
                    raise RuntimeError("Edge-TTS trả về file âm thanh rỗng.")
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Edge-TTS lỗi (%s, %s): %s", try_voice, try_boundary, exc
                    )

            if last_error is not None or not audio_path.is_file() or audio_path.stat().st_size == 0:
                raise RuntimeError(
                    f"Edge-TTS không tạo được âm thanh sau {len(attempts)} lần thử: {last_error}"
                )

        with AudioFileClip(str(audio_path)) as probe_audio:
            duration = float(probe_audio.duration)

        if word_events:
            cues = self._group_word_events(word_events)
        elif sentence_events:
            cues = self._split_sentence_events(sentence_events)
        else:
            if used_provider == "edge":
                logger.warning(
                    "Edge-TTS không trả về metadata phụ đề, dùng thuật toán chia thời gian theo dấu câu."
                )
            cues = self._fallback_cues_from_text(text, duration)

        # Đảm bảo không có phụ đề nào vượt quá thời lượng audio
        for cue in cues:
            cue.start = max(0.0, min(cue.start, duration - 0.1))
            cue.end = max(cue.start + 0.1, min(cue.end, duration))

        self._save_srt(cues, srt_path)
        logger.info(
            "Đã tạo audio [%s] (%.2fs) và %d dòng phụ đề -> %s",
            used_provider.upper(),
            duration,
            len(cues),
            srt_path.name,
        )
        return audio_path, srt_path, cues, duration

    # =========================================================================
    # BƯỚC 4: DỰNG VIDEO DỌC 9:16 (KEN BURNS + HEADER + HARDSUB)
    # =========================================================================

    def _get_profile(self, platform: str) -> VideoProfile:
        """Tạo cấu hình dựng hình tối ưu riêng cho TikTok hoặc Facebook."""
        plat = platform.lower().strip()
        base_badge = self.header_badge or "TIN NÓNG 24H"

        if plat == "facebook":
            fb_format = str(self.video_cfg.get("facebook_format", "reel")).lower().strip()
            fb_bg = str(self.video_cfg.get("facebook_bg_mode", "blur_bg")).lower().strip()
            fb_badge = str(self.video_cfg.get("facebook_header_badge", "BẢN TIN 24H")).strip() or "BẢN TIN 24H"
            fb_footer = str(
                self.video_cfg.get(
                    "facebook_footer", "Theo dõi Page để cập nhật tin nóng mỗi ngày"
                )
            ).strip()
            if fb_format == "feed":
                return VideoProfile(
                    platform="facebook",
                    width=1080,
                    height=1350,
                    bg_mode=fb_bg,
                    zoom_ratio=0.06,
                    transition_duration=0.6,
                    badge_text=fb_badge,
                    badge_fill=(24, 119, 242, 245),
                    title_bg=(10, 25, 58, 214),
                    title_border=(56, 189, 248, 230),
                    sub_text_color=(255, 255, 255, 255),
                    sub_box_fill=(10, 32, 82, 208),
                    sub_y_ratio=0.69,
                    footer_text=fb_footer,
                    suffix="_facebook",
                    top_margin_y=56,
                    top_grad_ratio=0.32,
                    bot_grad_ratio=0.34,
                    title_font_size=48,
                    sub_font_size=48,
                    badge_font_size=30,
                )
            # Mặc định Facebook Reels (9:16 - 1080x1920)
            return VideoProfile(
                platform="facebook",
                width=self.width,
                height=self.height,
                bg_mode=fb_bg,
                zoom_ratio=0.07,
                transition_duration=0.6,
                badge_text=fb_badge,
                badge_fill=(24, 119, 242, 245),
                title_bg=(10, 25, 58, 214),
                title_border=(56, 189, 248, 230),
                sub_text_color=(255, 255, 255, 255),
                sub_box_fill=(10, 32, 82, 208),
                sub_y_ratio=0.72,
                footer_text=fb_footer,
                suffix="_facebook",
                top_margin_y=120,
                top_grad_ratio=0.28,
                bot_grad_ratio=0.32,
                title_font_size=52,
                sub_font_size=52,
                badge_font_size=34,
            )

        # Mặc định: TikTok (9:16 năng động, chữ vàng nổi bật vùng an toàn)
        return VideoProfile(
            platform="tiktok",
            width=self.width,
            height=self.height,
            bg_mode=self.bg_mode,
            zoom_ratio=max(0.08, self.zoom_ratio),
            transition_duration=min(0.45, self.transition_duration),
            badge_text=base_badge,
            badge_fill=(236, 42, 92, 245),
            title_bg=(15, 23, 42, 198),
            title_border=(250, 204, 21, 232),
            sub_text_color=(255, 232, 56, 255),
            sub_box_fill=(0, 0, 0, 178),
            sub_y_ratio=0.66,
            footer_text="",
            suffix="_tiktok",
            top_margin_y=115,
            top_grad_ratio=0.28,
            bot_grad_ratio=0.32,
            title_font_size=54,
            sub_font_size=56,
            badge_font_size=34,
        )

    def _prepare_base_image(
        self, image_path: Path, profile: VideoProfile | None = None
    ) -> Image.Image:
        """Chuẩn hóa ảnh gốc theo chế độ 'cover' hoặc 'blur_bg' của từng nền tảng."""
        w = profile.width if profile else self.width
        h = profile.height if profile else self.height
        bg_mode = profile.bg_mode if profile else self.bg_mode
        zoom_ratio = profile.zoom_ratio if profile else self.zoom_ratio

        with Image.open(image_path) as raw:
            img = raw.convert("RGB")

        scale_margin = 1.0 + zoom_ratio + 0.04
        target_w = int(math.ceil(w * scale_margin))
        target_h = int(math.ceil(h * scale_margin))

        if bg_mode == "blur_bg":
            # Nền làm mờ phủ kín + ảnh sắc nét căn giữa (giữ trọn nội dung ảnh báo)
            bg = self._resize_cover(img, target_w, target_h).filter(
                ImageFilter.GaussianBlur(radius=28)
            )
            fg_ratio = min(
                (w * 0.94) / img.width,
                (h * 0.50) / img.height,
            )
            fg_w = max(1, int(img.width * fg_ratio * scale_margin))
            fg_h = max(1, int(img.height * fg_ratio * scale_margin))
            fg = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS)
            offset_x = (target_w - fg_w) // 2
            offset_y = (target_h - fg_h) // 2
            bg.paste(fg, (offset_x, offset_y))
            return bg

        # Mặc định: 'cover' crop đầy khung hình
        return self._resize_cover(img, target_w, target_h)

    @staticmethod
    def _resize_cover(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
        src_ratio = img.width / img.height
        dst_ratio = target_w / target_h
        if src_ratio > dst_ratio:
            new_h = target_h
            new_w = int(round(target_h * src_ratio))
        else:
            new_w = target_w
            new_h = int(round(target_w / src_ratio))

        resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        left = (new_w - target_w) // 2
        top = (new_h - target_h) // 2
        return resized.crop((left, top, left + target_w, top + target_h))

    def _build_ken_burns_clip(
        self,
        image_path: Path,
        duration: float,
        motion_index: int,
        profile: VideoProfile | None = None,
    ) -> VideoClip:
        """Tạo VideoClip có chuyển động zoom/pan nhẹ nhàng (hiệu ứng Ken Burns)."""
        base_img = self._prepare_base_image(image_path, profile=profile)
        bw, bh = base_img.size
        out_w = profile.width if profile else self.width
        out_h = profile.height if profile else self.height
        zoom_ratio = profile.zoom_ratio if profile else self.zoom_ratio

        # Đổi kiểu chuyển động luân phiên giữa các ảnh để video sinh động
        mode = motion_index % 4  # 0: zoom-in, 1: zoom-out, 2: pan-right, 3: pan-left

        def make_frame(t: float) -> np.ndarray:
            progress = min(1.0, max(0.0, t / max(duration, 0.001)))
            if mode == 0:
                zoom = 1.0 + zoom_ratio * progress
                pan_x, pan_y = 0.5, 0.5
            elif mode == 1:
                zoom = 1.0 + zoom_ratio * (1.0 - progress)
                pan_x, pan_y = 0.5, 0.5
            elif mode == 2:
                zoom = 1.0 + zoom_ratio * 0.5
                pan_x = 0.25 + 0.5 * progress
                pan_y = 0.5
            else:
                zoom = 1.0 + zoom_ratio * 0.5
                pan_x = 0.75 - 0.5 * progress
                pan_y = 0.5

            crop_w = bw / zoom
            crop_h = crop_w * (out_h / out_w)
            if crop_h > bh:
                crop_h = bh / zoom
                crop_w = crop_h * (out_w / out_h)

            max_x = max(0.0, bw - crop_w)
            max_y = max(0.0, bh - crop_h)
            x1 = max_x * pan_x
            y1 = max_y * pan_y
            box = (x1, y1, x1 + crop_w, y1 + crop_h)

            frame_img = base_img.crop(box).resize(
                (out_w, out_h), Image.Resampling.BILINEAR
            )
            return np.array(frame_img)

        return VideoClip(make_frame, duration=duration)

    @staticmethod
    def _wrap_text(
        draw: ImageDraw.ImageDraw,
        text: str,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        max_width: int,
    ) -> list[str]:
        words = text.split()
        lines: list[str] = []
        current: list[str] = []
        for word in words:
            trial = " ".join(current + [word])
            bbox = draw.textbbox((0, 0), trial, font=font)
            if (bbox[2] - bbox[0]) <= max_width or not current:
                current.append(word)
            else:
                lines.append(" ".join(current))
                current = [word]
        if current:
            lines.append(" ".join(current))
        return lines

    def _render_header_overlay(
        self, headline: str, source: str, profile: VideoProfile | None = None
    ) -> np.ndarray:
        """Vẽ lớp phủ gradient + thanh tiêu đề tin tức (tùy biến theo TikTok / Facebook)."""
        p = profile or self._get_profile("tiktok")
        canvas = Image.new("RGBA", (p.width, p.height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        # 1. Dải gradient tối phía trên & dưới để chữ nổi bật tuyệt đối
        top_grad_h = int(p.height * p.top_grad_ratio)
        for y in range(top_grad_h):
            alpha = int(205 * (1.0 - y / max(top_grad_h, 1)) ** 1.3)
            draw.line([(0, y), (p.width, y)], fill=(10, 14, 24, alpha))

        bot_grad_h = int(p.height * p.bot_grad_ratio)
        for i in range(bot_grad_h):
            y = p.height - bot_grad_h + i
            alpha = int(215 * (i / max(bot_grad_h, 1)) ** 1.4)
            draw.line([(0, y), (p.width, y)], fill=(10, 14, 24, alpha))

        # 2. Nhãn nền tảng ("TIN NÓNG 24H | SOURCE" hoặc "BẢN TIN 24H | SOURCE")
        margin_x = 60
        top_y = p.top_margin_y
        badge_font = self._load_font(p.badge_font_size)
        badge_text = f"  {p.badge_text.upper()}  |  {source.upper()}  "
        badge_box = draw.textbbox((0, 0), badge_text, font=badge_font)
        bw = badge_box[2] - badge_box[0] + 26
        bh = badge_box[3] - badge_box[1] + 22

        draw.rounded_rectangle(
            [margin_x, top_y, margin_x + bw, top_y + bh],
            radius=12,
            fill=p.badge_fill,
        )
        draw.text(
            (margin_x + 13, top_y + 8),
            badge_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )

        # 3. Hộp tiêu đề chính
        title_font = self._load_font(p.title_font_size)
        max_text_w = p.width - margin_x * 2 - 44
        lines = self._wrap_text(draw, headline.upper(), title_font, max_text_w)[:3]

        line_height = int(p.title_font_size * 1.26)
        box_top = top_y + bh + 18
        box_bottom = box_top + len(lines) * line_height + 34

        draw.rounded_rectangle(
            [margin_x, box_top, p.width - margin_x, box_bottom],
            radius=18,
            fill=p.title_bg,
            outline=p.title_border,
            width=3,
        )

        y_cursor = box_top + 18
        for line in lines:
            draw.text(
                (margin_x + 24, y_cursor),
                line,
                font=title_font,
                fill=(255, 255, 255, 255),
                stroke_width=2,
                stroke_fill=(0, 0, 0, 220),
            )
            y_cursor += line_height

        # 4. Thanh kêu gọi theo dõi Page cho Facebook
        if p.footer_text:
            footer_font = self._load_font(28)
            f_box = draw.textbbox((0, 0), p.footer_text, font=footer_font)
            fw = f_box[2] - f_box[0]
            fh = f_box[3] - f_box[1]
            pad_x, pad_y = 36, 15
            pill_h = fh + pad_y * 2
            pill_w = fw + pad_x * 2
            fy = p.height - (82 if p.height <= 1400 else 165)
            fx0 = (p.width - pill_w) // 2
            draw.rounded_rectangle(
                [fx0, fy, fx0 + pill_w, fy + pill_h],
                radius=pill_h // 2,
                fill=(24, 119, 242, 230),
                outline=(125, 211, 252, 160),
                width=2,
            )
            draw.text(
                (fx0 + pad_x - f_box[0], fy + pad_y - f_box[1]),
                p.footer_text,
                font=footer_font,
                fill=(255, 255, 255, 255),
            )

        return np.array(canvas)

    def _render_subtitle_frame(
        self, text: str, profile: VideoProfile | None = None
    ) -> np.ndarray:
        """Vẽ một dòng phụ đề hardsub nổi bật theo phong cách TikTok hoặc Facebook."""
        p = profile or self._get_profile("tiktok")
        sub_h = 250
        canvas = Image.new("RGBA", (p.width, sub_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        font = self._load_font(p.sub_font_size)
        max_text_w = p.width - 130
        lines = self._wrap_text(draw, text, font, max_text_w)[:2]

        line_h = int(p.sub_font_size * 1.28)
        total_h = len(lines) * line_h
        max_line_w = 0
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            max_line_w = max(max_line_w, bbox[2] - bbox[0])

        pad_x, pad_y = 32, 20
        box_w = min(p.width - 68, max_line_w + pad_x * 2)
        box_h = total_h + pad_y * 2
        x0 = (p.width - box_w) // 2
        y0 = (sub_h - box_h) // 2

        draw.rounded_rectangle(
            [x0, y0, x0 + box_w, y0 + box_h],
            radius=20,
            fill=p.sub_box_fill,
        )

        y_cursor = y0 + pad_y
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            lw = bbox[2] - bbox[0]
            lx = (p.width - lw) // 2
            draw.text(
                (lx, y_cursor),
                line,
                font=font,
                fill=p.sub_text_color,
                stroke_width=4 if p.platform == "tiktok" else 2,
                stroke_fill=(0, 0, 0, 255),
            )
            y_cursor += line_h

        return np.array(canvas)

    def _render_variant(
        self,
        slug: str,
        headline: str,
        source: str,
        image_paths: list[Path],
        audio_path: Path,
        srt_path: Path,
        cues: list[SubtitleCue],
        voice_duration: float,
        profile: VideoProfile,
    ) -> RenderResult:
        """Dựng 1 file MP4 theo đúng thông số nền tảng từ audio/SRT đã tạo sẵn."""
        total_duration = voice_duration + 0.4
        out_name = f"{slug}{profile.suffix}.mp4"
        video_path = self.output_dir / out_name
        resolution = f"{profile.width}x{profile.height}"

        logger.info(
            "Đang dựng video [%s] (%s, %.2fs, bg=%s) từ %d ảnh...",
            profile.platform.upper(),
            resolution,
            total_duration,
            profile.bg_mode,
            len(image_paths),
        )

        clips_to_close: list[Any] = []
        try:
            num_imgs = len(image_paths)
            trans = (
                min(profile.transition_duration, total_duration / (num_imgs * 3))
                if num_imgs > 1
                else 0.0
            )
            base_slide_dur = (total_duration + trans * (num_imgs - 1)) / num_imgs

            bg_layers: list[Any] = []
            for idx, img_path in enumerate(image_paths):
                slide = self._build_ken_burns_clip(
                    img_path, base_slide_dur, idx, profile=profile
                )
                start_t = idx * (base_slide_dur - trans)
                slide = _set_start(slide, start_t)
                if idx > 0 and trans > 0:
                    slide = _apply_crossfade_in(slide, trans)
                bg_layers.append(slide)
                clips_to_close.append(slide)

            header_rgba = self._render_header_overlay(headline, source, profile=profile)
            header_clip = _set_duration(ImageClip(header_rgba), total_duration)
            clips_to_close.append(header_clip)

            sub_y_pos = int(profile.height * profile.sub_y_ratio)
            sub_clips: list[Any] = []
            for cue in cues:
                cue_dur = max(0.15, cue.end - cue.start)
                sub_rgba = self._render_subtitle_frame(cue.text, profile=profile)
                sub_clip = ImageClip(sub_rgba)
                sub_clip = _set_start(sub_clip, cue.start)
                sub_clip = _set_duration(sub_clip, cue_dur)
                sub_clip = _set_position(sub_clip, ("center", sub_y_pos))
                sub_clips.append(sub_clip)
                clips_to_close.append(sub_clip)

            final_video = CompositeVideoClip(
                [*bg_layers, header_clip, *sub_clips],
                size=(profile.width, profile.height),
            )
            final_video = _set_duration(final_video, total_duration)
            clips_to_close.append(final_video)

            voice_clip = AudioFileClip(str(audio_path))
            clips_to_close.append(voice_clip)

            final_audio = voice_clip
            if self.bg_music_path and Path(self.bg_music_path).is_file():
                try:
                    bgm = AudioFileClip(self.bg_music_path)
                    clips_to_close.append(bgm)
                    if bgm.duration < total_duration:
                        loops = int(math.ceil(total_duration / bgm.duration))
                        bgm = concatenate_audioclips([bgm] * loops)
                        clips_to_close.append(bgm)
                    bgm = (
                        bgm.subclipped(0, total_duration)
                        if MOVIEPY_V2
                        else bgm.subclip(0, total_duration)
                    )
                    bgm = _scale_volume(bgm, self.bg_music_volume)
                    final_audio = CompositeAudioClip([voice_clip, bgm])
                    clips_to_close.append(final_audio)
                except Exception as exc:
                    logger.warning(
                        "Không thể chèn nhạc nền (%s): %s", self.bg_music_path, exc
                    )

            final_video = _set_audio(final_video, final_audio)

            final_video.write_videofile(
                str(video_path),
                fps=self.fps,
                codec="libx264",
                audio_codec="aac",
                audio_bitrate="192k",
                preset="medium",
                threads=4,
                ffmpeg_params=["-pix_fmt", "yuv420p", "-movflags", "+faststart"],
                logger=None,
            )

            logger.info("Xuất video [%s] thành công -> %s", profile.platform.upper(), video_path)
            return RenderResult(
                video_path=video_path,
                audio_path=audio_path,
                srt_path=srt_path,
                duration=total_duration,
                platform=profile.platform,
                resolution=resolution,
            )
        finally:
            for clip in clips_to_close:
                try:
                    clip.close()
                except Exception:
                    pass

    def build_video_variants(
        self,
        slug: str,
        headline: str,
        source: str,
        spoken_script: str,
        image_paths: list[Path],
        platforms: list[str] | None = None,
    ) -> dict[str, RenderResult]:
        """Tạo giọng đọc Edge-TTS 1 lần rồi xuất video riêng cho từng nền tảng (tiktok, facebook)."""
        if not image_paths:
            raise ValueError("Cần ít nhất 1 hình ảnh để dựng video.")

        selected = [p.lower().strip() for p in (platforms or ["tiktok", "facebook"])]
        selected = [p for p in dict.fromkeys(selected) if p in ("tiktok", "facebook")]
        if not selected:
            selected = ["tiktok", "facebook"]

        work_dir = self.temp_dir / slug
        work_dir.mkdir(parents=True, exist_ok=True)
        audio_path = work_dir / f"{slug}.mp3"
        srt_path = self.output_dir / f"{slug}.srt"

        audio_path, srt_path, cues, voice_duration = self.generate_voice_and_subtitles(
            spoken_script, audio_path, srt_path
        )

        results: dict[str, RenderResult] = {}
        for plat in selected:
            profile = self._get_profile(plat)
            results[plat] = self._render_variant(
                slug=slug,
                headline=headline,
                source=source,
                image_paths=image_paths,
                audio_path=audio_path,
                srt_path=srt_path,
                cues=cues,
                voice_duration=voice_duration,
                profile=profile,
            )
        return results

    def build_video(
        self,
        slug: str,
        headline: str,
        source: str,
        spoken_script: str,
        image_paths: list[Path],
        platform: str = "tiktok",
    ) -> RenderResult:
        """Hàm tương thích ngược: dựng 1 video cho nền tảng chỉ định."""
        variants = self.build_video_variants(
            slug=slug,
            headline=headline,
            source=source,
            spoken_script=spoken_script,
            image_paths=image_paths,
            platforms=[platform],
        )
        return next(iter(variants.values()))
