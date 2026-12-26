"""
summarizer.py - Module gọi Gemini API hoặc OpenAI API để tóm tắt bài báo thành
kịch bản bản tin ngắn 36-60 giây (175-230 từ) kèm Hook, Outro, tiêu đề video và hashtag.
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
    topic: str = "Tin tức & Thời sự"
    facebook_topics: list[str] = field(default_factory=list)
    pinned_comment: str = ""
    image_keywords: list[str] = field(default_factory=list)


SYSTEM_PROMPT = """Bạn là biên tập viên bản tin ngắn & chuyên gia tối ưu đề xuất Facebook Reels / TikTok tại Việt Nam.
Nhiệm vụ: Chuyển bài báo thành một kịch bản đọc bản tin ngắn hấp dẫn, chính xác, không bịa đặt thông tin, đồng thời tối ưu hóa phân loại CHỦ ĐỀ (Topic) và TƯƠNG TÁC bình luận.

Quy tắc bắt buộc:
1. Độ dài phần kịch bản đọc (spoken_script): BẮT BUỘC nằm trong khoảng {word_count} từ tiếng Việt (tương đương đúng 36-60 giây đọc ở tốc độ bản tin chuẩn ~4.3 từ/giây). TUYỆT ĐỐI KHÔNG viết ngắn dưới 165 từ và KHÔNG vượt quá 250 từ.
2. Cấu trúc kịch bản đọc đầy đặn 4 phần (tổng {word_count} từ):
   - Câu mở đầu (Hook, ~25-30 từ): 1-2 câu cực kỳ thu hút trong 3 giây đầu, nêu rõ CHỦ ĐỀ và điểm nóng nhất để giữ chân người xem và giúp thuật toán nhận diện chủ đề từ âm thanh.
   - Diễn biến & chi tiết chính (~75-100 từ): 3-4 câu trình bày rõ bối cảnh, thời gian, địa điểm, nhân vật, nguyên nhân và các con số cụ thể từ bài báo.
   - Tác động & góc nhìn mở rộng (~50-65 từ): 2-3 câu nêu hệ quả thực tế, phản ứng của cơ quan chức năng/cộng đồng hoặc ý nghĩa đáng chú ý liên quan đến đời sống người xem.
   - Câu kết (Outro, ~25-35 từ): 1 câu chốt ấn tượng kèm 1 câu hỏi mở cụ thể liên quan trực tiếp đến sự kiện để kích thích người xem bình luận tranh luận.
3. Văn phong nói tiếng Việt tự nhiên, dễ nghe, ngắt câu rõ ràng bằng dấu phẩy và dấu chấm.
4. TUYỆT ĐỐI KHÔNG dùng markdown (*, **, #), KHÔNG dùng emoji, KHÔNG viết ký hiệu gạch đầu dòng trong `spoken_script`.
5. `headline`: Tiêu đề hiển thị đầu video, thật ngắn gọn (tối đa 10 từ) để không che khung hình.
6. `topic`: Chọn 1 chủ đề chính phù hợp nhất trong danh sách:
   ["Tin tức & Thời sự", "Kinh doanh & Tài chính", "Công nghệ & AI", "Thể thao", "Giải trí & Showbiz", "Đời sống & Xã hội", "Giáo dục", "Sức khỏe & Y tế", "Xe & Giao thông", "Du lịch & Ẩm thực"]
7. `facebook_topics`: Chọn đúng 3 thẻ chủ đề cụ thể nhất để gắn vào mục "Thêm chủ đề" của Facebook Reels (VD: ["Tin tức & Thời sự", "Kinh tế", "Bất động sản"]).
8. `caption`: 2-3 câu chuẩn SEO chứa từ khóa chính của chủ đề (tên lĩnh vực, sự kiện, địa điểm) + 1 câu hỏi mở kích thích bình luận.
9. `hashtags`: CHỈ chọn 3-5 hashtag chuyên sâu bám sát đúng chủ đề bài viết (KHÔNG dùng hashtag rác chung chung như #fyp, #xuhuong, #shorts để tránh nhiễu thuật toán phân loại chủ đề).
10. `pinned_comment`: 1 câu bình luận ngắn gọn, thân thiện, gợi mở tranh luận để chủ kênh tự ghim ở đầu phần bình luận.
11. `image_keywords`: 3 cụm từ khóa ngắn bằng TIẾNG ANH (1-2 từ/cụm) mô tả trực quan bối cảnh/hình ảnh chính của bài viết để tự động tìm thêm ảnh minh họa chất lượng cao nếu bài thiếu ảnh (VD bài cháy chung cư: ["firefighter", "building fire", "fire truck"]; bài Giáng sinh: ["christmas tree", "christmas lights", "christmas"]).

Trả về DUY NHẤT một JSON hợp lệ theo định dạng sau:
{{
  "headline": "Tiêu đề ngắn tối đa 10 từ",
  "topic": "Chủ đề chính",
  "facebook_topics": ["Chủ đề 1", "Chủ đề 2", "Chủ đề 3"],
  "spoken_script": "Toàn bộ nội dung lời đọc liền mạch từ Hook đến Outro",
  "caption": "Mô tả chuẩn SEO 2-3 câu giàu từ khóa chủ đề kèm câu hỏi mở",
  "hashtags": ["#chude1", "#chude2", "#chude3", "#chude4"],
  "pinned_comment": "Câu hỏi mở để ghim bình luận đầu tiên tăng tương tác",
  "image_keywords": ["keyword1", "keyword2", "keyword3"]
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
            self.ai_cfg.get("target_word_count", "175-230")
        )
        self.min_words, self.max_words = self._parse_word_bounds(self.target_word_count)
        self.temperature: float = float(self.ai_cfg.get("temperature", 0.7))
        self.script_style: str = str(self.ai_cfg.get("script_style", "viral")).lower().strip()
        self.default_hashtags: list[str] = list(
            self.upload_cfg.get("default_hashtags", ["#tintuc", "#tin24h"])
        )

        # Ưu tiên lấy API key từ biến môi trường nếu có, nếu không lấy từ config.json
        self.gemini_api_key = os.getenv("GEMINI_API_KEY") or self.ai_cfg.get(
            "gemini_api_key", ""
        )
        self.gemini_model = self.ai_cfg.get("gemini_model", "gemini-3.5-flash-lite")

        self.openai_api_key = os.getenv("OPENAI_API_KEY") or self.ai_cfg.get(
            "openai_api_key", ""
        )
        self.openai_model = self.ai_cfg.get("openai_model", "gpt-4o-mini")

    @staticmethod
    def _parse_word_bounds(word_count_spec: str) -> tuple[int, int]:
        """Đọc khoảng từ mục tiêu (VD: '175-230') thành ngưỡng kiểm tra (min, max)."""
        nums = [int(x) for x in re.findall(r"\d+", str(word_count_spec))]
        if len(nums) >= 2:
            lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
            return max(80, lo - 12), hi + 20
        if len(nums) == 1:
            return max(80, nums[0] - 20), nums[0] + 25
        return 163, 250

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
        fallback_model = "gemini-3.5-flash-lite"
        try:
            response = client.models.generate_content(
                model=self.gemini_model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=self.temperature,
                    response_mime_type="application/json",
                ),
            )
        except Exception as exc:
            err_msg = str(exc)
            if (
                ("NOT_FOUND" in err_msg or "404" in err_msg)
                and self.gemini_model != fallback_model
            ):
                logger.warning(
                    "Model Gemini '%s' không còn khả dụng -> tự động chuyển sang '%s'.",
                    self.gemini_model,
                    fallback_model,
                )
                self.gemini_model = fallback_model
                response = client.models.generate_content(
                    model=fallback_model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=self.temperature,
                        response_mime_type="application/json",
                    ),
                )
            else:
                raise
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

    def _has_valid_key(self, provider: str) -> bool:
        if provider == "gemini":
            return bool(self.gemini_api_key and "YOUR_GEMINI_API_KEY" not in self.gemini_api_key)
        if provider == "openai":
            return bool(self.openai_api_key and "YOUR_OPENAI_API_KEY" not in self.openai_api_key)
        return False

    def _call_provider(self, provider: str, system_prompt: str, user_prompt: str) -> str:
        if provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt)
        if provider == "openai":
            return self._call_openai(system_prompt, user_prompt)
        raise ValueError(
            f"AI provider không hỗ trợ: '{provider}'. Hãy chọn 'gemini' hoặc 'openai'."
        )

    def generate_script(
        self,
        article: Article,
        max_retries: int = 3,
        style: str | None = None,
    ) -> NewsScript:
        """Gọi AI tóm tắt bài báo với retry và tự động chuyển dự phòng giữa OpenAI <-> Gemini."""
        chosen_style = (style or self.script_style or "viral").lower().strip()
        style_note = SCRIPT_STYLES.get(chosen_style, SCRIPT_STYLES["viral"])
        system_prompt = (
            SYSTEM_PROMPT.format(word_count=self.target_word_count)
            + f"\n\nYêu cầu phong cách biên tập:\n{style_note}"
        )
        user_prompt = self._build_user_prompt(article)

        providers_to_try: list[str] = [self.provider]
        backup_provider = "openai" if self.provider == "gemini" else "gemini"
        if self._has_valid_key(backup_provider):
            providers_to_try.append(backup_provider)

        last_error: Exception | None = None
        best_fallback_script: NewsScript | None = None
        best_fallback_gap = 10_000
        target_mid = (self.min_words + self.max_words) // 2

        for p_idx, active_provider in enumerate(providers_to_try):
            if p_idx > 0:
                logger.warning(
                    "AI chính [%s] đang lỗi/quá tải -> tự động chuyển dự phòng sang [%s]!",
                    providers_to_try[0],
                    active_provider,
                )
            length_feedback = ""
            for attempt in range(1, max_retries + 1):
                try:
                    logger.info(
                        "Đang gọi AI [%s] biên tập kịch bản (lần %d/%d)...",
                        active_provider,
                        attempt,
                        max_retries,
                    )
                    attempt_prompt = (
                        f"{user_prompt}\n\n{length_feedback}"
                        if length_feedback
                        else user_prompt
                    )
                    raw_output = self._call_provider(
                        active_provider, system_prompt, attempt_prompt
                    )

                    data = self._extract_json(raw_output)
                    spoken_script = self._sanitize_spoken_text(
                        str(data.get("spoken_script", ""))
                    )
                    word_len = len(spoken_script.split())
                    if word_len < 30:
                        raise ValueError(
                            f"Kịch bản AI tạo ra quá ngắn ({word_len} từ)."
                        )

                    headline = str(data.get("headline") or article.title).strip()
                    caption = str(data.get("caption") or article.title).strip()
                    topic = str(data.get("topic") or "Tin tức & Thời sự").strip()
                    raw_fb_topics = data.get("facebook_topics") or [topic]
                    facebook_topics = [
                        str(t).strip() for t in raw_fb_topics if str(t).strip()
                    ][:3]
                    if not facebook_topics:
                        facebook_topics = [topic]

                    pinned_comment = str(
                        data.get("pinned_comment")
                        or "Bạn có góc nhìn như thế nào về thông tin này? Hãy để lại bình luận cùng thảo luận nhé!"
                    ).strip()

                    generic_ban = {"#fyp", "#xuhuong", "#shorts", "#viral", "#reels", "#trending"}
                    raw_tags = data.get("hashtags") or []
                    hashtags: list[str] = []
                    for tag in raw_tags:
                        cleaned_tag = str(tag).strip()
                        if not cleaned_tag:
                            continue
                        if not cleaned_tag.startswith("#"):
                            cleaned_tag = f"#{cleaned_tag}"
                        if cleaned_tag.lower() not in generic_ban and cleaned_tag not in hashtags:
                            hashtags.append(cleaned_tag)

                    for default_tag in self.default_hashtags:
                        if len(hashtags) >= 5:
                            break
                        if default_tag.lower() not in generic_ban and default_tag not in hashtags:
                            hashtags.append(default_tag)

                    raw_img_kw = data.get("image_keywords") or []
                    image_keywords = [
                        str(k).strip() for k in raw_img_kw if str(k).strip()
                    ][:4]

                    script = NewsScript(
                        headline=headline,
                        spoken_script=spoken_script,
                        caption=caption,
                        hashtags=hashtags[:5],
                        topic=topic,
                        facebook_topics=facebook_topics,
                        pinned_comment=pinned_comment,
                        image_keywords=image_keywords,
                    )

                    # Kiểm tra độ dài kịch bản để đạt thời lượng audio mục tiêu 36-60s (~4.3 từ/s)
                    gap = abs(word_len - target_mid)
                    if gap < best_fallback_gap:
                        best_fallback_gap = gap
                        best_fallback_script = script

                    if word_len < self.min_words and attempt < max_retries:
                        logger.warning(
                            "Kịch bản chỉ dài %d từ (cần tối thiểu %d từ cho audio 36-60s) -> yêu cầu AI mở rộng thêm chi tiết...",
                            word_len,
                            self.min_words,
                        )
                        length_feedback = (
                            f"CHÚ Ý QUAN TRỌNG: Bản nháp trước chỉ có {word_len} từ (quá ngắn, chỉ đọc khoảng {word_len / 4.3:.0f} giây). "
                            f"Hãy viết lại đầy đủ và chi tiết hơn, ĐẠT ĐÚNG {self.target_word_count} từ "
                            "(bổ sung thêm bối cảnh, số liệu, diễn biến, phản ứng và hệ quả từ bài báo) để audio dài từ 36 đến 60 giây!"
                        )
                        continue

                    if word_len > self.max_words and attempt < max_retries:
                        logger.warning(
                            "Kịch bản hơi dài (%d từ > %d từ) -> yêu cầu AI cô đọng về 36-60s...",
                            word_len,
                            self.max_words,
                        )
                        length_feedback = (
                            f"CHÚ Ý QUAN TRỌNG: Bản nháp trước dài {word_len} từ (hơn 60 giây đọc). "
                            f"Hãy cô đọng lại ĐÚNG trong khoảng {self.target_word_count} từ để audio dài gọn từ 36 đến 60 giây!"
                        )
                        continue

                    logger.info(
                        "Đã tạo kịch bản [%s] (%d từ, ~%.0fs) | Chủ đề: %s | Headline: %s",
                        active_provider.upper(),
                        word_len,
                        word_len / 4.3,
                        script.topic,
                        script.headline,
                    )
                    return script

                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Lỗi gọi AI [%s] (lần %d/%d): %s",
                        active_provider,
                        attempt,
                        max_retries,
                        exc,
                    )
                    if attempt < max_retries:
                        time.sleep(2 * attempt)

        if best_fallback_script is not None:
            w_cnt = len(best_fallback_script.spoken_script.split())
            logger.info(
                "Dùng kịch bản gần mục tiêu nhất (%d từ, ~%.0fs).",
                w_cnt,
                w_cnt / 4.3,
            )
            return best_fallback_script

        raise RuntimeError(
            f"Không thể tạo kịch bản sau khi thử {', '.join(providers_to_try)}: {last_error}"
        )
