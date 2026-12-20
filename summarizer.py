"""
summarizer.py - Module gọi Gemini API hoặc OpenAI API để tóm tắt bài báo thành
kịch bản bản tin ngắn ~45 giây (100-150 từ) kèm Hook, Outro, tiêu đề video và hashtag.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from crawler import Article

logger = logging.getLogger(__name__)


@dataclass
class NewsScript:
    """Kết quả kịch bản sau khi AI biên tập từ bài báo gốc."""

    headline: str
    spoken_script: str
    caption: str
    hashtags: list[str] = field(default_factory=list)


SYSTEM_PROMPT = """Bạn là biên tập viên bản tin ngắn chuyên nghiệp cho TikTok/Reels tại Việt Nam.
Nhiệm vụ: Chuyển bài báo thành một kịch bản đọc bản tin ngắn hấp dẫn, chính xác, không bịa đặt thông tin.

Quy tắc bắt buộc:
1. Độ dài phần kịch bản đọc (spoken_script): {word_count} từ (tương đương ~40-50 giây đọc).
2. Cấu trúc kịch bản đọc:
   - Câu mở đầu (Hook): 1 câu cực kỳ thu hút, gợi tò mò hoặc nêu ngay điểm nóng nhất.
   - Phần thân: 2-3 câu ngắn gọn, súc tích truyền tải đúng số liệu và sự kiện chính.
   - Câu kết (Outro): 1 câu chốt ấn tượng kèm lời kêu gọi tương tác tự nhiên (VD: "Bạn nghĩ sao về thông tin này? Hãy bình luận bên dưới và nhấn theo dõi để cập nhật tin nóng mỗi ngày nhé!").
3. Văn phong nói tiếng Việt tự nhiên, dễ nghe, ngắt câu rõ ràng bằng dấu phẩy và dấu chấm.
4. TUYỆT ĐỐI KHÔNG dùng markdown (*, **, #), KHÔNG dùng emoji, KHÔNG viết ký hiệu gạch đầu dòng trong `spoken_script`.
5. `headline`: Tiêu đề hiển thị trên khung video, thật ngắn gọn và súc tích (tối đa 12 từ).
6. Trả về DUY NHẤT một JSON hợp lệ theo định dạng sau:
{{
  "headline": "Tiêu đề ngắn hiển thị đầu video",
  "spoken_script": "Toàn bộ nội dung lời đọc liền mạch từ Hook đến Outro",
  "caption": "Mô tả ngắn 1-2 câu hấp dẫn khi đăng TikTok/Facebook",
  "hashtags": ["#tintuc", "#tin24h", "#tag3", "#tag4"]
}}"""


SCRIPT_STYLES: dict[str, str] = {
    "viral": (
        "Phong cách TIN NÓNG VIRAL / BẮT TREND: Mở đầu thật sốc/gợi tò mò trong 3 giây đầu "
        "(VD: 'Bạn sẽ không tin điều vừa xảy ra...', 'Chấn động mới nhất hôm nay...'), "
        "nhịp điệu nhanh, cuốn hút, câu kết đặt câu hỏi kích thích bình luận mạnh mẽ."
    ),
    "news": (
        "Phong cách BẢN TIN THỜI SỰ 24H: Mở đầu trực diện điểm nóng nhất, giọng điệu chuyên nghiệp, "
        "khách quan, súc tích, rõ ràng số liệu, kết thúc mời theo dõi bản tin tiếp theo."
    ),
    "story": (
        "Phong cách KỂ CHUYỆN CUỐN HÚT: Dẫn dắt như đang trò chuyện gần gũi với người xem, "
        "nhấn mạnh chi tiết đắt giá và cảm xúc của câu chuyện, kết thúc tạo suy ngẫm."
    ),
}


class NewsSummarizer:
    """Hỗ trợ sinh kịch bản bản tin ngắn bằng Google Gemini hoặc OpenAI."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.ai_cfg = config.get("ai", {})
        self.upload_cfg = config.get("upload", {})

        self.provider: str = str(self.ai_cfg.get("provider", "gemini")).lower().strip()
        self.target_word_count: str = str(
            self.ai_cfg.get("target_word_count", "100-140")
        )
        self.temperature: float = float(self.ai_cfg.get("temperature", 0.7))
        self.script_style: str = str(self.ai_cfg.get("script_style", "viral")).lower().strip()
        self.default_hashtags: list[str] = list(
            self.upload_cfg.get("default_hashtags", ["#tintuc", "#tin24h"])
        )

        # Ưu tiên lấy API key từ biến môi trường nếu có, nếu không lấy từ config.json
        self.gemini_api_key = os.getenv("GEMINI_API_KEY") or self.ai_cfg.get(
            "gemini_api_key", ""
        )
        self.gemini_model = self.ai_cfg.get("gemini_model", "gemini-2.5-flash")

        self.openai_api_key = os.getenv("OPENAI_API_KEY") or self.ai_cfg.get(
            "openai_api_key", ""
        )
        self.openai_model = self.ai_cfg.get("openai_model", "gpt-4o-mini")

    @staticmethod
    def _sanitize_spoken_text(text: str) -> str:
        """Làm sạch ký tự markdown/ký tự lạ để Edge-TTS đọc mượt mà."""
        cleaned = re.sub(r"[*_#`~>|]", "", text)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned

    @staticmethod
    def _extract_json(raw_text: str) -> dict[str, Any]:
        """Trích xuất JSON an toàn ngay cả khi LLM bọc trong code fence ```json```."""
        text = raw_text.strip()
        fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        if fence_match:
            text = fence_match.group(1)
        else:
            brace_match = re.search(r"(\{.*\})", text, re.DOTALL)
            if brace_match:
                text = brace_match.group(1)
        return json.loads(text)

    def _build_user_prompt(self, article: Article) -> str:
        # Cắt nội dung bài báo ở mức an toàn ~3500 ký tự để tối ưu token
        trimmed_content = article.content[:3500]
        return (
            f"Nguồn báo: {article.source}\n"
            f"Tiêu đề gốc: {article.title}\n"
            f"Tóm tắt: {article.summary}\n\n"
            f"Nội dung chi tiết:\n{trimmed_content}"
        )

    def _call_gemini(self, system_prompt: str, user_prompt: str) -> str:
        if not self.gemini_api_key or "YOUR_GEMINI_API_KEY" in self.gemini_api_key:
            raise ValueError(
                "Chưa cấu hình GEMINI_API_KEY hợp lệ trong config.json hoặc biến môi trường."
            )

        from google import genai
        from google.genai import types

        client = genai.Client(api_key=self.gemini_api_key)
        response = client.models.generate_content(
            model=self.gemini_model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=self.temperature,
                response_mime_type="application/json",
            ),
        )
        if not response.text:
            raise RuntimeError("Gemini API trả về nội dung rỗng.")
        return response.text

    def _call_openai(self, system_prompt: str, user_prompt: str) -> str:
        if not self.openai_api_key or "YOUR_OPENAI_API_KEY" in self.openai_api_key:
            raise ValueError(
                "Chưa cấu hình OPENAI_API_KEY hợp lệ trong config.json hoặc biến môi trường."
            )

        from openai import OpenAI

        client = OpenAI(api_key=self.openai_api_key)
        response = client.chat.completions.create(
            model=self.openai_model,
            temperature=self.temperature,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        content = response.choices[0].message.content
        if not content:
            raise RuntimeError("OpenAI API trả về nội dung rỗng.")
        return content

    def generate_script(
        self,
        article: Article,
        max_retries: int = 3,
        style: str | None = None,
    ) -> NewsScript:
        """Gọi AI tóm tắt bài báo với cơ chế retry tự động khi gặp lỗi mạng/rate-limit."""
        chosen_style = (style or self.script_style or "viral").lower().strip()
        style_note = SCRIPT_STYLES.get(chosen_style, SCRIPT_STYLES["viral"])
        system_prompt = (
            SYSTEM_PROMPT.format(word_count=self.target_word_count)
            + f"\n\nYêu cầu phong cách biên tập:\n{style_note}"
        )
        user_prompt = self._build_user_prompt(article)

        last_error: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                logger.info(
                    "Đang gọi AI [%s] biên tập kịch bản (lần %d/%d)...",
                    self.provider,
                    attempt,
                    max_retries,
                )
                if self.provider == "gemini":
                    raw_output = self._call_gemini(system_prompt, user_prompt)
                elif self.provider == "openai":
                    raw_output = self._call_openai(system_prompt, user_prompt)
                else:
                    raise ValueError(
                        f"AI provider không hỗ trợ: '{self.provider}'. Hãy chọn 'gemini' hoặc 'openai'."
                    )

                data = self._extract_json(raw_output)
                spoken_script = self._sanitize_spoken_text(
                    str(data.get("spoken_script", ""))
                )
                if len(spoken_script.split()) < 30:
                    raise ValueError(
                        f"Kịch bản AI tạo ra quá ngắn ({len(spoken_script.split())} từ)."
                    )

                headline = str(data.get("headline") or article.title).strip()
                caption = str(data.get("caption") or article.title).strip()
                raw_tags = data.get("hashtags") or []
                hashtags = [
                    tag if str(tag).startswith("#") else f"#{tag}"
                    for tag in raw_tags
                    if str(tag).strip()
                ]
                # Gộp thêm default hashtags nếu thiếu
                for default_tag in self.default_hashtags:
                    if default_tag not in hashtags:
                        hashtags.append(default_tag)

                script = NewsScript(
                    headline=headline,
                    spoken_script=spoken_script,
                    caption=caption,
                    hashtags=hashtags[:8],
                )
                logger.info(
                    "Đã tạo kịch bản (%d từ) | Headline: %s",
                    len(script.spoken_script.split()),
                    script.headline,
                )
                return script

            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Lỗi gọi AI (lần %d/%d): %s", attempt, max_retries, exc
                )
                if attempt < max_retries:
                    time.sleep(2 * attempt)

        raise RuntimeError(
            f"Không thể tạo kịch bản sau {max_retries} lần thử: {last_error}"
        )
