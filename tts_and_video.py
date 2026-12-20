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
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import edge_tts
import numpy as np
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

        # TTS settings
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
        """Phương án dự phòng nếu Edge-TTS không trả về mốc thời gian phụ đề."""
        words = text.split()
        if not words:
            return []
        chunks = [
            " ".join(words[i : i + self.subtitle_max_words])
            for i in range(0, len(words), self.subtitle_max_words)
        ]
        total_chars = sum(len(c) for c in chunks) or 1
        cues: list[SubtitleCue] = []
        cursor = 0.0
        for chunk in chunks:
            dur = total_duration * (len(chunk) / total_chars)
            cues.append(SubtitleCue(start=cursor, end=cursor + dur, text=chunk))
            cursor += dur
        return cues

    async def _synthesize_tts_async(
        self, text: str, audio_path: Path
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        kwargs: dict[str, Any] = {
            "text": text,
            "voice": self.voice,
            "rate": self.rate,
            "volume": self.volume,
            "pitch": self.pitch,
        }
        # edge-tts >= 7.x hỗ trợ tham số boundary="WordBoundary" để lấy timestamp từng từ
        sig = inspect.signature(edge_tts.Communicate.__init__)
        if "boundary" in sig.parameters:
            kwargs["boundary"] = "WordBoundary"

        communicator = edge_tts.Communicate(**kwargs)
        word_events: list[dict[str, Any]] = []
        sentence_events: list[dict[str, Any]] = []

        audio_path.parent.mkdir(parents=True, exist_ok=True)
        with open(audio_path, "wb") as audio_file:
            async for chunk in communicator.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    audio_file.write(chunk["data"])
                elif ctype == "WordBoundary":
                    word_events.append(chunk)
                elif ctype == "SentenceBoundary":
                    sentence_events.append(chunk)

        return word_events, sentence_events

    def generate_voice_and_subtitles(
        self, text: str, audio_path: Path, srt_path: Path
    ) -> tuple[Path, Path, list[SubtitleCue], float]:
        """Tạo file MP3 giọng đọc và file SRT phụ đề đồng bộ thời gian."""
        logger.info("Đang tạo giọng đọc Edge-TTS (%s)...", self.voice)
        word_events, sentence_events = asyncio.run(
            self._synthesize_tts_async(text, audio_path)
        )

        if not audio_path.is_file() or audio_path.stat().st_size == 0:
            raise RuntimeError("Edge-TTS không tạo được file âm thanh hợp lệ.")

        with AudioFileClip(str(audio_path)) as probe_audio:
            duration = float(probe_audio.duration)

        if word_events:
            cues = self._group_word_events(word_events)
        elif sentence_events:
            cues = self._split_sentence_events(sentence_events)
        else:
            logger.warning(
                "Edge-TTS không trả về metadata phụ đề, dùng thuật toán chia thời gian dự phòng."
            )
            cues = self._fallback_cues_from_text(text, duration)

        # Đảm bảo không có phụ đề nào vượt quá thời lượng audio
        for cue in cues:
            cue.start = max(0.0, min(cue.start, duration - 0.1))
            cue.end = max(cue.start + 0.1, min(cue.end, duration))

        self._save_srt(cues, srt_path)
        logger.info(
            "Đã tạo audio (%.2fs) và %d dòng phụ đề -> %s",
            duration,
            len(cues),
            srt_path.name,
        )
        return audio_path, srt_path, cues, duration

    # =========================================================================
    # BƯỚC 4: DỰNG VIDEO DỌC 9:16 (KEN BURNS + HEADER + HARDSUB)
    # =========================================================================

    def _prepare_base_image(self, image_path: Path) -> Image.Image:
        """Chuẩn hóa ảnh gốc theo chế độ 'cover' (full 9:16) hoặc 'blur_bg'."""
        with Image.open(image_path) as raw:
            img = raw.convert("RGB")

        scale_margin = 1.0 + self.zoom_ratio + 0.04
        target_w = int(math.ceil(self.width * scale_margin))
        target_h = int(math.ceil(self.height * scale_margin))

        if self.bg_mode == "blur_bg":
            # Nền làm mờ phủ kín + ảnh sắc nét căn giữa
            bg = self._resize_cover(img, target_w, target_h).filter(
                ImageFilter.GaussianBlur(radius=28)
            )
            fg_ratio = min(
                (self.width * 0.94) / img.width,
                (self.height * 0.52) / img.height,
            )
            fg_w = max(1, int(img.width * fg_ratio * scale_margin))
            fg_h = max(1, int(img.height * fg_ratio * scale_margin))
            fg = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS)
            offset_x = (target_w - fg_w) // 2
            offset_y = (target_h - fg_h) // 2
            bg.paste(fg, (offset_x, offset_y))
            return bg

        # Mặc định: 'cover' crop đầy khung hình 9:16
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
        self, image_path: Path, duration: float, motion_index: int
    ) -> VideoClip:
        """Tạo VideoClip có chuyển động zoom/pan nhẹ nhàng (hiệu ứng Ken Burns)."""
        base_img = self._prepare_base_image(image_path)
        bw, bh = base_img.size
        out_w, out_h = self.width, self.height

        # Đổi kiểu chuyển động luân phiên giữa các ảnh để video sinh động
        mode = motion_index % 4  # 0: zoom-in, 1: zoom-out, 2: pan-right, 3: pan-left

        def make_frame(t: float) -> np.ndarray:
            progress = min(1.0, max(0.0, t / max(duration, 0.001)))
            if mode == 0:
                zoom = 1.0 + self.zoom_ratio * progress
                pan_x, pan_y = 0.5, 0.5
            elif mode == 1:
                zoom = 1.0 + self.zoom_ratio * (1.0 - progress)
                pan_x, pan_y = 0.5, 0.5
            elif mode == 2:
                zoom = 1.0 + self.zoom_ratio * 0.5
                pan_x = 0.25 + 0.5 * progress
                pan_y = 0.5
            else:
                zoom = 1.0 + self.zoom_ratio * 0.5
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

    def _render_header_overlay(self, headline: str, source: str) -> np.ndarray:
        """Vẽ lớp phủ gradient + thanh tiêu đề tin tức ở phần trên cùng video."""
        canvas = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        # 1. Dải gradient tối phía trên & dưới để chữ nổi bật tuyệt đối
        top_grad_h = 540
        for y in range(top_grad_h):
            alpha = int(205 * (1.0 - y / top_grad_h) ** 1.3)
            draw.line([(0, y), (self.width, y)], fill=(10, 14, 24, alpha))

        bot_grad_h = 620
        for i in range(bot_grad_h):
            y = self.height - bot_grad_h + i
            alpha = int(215 * (i / bot_grad_h) ** 1.4)
            draw.line([(0, y), (self.width, y)], fill=(10, 14, 24, alpha))

        # 2. Nhãn đỏ "TIN NÓNG 24H | Nguồn báo"
        margin_x = 64
        top_y = 115
        badge_font = self._load_font(34)
        badge_text = f"  {self.header_badge.upper()}  |  {source.upper()}  "
        badge_box = draw.textbbox((0, 0), badge_text, font=badge_font)
        bw = badge_box[2] - badge_box[0] + 26
        bh = badge_box[3] - badge_box[1] + 24

        draw.rounded_rectangle(
            [margin_x, top_y, margin_x + bw, top_y + bh],
            radius=12,
            fill=(220, 38, 38, 245),
        )
        draw.text(
            (margin_x + 13, top_y + 9),
            badge_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )

        # 3. Hộp tiêu đề chính
        title_font = self._load_font(54)
        max_text_w = self.width - margin_x * 2 - 40
        lines = self._wrap_text(draw, headline.upper(), title_font, max_text_w)[:3]

        line_height = 68
        box_top = top_y + bh + 18
        box_bottom = box_top + len(lines) * line_height + 34

        draw.rounded_rectangle(
            [margin_x, box_top, self.width - margin_x, box_bottom],
            radius=18,
            fill=(15, 23, 42, 195),
            outline=(250, 204, 21, 220),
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

        return np.array(canvas)

    def _render_subtitle_frame(self, text: str) -> np.ndarray:
        """Vẽ một dòng phụ đề hardsub nổi bật theo phong cách TikTok/Reels."""
        sub_h = 260
        canvas = Image.new("RGBA", (self.width, sub_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        font = self._load_font(56)
        max_text_w = self.width - 140
        lines = self._wrap_text(draw, text, font, max_text_w)[:2]

        line_h = 72
        total_h = len(lines) * line_h
        max_line_w = 0
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            max_line_w = max(max_line_w, bbox[2] - bbox[0])

        pad_x, pad_y = 32, 20
        box_w = min(self.width - 70, max_line_w + pad_x * 2)
        box_h = total_h + pad_y * 2
        x0 = (self.width - box_w) // 2
        y0 = (sub_h - box_h) // 2

        draw.rounded_rectangle(
            [x0, y0, x0 + box_w, y0 + box_h],
            radius=20,
            fill=(0, 0, 0, 175),
        )

        y_cursor = y0 + pad_y
        for line in lines:
            bbox = draw.textbbox((0, 0), line, font=font)
            lw = bbox[2] - bbox[0]
            lx = (self.width - lw) // 2
            draw.text(
                (lx, y_cursor),
                line,
                font=font,
                fill=(255, 232, 56, 255),  # Vàng sáng nổi bật
                stroke_width=4,
                stroke_fill=(0, 0, 0, 255),
            )
            y_cursor += line_h

        return np.array(canvas)

    def build_video(
        self,
        slug: str,
        headline: str,
        source: str,
        spoken_script: str,
        image_paths: list[Path],
    ) -> RenderResult:
        """Pipeline trọn gói: Tạo giọng đọc + phụ đề -> Dựng & xuất video MP4 9:16."""
        if not image_paths:
            raise ValueError("Cần ít nhất 1 hình ảnh để dựng video.")

        work_dir = self.temp_dir / slug
        work_dir.mkdir(parents=True, exist_ok=True)
        audio_path = work_dir / f"{slug}.mp3"
        srt_path = self.output_dir / f"{slug}.srt"
        video_path = self.output_dir / f"{slug}.mp4"

        # 1. Tạo audio & phụ đề SRT
        audio_path, srt_path, cues, voice_duration = self.generate_voice_and_subtitles(
            spoken_script, audio_path, srt_path
        )

        total_duration = voice_duration + 0.4  # Thêm 0.4s khoảng nghỉ cuối video
        logger.info(
            "Đang dựng video 9:16 (%dx%d, %.2fs) từ %d ảnh...",
            self.width,
            self.height,
            total_duration,
            len(image_paths),
        )

        clips_to_close: list[Any] = []
        try:
            # 2. Tạo chuỗi slide ảnh với hiệu ứng Ken Burns + crossfade
            num_imgs = len(image_paths)
            trans = (
                min(self.transition_duration, total_duration / (num_imgs * 3))
                if num_imgs > 1
                else 0.0
            )
            base_slide_dur = (total_duration + trans * (num_imgs - 1)) / num_imgs

            bg_layers: list[Any] = []
            for idx, img_path in enumerate(image_paths):
                slide = self._build_ken_burns_clip(img_path, base_slide_dur, idx)
                start_t = idx * (base_slide_dur - trans)
                slide = _set_start(slide, start_t)
                if idx > 0 and trans > 0:
                    slide = _apply_crossfade_in(slide, trans)
                bg_layers.append(slide)
                clips_to_close.append(slide)

            # 3. Chèn thanh tiêu đề tin tức phía trên
            header_rgba = self._render_header_overlay(headline, source)
            header_clip = _set_duration(ImageClip(header_rgba), total_duration)
            clips_to_close.append(header_clip)

            # 4. Đốt phụ đề (Hardsub) vào vùng dưới-giữa video
            sub_y_pos = int(self.height * 0.67)
            sub_clips: list[Any] = []
            for cue in cues:
                cue_dur = max(0.15, cue.end - cue.start)
                sub_rgba = self._render_subtitle_frame(cue.text)
                sub_clip = ImageClip(sub_rgba)
                sub_clip = _set_start(sub_clip, cue.start)
                sub_clip = _set_duration(sub_clip, cue_dur)
                sub_clip = _set_position(sub_clip, ("center", sub_y_pos))
                sub_clips.append(sub_clip)
                clips_to_close.append(sub_clip)

            # 5. Ghép toàn bộ layer video + âm thanh
            final_video = CompositeVideoClip(
                [*bg_layers, header_clip, *sub_clips],
                size=(self.width, self.height),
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
                        bgm_parts = [bgm] * loops
                        bgm = concatenate_audioclips(bgm_parts)
                        clips_to_close.append(bgm)
                    bgm = (
                        bgm.subclipped(0, total_duration)
                        if MOVIEPY_V2
                        else bgm.subclip(0, total_duration)
                    )
                    bgm = _scale_volume(bgm, self.bg_music_volume)
                    final_audio = CompositeAudioClip([voice_clip, bgm])
                    clips_to_close.append(final_audio)
                    logger.info("Đã chèn nhạc nền: %s", self.bg_music_path)
                except Exception as exc:
                    logger.warning("Không thể chèn nhạc nền (%s): %s", self.bg_music_path, exc)

            final_video = _set_audio(final_video, final_audio)

            # 6. Xuất video MP4 chuẩn H.264 + AAC (tương thích 100% TikTok/Reels/iOS/Android)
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

            logger.info("Xuất video thành công -> %s", video_path)
            return RenderResult(
                video_path=video_path,
                audio_path=audio_path,
                srt_path=srt_path,
                duration=total_duration,
            )
        finally:
            for clip in clips_to_close:
                try:
                    clip.close()
                except Exception:
                    pass
