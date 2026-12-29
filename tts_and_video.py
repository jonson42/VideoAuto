"""
tts_and_video.py - Module tạo giọng đọc tiếng Việt + phụ đề SRT bằng edge-tts
và dựng video dọc 9:16 (1080x1920) có hiệu ứng zoom/pan, thanh tiêu đề và hardsub
bằng MoviePy + Pillow (không cần cài ImageMagick).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import edge_tts
import numpy as np
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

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

        # Video settings (tối ưu chất lượng HD tràn viền, tránh bị FB/TikTok phạt viền đen)
        self.width: int = int(self.video_cfg.get("width", 1080))
        self.height: int = int(self.video_cfg.get("height", 1920))
        self.fps: int = int(self.video_cfg.get("fps", 30))
        self.bg_mode: str = str(self.video_cfg.get("bg_mode", "cover")).lower()
        self.zoom_ratio: float = float(self.video_cfg.get("zoom_ratio", 0.14))
        self.transition_duration: float = float(
            self.video_cfg.get("transition_duration", 0.45)
        )
        self.target_shot_duration: float = float(
            self.video_cfg.get("target_shot_duration", 6.0)
        )
        self.video_bitrate: str = str(self.video_cfg.get("bitrate", "8000k"))
        self.enhance_images: bool = bool(self.video_cfg.get("enhance_images", True))
        self.show_progress_bar: bool = bool(
            self.video_cfg.get("show_progress_bar", True)
        )
        self.auto_ambient_bgm: bool = bool(
            self.video_cfg.get("auto_ambient_bgm", True)
        )
        self.header_badge: str = self.video_cfg.get("header_badge", "TIN NÓNG 24H")
        self.enable_logo: bool = bool(self.video_cfg.get("enable_logo", True))
        self.logo_path: str = str(
            self.video_cfg.get("logo_path", "assets/penguin_logo.png")
        ).strip()
        self.logo_size: int = int(self.video_cfg.get("logo_size", 138))
        self.logo_position: str = (
            str(self.video_cfg.get("logo_position", "top_right")).lower().strip()
            or "top_right"
        )
        self.logo_opacity: float = max(
            0.15, min(1.0, float(self.video_cfg.get("logo_opacity", 0.96)))
        )
        self.bg_music_path: str = self.video_cfg.get("bg_music_path", "")
        self.bg_music_volume: float = float(
            self.video_cfg.get("bg_music_volume", 0.08)
        )
        # Video kết (Outro bản quyền riêng - hỗ trợ ghi đè bằng biến môi trường/Secret OUTRO_ENABLED)
        outro_env = os.getenv("OUTRO_ENABLED", "").strip().lower()
        if outro_env in ("1", "true", "yes", "on"):
            self.outro_enabled = True
        elif outro_env in ("0", "false", "no", "off"):
            self.outro_enabled = False
        else:
            self.outro_enabled = bool(self.video_cfg.get("outro_enabled", True))
        self.outro_video_path: str = str(
            self.video_cfg.get("outro_video_path", "data/video_ended.mp4")
        ).strip()
        self.outro_mode: str = (
            str(self.video_cfg.get("outro_mode", "blur_bg")).lower().strip()
            or "blur_bg"
        )
        try:
            self.outro_max_duration: float = max(
                0.0, float(self.video_cfg.get("outro_max_duration", 0) or 0)
            )
        except (TypeError, ValueError):
            self.outro_max_duration = 0.0
        try:
            self.outro_transition: float = max(
                0.0, min(1.5, float(self.video_cfg.get("outro_transition", 0.5)))
            )
        except (TypeError, ValueError):
            self.outro_transition = 0.5
        try:
            self.outro_volume: float = max(
                0.0, min(2.0, float(self.video_cfg.get("outro_volume", 1.0)))
            )
        except (TypeError, ValueError):
            self.outro_volume = 1.0
        self.outro_label: str = (
            str(self.video_cfg.get("outro_label", "TIN NÓNG 2026  •  BẢN QUYỀN")).strip()
            or "TIN NÓNG 2026  •  BẢN QUYỀN"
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
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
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
            # Mặc định dùng 'cover' full-bleed tràn viền để tránh bị Facebook Reels phạt 'video có đường viền'
            fb_bg = str(self.video_cfg.get("facebook_bg_mode", "cover")).lower().strip()
            fb_badge = str(self.video_cfg.get("facebook_header_badge", "BẢN TIN 24H")).strip() or "BẢN TIN 24H"
            # Bỏ thanh footer chữ xanh lặp lại gây cảm giác template tĩnh (chỉ hiện nếu user chủ động bật show_facebook_footer)
            fb_footer = (
                str(self.video_cfg.get("facebook_footer", "")).strip()
                if self.video_cfg.get("show_facebook_footer", False)
                else ""
            )
            if fb_format == "feed":
                return VideoProfile(
                    platform="facebook",
                    width=1080,
                    height=1350,
                    bg_mode=fb_bg,
                    zoom_ratio=0.11,
                    transition_duration=0.45,
                    badge_text=fb_badge,
                    badge_fill=(24, 119, 242, 232),
                    title_bg=(0, 0, 0, 0),
                    title_border=(0, 0, 0, 0),
                    sub_text_color=(255, 255, 255, 255),
                    sub_box_fill=(8, 15, 32, 138),
                    sub_y_ratio=0.71,
                    footer_text=fb_footer,
                    suffix="_facebook",
                    top_margin_y=54,
                    top_grad_ratio=0.20,
                    bot_grad_ratio=0.0,
                    title_font_size=46,
                    sub_font_size=48,
                    badge_font_size=28,
                )
            # Mặc định Facebook Reels (9:16 - 1080x1920 tràn viền sạch, HD sắc nét)
            return VideoProfile(
                platform="facebook",
                width=self.width,
                height=self.height,
                bg_mode=fb_bg,
                zoom_ratio=max(0.12, self.zoom_ratio),
                transition_duration=0.45,
                badge_text=fb_badge,
                badge_fill=(24, 119, 242, 232),
                title_bg=(0, 0, 0, 0),
                title_border=(0, 0, 0, 0),
                sub_text_color=(255, 255, 255, 255),
                sub_box_fill=(8, 15, 32, 138),
                sub_y_ratio=0.70,
                footer_text=fb_footer,
                suffix="_facebook",
                top_margin_y=118,
                top_grad_ratio=0.19,
                bot_grad_ratio=0.0,
                title_font_size=48,
                sub_font_size=50,
                badge_font_size=30,
            )

        # Mặc định: TikTok (9:16 tràn viền năng động, chữ vàng sắc nét vùng an toàn)
        return VideoProfile(
            platform="tiktok",
            width=self.width,
            height=self.height,
            bg_mode=self.bg_mode,
            zoom_ratio=max(0.12, self.zoom_ratio),
            transition_duration=min(0.45, self.transition_duration),
            badge_text=base_badge,
            badge_fill=(225, 29, 72, 232),
            title_bg=(0, 0, 0, 0),
            title_border=(0, 0, 0, 0),
            sub_text_color=(255, 236, 72, 255),
            sub_box_fill=(8, 12, 22, 132),
            sub_y_ratio=0.68,
            footer_text="",
            suffix="_tiktok",
            top_margin_y=115,
            top_grad_ratio=0.19,
            bot_grad_ratio=0.0,
            title_font_size=48,
            sub_font_size=52,
            badge_font_size=30,
        )

    def _enhance_photo(self, img: Image.Image) -> Image.Image:
        """Tăng nhẹ độ sắc nét, tương phản và màu sắc để video đạt chuẩn HD rõ nét."""
        if not self.enhance_images:
            return img
        img = ImageEnhance.Contrast(img).enhance(1.07)
        img = ImageEnhance.Color(img).enhance(1.08)
        img = img.filter(ImageFilter.UnsharpMask(radius=1.4, percent=130, threshold=2))
        return img

    @staticmethod
    def _compose_feathered_fullbleed(
        img: Image.Image, target_w: int, target_h: int
    ) -> Image.Image:
        """
        Hòa trộn mềm ảnh ngang vào nền tràn viền 9:16 bằng mặt nạ chuyển sắc mượt ở mép trên/dưới:
        - Giữ ảnh gốc sắc nét không bị phóng quá 2x gây bể hình / cắt mất mặt nhân vật.
        - KHÔNG tạo đường viền cắt cứng (borderless) để đạt chuẩn chất lượng Facebook Reels.
        """
        bg = TTSAndVideoBuilder._resize_cover(img, target_w, target_h).filter(
            ImageFilter.GaussianBlur(radius=34)
        )
        bg = ImageEnhance.Brightness(bg).enhance(0.86)

        # Phóng vừa khít chiều ngang target_w để ảnh sắc nét tự nhiên
        fg_w = target_w
        fg_h = max(1, int(round(target_w * (img.height / max(img.width, 1)))))
        max_fg_h = int(target_h * 0.78)
        if fg_h > max_fg_h:
            fg_h = max_fg_h
            fg_w = max(1, int(round(fg_h * (img.width / max(img.height, 1)))))
        fg = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS).convert("RGBA")

        # Tạo mặt nạ feather mềm ở 14% mép trên & mép dưới để hòa liền mạch vào nền (không có đường viền cứng)
        fade_px = max(24, int(fg_h * 0.14))
        alpha_col = np.full(fg_h, 255, dtype=np.uint8)
        ramp = np.linspace(0, 255, fade_px, dtype=np.float32)
        # Smoothstep ramp để chuyển tiếp cực êm
        ramp_smooth = ((ramp / 255.0) ** 1.3 * 255.0).astype(np.uint8)
        alpha_col[:fade_px] = ramp_smooth
        alpha_col[-fade_px:] = ramp_smooth[::-1]
        mask_arr = np.tile(alpha_col[:, None], (1, fg_w))
        fg.putalpha(Image.fromarray(mask_arr, mode="L"))

        canvas = bg.convert("RGBA")
        offset_x = (target_w - fg_w) // 2
        offset_y = (target_h - fg_h) // 2
        canvas.alpha_composite(fg, (offset_x, offset_y))
        return canvas.convert("RGB")

    def _prepare_base_image(
        self, image_path: Path, profile: VideoProfile | None = None
    ) -> Image.Image:
        """Chuẩn hóa ảnh gốc theo chế độ 'cover' (tràn viền HD, tự chống bể hình) hoặc 'blur_bg'."""
        w = profile.width if profile else self.width
        h = profile.height if profile else self.height
        bg_mode = profile.bg_mode if profile else self.bg_mode
        zoom_ratio = profile.zoom_ratio if profile else self.zoom_ratio

        with Image.open(image_path) as raw:
            img = self._enhance_photo(raw.convert("RGB"))

        scale_margin = 1.0 + zoom_ratio + 0.06
        target_w = int(math.ceil(w * scale_margin))
        target_h = int(math.ceil(h * scale_margin))

        if bg_mode == "blur_bg":
            return self._compose_feathered_fullbleed(img, target_w, target_h)

        # Kiểm tra hệ số phóng to nếu crop 'cover' full 9:16:
        # Nếu ảnh quá ngang/thấp (phải phóng > 2.4x gây bể hình và cắt nửa mặt), tự động hòa trộn mềm full-bleed!
        src_ratio = img.width / max(img.height, 1)
        dst_ratio = target_w / max(target_h, 1)
        upscale_factor = (
            target_h / max(img.height, 1)
            if src_ratio > dst_ratio
            else target_w / max(img.width, 1)
        )
        if upscale_factor > 2.4 and img.width > img.height * 1.15:
            logger.info(
                "Ảnh ngang (%dx%d) sẽ bị bể nếu phóng %.1fx -> áp dụng hòa trộn mềm tràn viền giữ nét.",
                img.width,
                img.height,
                upscale_factor,
            )
            return self._compose_feathered_fullbleed(img, target_w, target_h)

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
        base_img: Image.Image,
        duration: float,
        motion_index: int,
        profile: VideoProfile | None = None,
        total_video_duration: float = 0.0,
        shot_start_time: float = 0.0,
    ) -> VideoClip:
        """Tạo VideoClip HD chuyển động ease-in-out đa góc kèm thanh tiến độ siêu mảnh."""
        bw, bh = base_img.size
        out_w = profile.width if profile else self.width
        out_h = profile.height if profile else self.height
        zoom_ratio = profile.zoom_ratio if profile else self.zoom_ratio
        bar_color = (24, 119, 242) if (profile and profile.platform == "facebook") else (244, 63, 94)

        mode = motion_index % 6

        def make_frame(t: float) -> np.ndarray:
            raw_p = min(1.0, max(0.0, t / max(duration, 0.001)))
            progress = raw_p * raw_p * (3.0 - 2.0 * raw_p)

            if mode == 0:
                zoom = 1.0 + zoom_ratio * progress
                pan_x, pan_y = 0.5, 0.46
            elif mode == 1:
                zoom = 1.0 + zoom_ratio * (1.0 - progress)
                pan_x, pan_y = 0.5, 0.52
            elif mode == 2:
                zoom = 1.0 + zoom_ratio * 0.72
                pan_x = 0.20 + 0.60 * progress
                pan_y = 0.48
            elif mode == 3:
                zoom = 1.0 + zoom_ratio * 0.72
                pan_x = 0.80 - 0.60 * progress
                pan_y = 0.52
            elif mode == 4:
                zoom = 1.04 + zoom_ratio * 0.60 * progress
                pan_x = 0.30 + 0.40 * progress
                pan_y = 0.35 + 0.30 * progress
            else:
                zoom = 1.04 + zoom_ratio * 0.60 * (1.0 - progress)
                pan_x = 0.70 - 0.40 * progress
                pan_y = 0.65 - 0.30 * progress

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
                (out_w, out_h), Image.Resampling.BICUBIC
            )
            arr = np.array(frame_img)

            if self.show_progress_bar and total_video_duration > 0:
                global_p = min(
                    1.0, max(0.0, (shot_start_time + t) / total_video_duration)
                )
                bar_w = int(out_w * global_p)
                if bar_w > 0:
                    arr[0:5, 0:bar_w] = bar_color

            return arr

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

    def _load_brand_logo(self, size: int) -> Image.Image | None:
        """Tải biểu tượng độc quyền của kênh (mặc định: chim cánh cụt đọc báo)."""
        if not self.enable_logo or not self.logo_path:
            return None
        candidate = Path(self.logo_path)
        if not candidate.is_absolute():
            candidate = Path(__file__).resolve().parent / candidate
        if not candidate.is_file():
            logger.debug("Không tìm thấy file logo thương hiệu: %s", candidate)
            return None
        try:
            with Image.open(candidate) as raw:
                logo = raw.convert("RGBA").resize(
                    (size, size), Image.Resampling.LANCZOS
                )
            if self.logo_opacity < 0.999:
                r, g, b, a = logo.split()
                a = a.point(lambda px: int(px * self.logo_opacity))
                logo = Image.merge("RGBA", (r, g, b, a))
            return logo
        except Exception as exc:
            logger.warning("Không thể tải logo thương hiệu (%s): %s", candidate, exc)
            return None

    def _render_header_overlay(
        self,
        headline: str,
        source: str,
        profile: VideoProfile | None = None,
        topic: str = "",
    ) -> np.ndarray:
        """
        Vẽ tiêu đề sạch KHÔNG VIỀN HỘP (borderless editorial style)
        kèm biểu tượng thương hiệu độc quyền (mặc định: chim cánh cụt đọc báo).
        """
        p = profile or self._get_profile("tiktok")
        canvas = Image.new("RGBA", (p.width, p.height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        # 1. Phủ bóng nhẹ vùng trên (không tạo dải đen đặc)
        if p.top_grad_ratio > 0:
            top_grad_h = int(p.height * p.top_grad_ratio)
            for y in range(top_grad_h):
                alpha = int(125 * (1.0 - y / max(top_grad_h, 1)) ** 1.6)
                draw.line([(0, y), (p.width, y)], fill=(8, 12, 22, alpha))

        if p.bot_grad_ratio > 0:
            bot_grad_h = int(p.height * p.bot_grad_ratio)
            for i in range(bot_grad_h):
                y = p.height - bot_grad_h + i
                alpha = int(115 * (i / max(bot_grad_h, 1)) ** 1.6)
                draw.line([(0, y), (p.width, y)], fill=(8, 12, 22, alpha))

        margin_x = 52
        top_y = p.top_margin_y

        # Chuẩn bị biểu tượng độc quyền của kênh (chừa khoảng trống tự động để không đè chữ)
        logo_size = min(max(72, self.logo_size), 220)
        if p.height <= 1400:
            logo_size = int(logo_size * 0.88)
        logo_img = self._load_brand_logo(logo_size)

        text_left_x = margin_x
        text_right_reserve = margin_x
        if logo_img is not None:
            if self.logo_position == "top_right":
                lx = p.width - margin_x - logo_size
                ly = max(24, top_y - 12)
                canvas.alpha_composite(logo_img, (lx, ly))
                text_right_reserve = margin_x + logo_size + 22
            elif self.logo_position == "top_left":
                lx = margin_x
                ly = max(24, top_y - 12)
                canvas.alpha_composite(logo_img, (lx, ly))
                text_left_x = margin_x + logo_size + 22
            elif self.logo_position == "bottom_left":
                lx = margin_x
                ly = p.height - logo_size - (110 if p.height <= 1400 else 250)
                canvas.alpha_composite(logo_img, (lx, ly))
            elif self.logo_position == "bottom_right":
                lx = p.width - margin_x - logo_size
                ly = p.height - logo_size - (110 if p.height <= 1400 else 250)
                canvas.alpha_composite(logo_img, (lx, ly))

        avail_text_w = max(320, p.width - text_left_x - text_right_reserve)

        # 2. Nhãn chủ đề gọn gàng: "BẢN TIN 24H  •  <CHỦ ĐỀ>"
        badge_font = self._load_font(p.badge_font_size)
        topic_label = topic.upper() if topic else source.upper()
        badge_text = f" {p.badge_text.upper()}  •  {topic_label} "
        badge_box = draw.textbbox((0, 0), badge_text, font=badge_font)
        bw = min(avail_text_w, badge_box[2] - badge_box[0] + 24)
        bh = badge_box[3] - badge_box[1] + 20

        draw.rounded_rectangle(
            [text_left_x, top_y, text_left_x + bw, top_y + bh],
            radius=10,
            fill=p.badge_fill,
        )
        draw.text(
            (text_left_x + 12, top_y + 7),
            badge_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )

        # 3. Tiêu đề trực tiếp trên ảnh KHÔNG khung viền hộp (tối đa 2 dòng gọn gàng)
        title_font = self._load_font(p.title_font_size)
        lines = self._wrap_text(draw, headline, title_font, avail_text_w)[:2]

        line_height = int(p.title_font_size * 1.28)
        y_cursor = top_y + bh + 16
        for line in lines:
            draw.text(
                (text_left_x + 3, y_cursor + 4),
                line,
                font=title_font,
                fill=(0, 0, 0, 175),
            )
            draw.text(
                (text_left_x, y_cursor),
                line,
                font=title_font,
                fill=(255, 255, 255, 255),
                stroke_width=3,
                stroke_fill=(8, 12, 22, 225),
            )
            y_cursor += line_height

        # 4. Thanh footer tùy chọn (mặc định tắt để tránh cảm giác khung tĩnh)
        if p.footer_text:
            footer_font = self._load_font(26)
            f_box = draw.textbbox((0, 0), p.footer_text, font=footer_font)
            fw = f_box[2] - f_box[0]
            fh = f_box[3] - f_box[1]
            pad_x, pad_y = 28, 12
            pill_h = fh + pad_y * 2
            pill_w = fw + pad_x * 2
            fy = p.height - (76 if p.height <= 1400 else 150)
            fx0 = (p.width - pill_w) // 2
            draw.rounded_rectangle(
                [fx0, fy, fx0 + pill_w, fy + pill_h],
                radius=pill_h // 2,
                fill=(15, 23, 42, 165),
            )
            draw.text(
                (fx0 + pad_x - f_box[0], fy + pad_y - f_box[1]),
                p.footer_text,
                font=footer_font,
                fill=(255, 255, 255, 235),
            )

        return np.array(canvas)

    def _render_subtitle_frame(
        self, text: str, profile: VideoProfile | None = None
    ) -> np.ndarray:
        """Vẽ phụ đề hardsub gọn, sắc nét, nền trong nhẹ không che khuất khung hình."""
        p = profile or self._get_profile("tiktok")
        sub_h = 220
        canvas = Image.new("RGBA", (p.width, sub_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        font = self._load_font(p.sub_font_size)
        max_text_w = p.width - 140
        lines = self._wrap_text(draw, text, font, max_text_w)[:2]

        line_h = int(p.sub_font_size * 1.28)
        total_h = len(lines) * line_h
        max_line_w = 0
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            max_line_w = max(max_line_w, bbox[2] - bbox[0])

        pad_x, pad_y = 26, 14
        box_w = min(p.width - 76, max_line_w + pad_x * 2)
        box_h = total_h + pad_y * 2
        x0 = (p.width - box_w) // 2
        y0 = (sub_h - box_h) // 2

        draw.rounded_rectangle(
            [x0, y0, x0 + box_w, y0 + box_h],
            radius=16,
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
                stroke_width=4 if p.platform == "tiktok" else 3,
                stroke_fill=(0, 0, 0, 245),
            )
            y_cursor += line_h

        return np.array(canvas)

    @staticmethod
    def _generate_ambient_bgm(
        duration: float, out_wav: Path, sample_rate: int = 22050
    ) -> Path:
        """Tạo nhạc nền bản tin ambient nhẹ nhàng không bản quyền bằng NumPy."""
        n_samples = int(math.ceil(duration * sample_rate))
        t = np.linspace(0.0, duration, n_samples, endpoint=False, dtype=np.float32)

        pad = (
            0.35 * np.sin(2 * np.pi * 130.81 * t)
            + 0.28 * np.sin(2 * np.pi * 196.00 * t)
            + 0.20 * np.sin(2 * np.pi * 246.94 * t)
            + 0.14 * np.sin(2 * np.pi * 293.66 * t)
        )
        pulse = 0.78 + 0.22 * np.sin(2 * np.pi * 1.2 * t)
        signal = pad * pulse * 0.22

        fade_in = min(n_samples, int(1.2 * sample_rate))
        fade_out = min(n_samples, int(1.5 * sample_rate))
        if fade_in > 0:
            signal[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)
        if fade_out > 0:
            signal[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)

        pcm = np.clip(signal * 32767.0, -32767, 32767).astype(np.int16)
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm.tobytes())
        return out_wav

    # =========================================================================
    # GHÉP VIDEO KẾT (OUTRO BẢN QUYỀN RIÊNG) BẰNG FFMPEG
    # =========================================================================

    @staticmethod
    def _resolve_ffmpeg_exe() -> str:
        found = shutil.which("ffmpeg")
        if found:
            return found
        try:
            import imageio_ffmpeg

            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception as exc:
            raise RuntimeError("Không tìm thấy ffmpeg để ghép video kết.") from exc

    @staticmethod
    def _probe_media_info(media_path: Path) -> dict[str, Any]:
        """Đọc thông số duration, kích thước và trạng thái audio của file MP4."""
        info: dict[str, Any] = {
            "duration": 0.0,
            "width": 0,
            "height": 0,
            "has_audio": False,
        }
        ffprobe_exe = shutil.which("ffprobe")
        if not ffprobe_exe:
            return info
        try:
            proc = subprocess.run(
                [
                    ffprobe_exe,
                    "-v",
                    "error",
                    "-show_format",
                    "-show_streams",
                    "-of",
                    "json",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            if proc.returncode != 0 or not proc.stdout:
                return info
            data = json.loads(proc.stdout)
            info["duration"] = float(data.get("format", {}).get("duration") or 0.0)
            for stream in data.get("streams", []):
                ctype = stream.get("codec_type")
                if ctype == "video" and not info["width"]:
                    info["width"] = int(stream.get("width") or 0)
                    info["height"] = int(stream.get("height") or 0)
                elif ctype == "audio":
                    info["has_audio"] = True
        except Exception as exc:
            logger.debug("Không đọc được ffprobe cho %s: %s", media_path, exc)
        return info

    def _render_outro_overlay(
        self,
        profile: VideoProfile,
        fg_w: int,
        fg_h: int,
        out_png: Path,
    ) -> Path:
        """Tạo lớp phủ thương hiệu riêng (khung viền, nhãn bản quyền, logo cánh cụt, CTA)."""
        w, h = profile.width, profile.height
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        fg_x = (w - fg_w) // 2
        fg_y = (h - fg_h) // 2
        fg_bot = fg_y + fg_h

        accent_primary = (
            (236, 42, 92, 240) if profile.platform == "tiktok" else (24, 119, 242, 240)
        )
        accent_line = (
            (250, 204, 21, 225) if profile.platform == "tiktok" else (56, 189, 248, 225)
        )
        cta_text = (
            "Nhấn Theo Dõi & Bình Luận để cập nhật tin nóng!"
            if profile.platform == "tiktok"
            else "Theo dõi Page để không bỏ lỡ bản tin mới nhất!"
        )

        # 1. Đường viền sáng mỏng ôm cạnh trên/dưới khung video kết (giống khung studio)
        if self.outro_mode != "cover" and fg_h < h - 40:
            draw.rectangle([0, max(0, fg_y - 5), w, fg_y], fill=accent_line)
            draw.rectangle([0, fg_bot, w, min(h, fg_bot + 5)], fill=accent_line)

        # 2. Nhãn bản quyền phía trên video kết
        badge_font = self._load_font(34 if h >= 1600 else 30)
        b_box = draw.textbbox((0, 0), self.outro_label, font=badge_font)
        bw = b_box[2] - b_box[0]
        bh = b_box[3] - b_box[1]
        pad_x, pad_y = 34, 16
        pill_w = min(w - 90, bw + pad_x * 2)
        pill_h = bh + pad_y * 2
        pill_x = (w - pill_w) // 2
        if self.outro_mode != "cover" and fg_y > pill_h + 70:
            pill_y = fg_y - pill_h - 46
        else:
            pill_y = 110
        draw.rounded_rectangle(
            [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
            radius=pill_h // 2,
            fill=accent_primary,
            outline=(255, 255, 255, 195),
            width=2,
        )
        draw.text(
            (pill_x + (pill_w - bw) // 2 - b_box[0], pill_y + pad_y - b_box[1]),
            self.outro_label,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )

        # 3. Logo chim cánh cụt độc quyền ở trên giữa (và che góc watermark nhỏ nếu blur_bg)
        if self.enable_logo:
            top_logo_size = 160 if h >= 1600 else 128
            top_logo = self._load_brand_logo(top_logo_size)
            if top_logo is not None and self.outro_mode != "cover" and pill_y > top_logo_size + 60:
                lx = (w - top_logo.width) // 2
                ly = pill_y - top_logo.height - 28
                canvas.alpha_composite(top_logo, (lx, ly))

            # Huy hiệu cánh cụt nhỏ đặt gọn góc dưới phải khung video để đồng bộ bản quyền
            if self.outro_mode != "cover":
                corner_size = 112 if w >= 1000 else 86
                corner_logo = self._load_brand_logo(corner_size)
                if corner_logo is not None:
                    cx = fg_x + fg_w - corner_logo.width - 28
                    cy = fg_bot - corner_logo.height - 26
                    canvas.alpha_composite(corner_logo, (cx, cy))

        # 4. Nút CTA phía dưới video kết + dòng bản quyền nhỏ
        if self.outro_mode != "cover" and (h - fg_bot) > 170:
            cta_font = self._load_font(30 if h >= 1600 else 26)
            c_box = draw.textbbox((0, 0), cta_text, font=cta_font)
            cw = c_box[2] - c_box[0]
            ch = c_box[3] - c_box[1]
            c_pad_x, c_pad_y = 34, 15
            c_pill_w = min(w - 84, cw + c_pad_x * 2)
            c_pill_h = ch + c_pad_y * 2
            cx0 = (w - c_pill_w) // 2
            cy0 = fg_bot + 52
            draw.rounded_rectangle(
                [cx0, cy0, cx0 + c_pill_w, cy0 + c_pill_h],
                radius=c_pill_h // 2,
                fill=(10, 18, 42, 225),
                outline=accent_line,
                width=2,
            )
            draw.text(
                (cx0 + (c_pill_w - cw) // 2 - c_box[0], cy0 + c_pad_y - c_box[1]),
                cta_text,
                font=cta_font,
                fill=(255, 255, 255, 255),
            )

            copy_text = "© Tin Nóng 2026  •  Bản quyền nội dung"
            copy_font = self._load_font(24)
            cp_box = draw.textbbox((0, 0), copy_text, font=copy_font)
            cpw = cp_box[2] - cp_box[0]
            cp_y = min(h - 90, cy0 + c_pill_h + 26)
            draw.text(
                ((w - cpw) // 2 - cp_box[0], cp_y),
                copy_text,
                font=copy_font,
                fill=(226, 232, 240, 210),
                stroke_width=2,
                stroke_fill=(0, 0, 0, 180),
            )

        out_png.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(out_png)
        return out_png

    def _resolve_outro_path(self) -> Path | None:
        if not self.outro_enabled or not self.outro_video_path:
            return None
        candidate = Path(self.outro_video_path)
        if not candidate.is_file():
            # Thử tìm theo thư mục chứa module nếu chạy từ cwd khác
            alt = Path(__file__).resolve().parent / self.outro_video_path
            if alt.is_file():
                candidate = alt
            else:
                logger.warning(
                    "Không tìm thấy video kết (outro) tại '%s' -> bỏ qua ghép outro.",
                    self.outro_video_path,
                )
                return None
        return candidate

    def _append_outro_ffmpeg(
        self,
        main_video_path: Path,
        profile: VideoProfile,
        work_dir: Path,
        main_duration_hint: float,
    ) -> float:
        """Ghép video kết (data/video_ended.mp4) vào cuối video chính với hiệu ứng crossfade."""
        outro_path = self._resolve_outro_path()
        if outro_path is None:
            return main_duration_hint

        ffmpeg_exe = self._resolve_ffmpeg_exe()
        main_info = self._probe_media_info(main_video_path)
        outro_info = self._probe_media_info(outro_path)

        main_dur = main_info["duration"] or main_duration_hint
        raw_outro_dur = outro_info["duration"] or 10.0
        outro_dur = (
            min(raw_outro_dur, self.outro_max_duration)
            if self.outro_max_duration > 0
            else raw_outro_dur
        )
        if outro_dur <= 0.3 or main_dur <= 0.3:
            return main_duration_hint

        w, h = profile.width, profile.height
        fps = self.fps
        src_w = outro_info["width"] or 1280
        src_h = outro_info["height"] or 720
        if self.outro_mode == "cover":
            fg_w, fg_h = w, h
        else:
            scale = min(w / max(src_w, 1), h / max(src_h, 1))
            fg_w = max(2, (int(round(src_w * scale)) // 2) * 2)
            fg_h = max(2, (int(round(src_h * scale)) // 2) * 2)

        overlay_png = work_dir / f"outro_overlay_{profile.platform}_{w}x{h}.png"
        self._render_outro_overlay(profile, fg_w, fg_h, overlay_png)

        trans = min(self.outro_transition, main_dur * 0.25, outro_dur * 0.25)
        offset = max(0.0, main_dur - trans)
        merged_path = work_dir / f"{main_video_path.stem}_with_outro.mp4"

        if self.outro_mode == "cover":
            outro_video_chain = (
                f"[1:v]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h}[out_base];"
                f"[out_base][2:v]overlay=0:0,fps={fps},format=yuv420p,setsar=1,settb=AVTB[ov]"
            )
        else:
            outro_video_chain = (
                f"[1:v]split=2[obg][ofg];"
                f"[obg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{h},gblur=sigma=32,eq=brightness=-0.16:saturation=1.18[bg];"
                f"[ofg]scale={fg_w}:{fg_h}:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2[comp];"
                f"[comp][2:v]overlay=0:0,fps={fps},format=yuv420p,setsar=1,settb=AVTB[ov]"
            )

        if outro_info["has_audio"]:
            outro_audio_chain = (
                f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={self.outro_volume:.2f}[oa]"
            )
        else:
            outro_audio_chain = (
                f"anullsrc=r=48000:cl=stereo,atrim=0:{outro_dur:.3f},asetpts=PTS-STARTPTS[oa]"
            )

        main_video_chain = (
            f"[0:v]scale={w}:{h},fps={fps},format=yuv420p,setsar=1,settb=AVTB[mv]"
        )
        main_audio_chain = (
            "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[ma]"
        )

        if trans > 0.05:
            concat_chain = (
                f"[mv][ov]xfade=transition=fade:duration={trans:.3f}:offset={offset:.3f}[vout];"
                f"[ma][oa]acrossfade=d={trans:.3f}:c1=tri:c2=tri[aout]"
            )
            final_dur = main_dur + outro_dur - trans
        else:
            concat_chain = "[mv][ma][ov][oa]concat=n=2:v=1:a=1[vout][aout]"
            final_dur = main_dur + outro_dur

        filter_complex = ";".join(
            [main_video_chain, main_audio_chain, outro_video_chain, outro_audio_chain, concat_chain]
        )

        cmd: list[str] = [ffmpeg_exe, "-y", "-i", str(main_video_path)]
        if self.outro_max_duration > 0 and self.outro_max_duration < raw_outro_dur:
            cmd += ["-t", f"{outro_dur:.3f}"]
        cmd += [
            "-i",
            str(outro_path),
            "-loop",
            "1",
            "-t",
            f"{outro_dur:.3f}",
            "-i",
            str(overlay_png),
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-b:v",
            self.video_bitrate,
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(merged_path),
        ]

        logger.info(
            "Đang ghép video kết [%s] (%s, %.1fs, mode=%s) -> %s",
            profile.platform.upper(),
            outro_path.name,
            outro_dur,
            self.outro_mode,
            main_video_path.name,
        )
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if proc.returncode != 0 or not merged_path.is_file() or merged_path.stat().st_size == 0:
            raise RuntimeError(
                f"FFmpeg ghép outro thất bại (code {proc.returncode}): {proc.stderr[-400:]}"
            )

        shutil.move(str(merged_path), str(main_video_path))
        try:
            overlay_png.unlink(missing_ok=True)
        except OSError:
            pass
        logger.info(
            "Đã ghép video kết thành công [%s] (tổng %.2fs) -> %s",
            profile.platform.upper(),
            final_dur,
            main_video_path.name,
        )
        return final_dur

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
        topic: str = "",
    ) -> RenderResult:
        """Dựng 1 file MP4 HD tràn viền chuyển cảnh nhịp nhàng theo từng nền tảng."""
        total_duration = voice_duration + 0.4
        out_name = f"{slug}{profile.suffix}.mp4"
        video_path = self.output_dir / out_name
        resolution = f"{profile.width}x{profile.height}"

        # Tạo nhịp chuyển cảnh 5-7 giây/cảnh để tránh bị đánh dấu slideshow tĩnh
        min_shots = max(
            len(image_paths),
            int(math.ceil(total_duration / max(self.target_shot_duration, 3.5))),
        )
        shot_count = max(1, min(min_shots, 10))
        prepared_images = [
            self._prepare_base_image(p, profile=profile) for p in image_paths
        ]
        is_web_flags = [p.stem.startswith("web_auto_") for p in image_paths]
        has_mixed_sources = any(is_web_flags) and not all(is_web_flags)

        # Nếu có trộn ảnh bài báo gốc + ảnh tìm web -> sắp xen kẽ bắt đầu từ ảnh gốc
        if has_mixed_sources:
            orig_indices = [i for i, is_web in enumerate(is_web_flags) if not is_web]
            web_indices = [i for i, is_web in enumerate(is_web_flags) if is_web]
            ordered_indices: list[int] = []
            max_len = max(len(orig_indices), len(web_indices))
            for k in range(max_len):
                if k < len(orig_indices):
                    ordered_indices.append(orig_indices[k])
                if k < len(web_indices):
                    ordered_indices.append(web_indices[k])
        else:
            ordered_indices = list(range(len(image_paths)))

        shot_img_indices = [
            ordered_indices[idx % len(ordered_indices)] for idx in range(shot_count)
        ]

        logger.info(
            "Đang dựng video HD [%s] (%s, %.2fs, %d cảnh từ %d ảnh, bg=%s)...",
            profile.platform.upper(),
            resolution,
            total_duration,
            shot_count,
            len(image_paths),
            profile.bg_mode,
        )

        clips_to_close: list[Any] = []
        try:
            trans = (
                min(profile.transition_duration, total_duration / (shot_count * 3))
                if shot_count > 1
                else 0.0
            )
            total_with_overlap = total_duration + trans * (shot_count - 1)

            # Ảnh bài báo gốc hiển thị lâu hơn (~1.85x) so với ảnh tìm bổ sung trên web
            orig_weight = float(self.video_cfg.get("article_image_weight", 1.85))
            shot_weights = [
                1.0 if is_web_flags[img_i] else orig_weight
                for img_i in shot_img_indices
            ]
            weight_sum = sum(shot_weights) or float(shot_count)
            shot_durations = [
                total_with_overlap * (w / weight_sum) for w in shot_weights
            ]

            if has_mixed_sources:
                orig_durs = [
                    d
                    for d, img_i in zip(shot_durations, shot_img_indices)
                    if not is_web_flags[img_i]
                ]
                web_durs = [
                    d
                    for d, img_i in zip(shot_durations, shot_img_indices)
                    if is_web_flags[img_i]
                ]
                if orig_durs and web_durs:
                    logger.info(
                        "Phân bổ thời lượng ảnh: ảnh bài báo ~%.1fs/cảnh (tổng %.1fs) | ảnh tìm web ~%.1fs/cảnh (tổng %.1fs)",
                        sum(orig_durs) / len(orig_durs),
                        sum(orig_durs),
                        sum(web_durs) / len(web_durs),
                        sum(web_durs),
                    )

            bg_layers: list[Any] = []
            cursor_t = 0.0
            for idx, img_i in enumerate(shot_img_indices):
                base_img = prepared_images[img_i]
                slide_dur = shot_durations[idx]
                start_t = cursor_t
                slide = self._build_ken_burns_clip(
                    base_img=base_img,
                    duration=slide_dur,
                    motion_index=idx,
                    profile=profile,
                    total_video_duration=total_duration,
                    shot_start_time=start_t,
                )
                slide = _set_start(slide, start_t)
                if idx > 0 and trans > 0:
                    slide = _apply_crossfade_in(slide, trans)
                bg_layers.append(slide)
                clips_to_close.append(slide)
                cursor_t += slide_dur - trans

            header_rgba = self._render_header_overlay(
                headline, source, profile=profile, topic=topic
            )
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
            bgm_source: Path | None = None
            bgm_vol = self.bg_music_volume

            if self.bg_music_path and Path(self.bg_music_path).is_file():
                bgm_source = Path(self.bg_music_path)
            elif self.auto_ambient_bgm:
                ambient_wav = audio_path.parent / "ambient_bgm.wav"
                if not ambient_wav.is_file():
                    self._generate_ambient_bgm(total_duration, ambient_wav)
                bgm_source = ambient_wav
                bgm_vol = min(self.bg_music_volume, 0.08)

            if bgm_source is not None:
                try:
                    bgm = AudioFileClip(str(bgm_source))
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
                    bgm = _scale_volume(bgm, bgm_vol)
                    final_audio = CompositeAudioClip([voice_clip, bgm])
                    clips_to_close.append(final_audio)
                except Exception as exc:
                    logger.warning(
                        "Không thể chèn nhạc nền (%s): %s", bgm_source, exc
                    )

            final_video = _set_audio(final_video, final_audio)

            final_video.write_videofile(
                str(video_path),
                fps=self.fps,
                codec="libx264",
                bitrate=self.video_bitrate,
                audio_codec="aac",
                audio_bitrate="192k",
                preset="medium",
                threads=4,
                ffmpeg_params=[
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-profile:v",
                    "high",
                    "-level",
                    "4.1",
                ],
                logger=None,
            )

            # Đóng clip MoviePy trước khi FFmpeg ghép video kết (giải phóng khóa file trên Windows)
            for clip in clips_to_close:
                try:
                    clip.close()
                except Exception:
                    pass
            clips_to_close.clear()

            if self.outro_enabled:
                try:
                    total_duration = self._append_outro_ffmpeg(
                        main_video_path=video_path,
                        profile=profile,
                        work_dir=audio_path.parent,
                        main_duration_hint=total_duration,
                    )
                except Exception as exc:
                    logger.warning(
                        "Không thể ghép video kết [%s] (%s) -> giữ nguyên video chính.",
                        profile.platform.upper(),
                        exc,
                    )

            logger.info("Xuất video HD [%s] thành công -> %s", profile.platform.upper(), video_path)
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
        topic: str = "",
    ) -> dict[str, RenderResult]:
        """Tạo giọng đọc 1 lần rồi xuất video HD tràn viền riêng cho từng nền tảng."""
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
                topic=topic,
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
        topic: str = "",
    ) -> RenderResult:
        """Hàm tương thích ngược: dựng 1 video cho nền tảng chỉ định."""
        variants = self.build_video_variants(
            slug=slug,
            headline=headline,
            source=source,
            spoken_script=spoken_script,
            image_paths=image_paths,
            platforms=[platform],
            topic=topic,
        )
        return next(iter(variants.values()))
