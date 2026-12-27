"""
crawler.py - Module thu thập tin tức từ RSS báo chí Việt Nam, tải ảnh chất lượng cao
và lưu lịch sử chống trùng lặp bằng SQLite.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup
from PIL import Image

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}

# Bộ chọn CSS ưu tiên theo từng tờ báo lớn tại Việt Nam
SITE_CONTENT_SELECTORS: dict[str, list[str]] = {
    "vnexpress.net": ["article.fck_detail", "div.fck_detail"],
    "tuoitre.vn": ["div.detail-content", "div#main-detail-body"],
    "thanhnien.vn": ["div.detail-content", "div#abody"],
    "dantri.com.vn": ["div.singular-content", "div.dt-news__content"],
    "vietnamnet.vn": ["div.maincontent", "div#maincontent"],
    "tienphong.vn": ["div.article__body", "div.cms-body", "div.article-body"],
    "sggp.org.vn": ["div.article__body", "div.cms-body"],
    "kenh14.vn": ["div.knc-content", "div.detail-content"],
    "soha.vn": ["div.news-content", "div.detail-content"],
    "cafef.vn": ["div.detail-content", "div.contentdetail"],
    "cafebiz.vn": ["div.detail-content", "div.contentdetail"],
    "laodong.vn": ["div.art-body", "div#gallery-detail-content"],
    "znews.vn": ["div.the-article-body"],
    "zingnews.vn": ["div.the-article-body"],
    "vtv.vn": ["div.ta-justify", "div#entry-body"],
    "nld.com.vn": ["div.detail-content", "div.content-news-detail"],
    "24h.com.vn": ["article.cate-24h-foot-arti-deta-info", "div.cate-24h-foot-arti-deta-info"],
}

# Tên miền ảnh stock có watermark hoặc không tải trực tiếp được cần loại bỏ khi tìm ảnh trên mạng
BLOCKED_WEB_IMAGE_DOMAINS = (
    "shutterstock.com",
    "istockphoto.com",
    "gettyimages.com",
    "alamy.com",
    "123rf.com",
    "dreamstime.com",
    "vecteezy.com",
    "pngtree.com",
    "pikbest.com",
    "lovepik.com",
    "lookaside.fbsbx.com",
    "fbcdn.net",
    "tiktokcdn.com",
)

# Từ khóa tiếng Việt -> cụm từ tìm ảnh tiếng Việt & tiếng Anh trực quan (dự phòng khi bài thiếu ảnh)
VIETNAMESE_IMAGE_KEYWORDS: list[tuple[tuple[str, ...], list[str], list[str]]] = [
    (("cháy", "hỏa hoạn", "bốc cháy", "cứu hỏa", "pccc", "khói đen"), ["cháy chung cư", "cảnh sát cứu hỏa", "xe chữa cháy"], ["building fire", "firefighters"]),
    (("giáng sinh", "noel", "christmas", "ông già noel"), ["giáng sinh", "cây thông noel", "trang trí giáng sinh"], ["christmas tree", "christmas lights"]),
    (("tết", "giao thừa", "pháo hoa", "xuân", "năm mới"), ["pháo hoa tết", "đường hoa tết", "không khí tết"], ["fireworks night", "lunar new year"]),
    (("bão", "lũ", "ngập lụt", "mưa lớn", "sạt lở", "thiên tai"), ["mưa bão ngập lụt", "bão lớn việt nam"], ["storm flood", "heavy rain"]),
    (("rét", "lạnh", "băng giá", "sương muối", "không khí lạnh"), ["hà nội rét đậm", "băng giá miền bắc"], ["cold winter", "winter fog"]),
    (("nắng nóng", "hạn hán", "nóng bức"), ["nắng nóng gay gắt", "đường phố nắng nóng"], ["hot summer city"]),
    (("tai nạn", "va chạm", "ùn tắc", "kẹt xe", "cao tốc", "giao thông"), ["giao thông cao tốc", "ùn tắc giao thông"], ["highway traffic", "city traffic"]),
    (("chứng khoán", "cổ phiếu", "vn-index", "tài chính", "ngân hàng", "lãi suất"), ["thị trường chứng khoán", "tài chính ngân hàng"], ["stock market", "banking office"]),
    (("vàng", "giá vàng", "sjc", "đô la", "tỷ giá", "usd"), ["giá vàng sjc", "vàng miếng ngân hàng"], ["gold bars", "currency finance"]),
    (("xăng", "dầu", "giá xăng", "năng lượng", "điện"), ["cây xăng dầu", "trạm xăng việt nam"], ["gas station", "fuel pump"]),
    (("bất động sản", "chung cư", "nhà đất", "đô thị", "xây dựng"), ["khu đô thị chung cư", "bất động sản thành phố"], ["apartment buildings", "city skyline"]),
    (("bóng đá", "u23", "đội tuyển", "world cup", "ngoại hạng", "cầu thủ", "thể thao"), ["bóng đá sân vận động", "đội tuyển bóng đá"], ["football stadium", "soccer match"]),
    (("trí tuệ nhân tạo", "công nghệ", "chip", "điện thoại", "iphone", "smartphone"), ["công nghệ trí tuệ nhân tạo", "điện thoại công nghệ"], ["artificial intelligence", "modern technology"]),
    (("bệnh viện", "bác sĩ", "y tế", "dịch bệnh", "sức khỏe", "thuốc"), ["bệnh viện bác sĩ", "y tế chăm sóc sức khỏe"], ["hospital doctor", "healthcare clinic"]),
    (("học sinh", "sinh viên", "giáo dục", "trường học", "đại học", "thi cử"), ["học sinh trường học", "sinh viên đại học"], ["students classroom", "university campus"]),
    (("công an", "cảnh sát", "bắt giữ", "khởi tố", "tòa án", "xét xử", "lừa đảo"), ["cảnh sát công an", "tòa án xét xử"], ["police car", "courthouse law"]),
    (("máy bay", "hàng không", "sân bay", "du lịch", "khách sạn"), ["sân bay máy bay", "du lịch việt nam"], ["airplane airport", "vietnam travel"]),
    (("ẩm thực", "món ăn", "thực phẩm", "nhà hàng", "nông sản", "gạo", "cà phê"), ["ẩm thực việt nam", "nông sản xuất khẩu"], ["vietnamese food", "agriculture farm"]),
    (("chính phủ", "quốc hội", "biên chế", "bộ trưởng", "nghị định", "chính sách"), ["trụ sở chính phủ hà nội", "hội nghị quốc hội"], ["government building", "hanoi skyline"]),
]

TOPIC_FALLBACK_KEYWORDS: dict[str, tuple[list[str], list[str]]] = {
    "Tin tức & Thời sự": (["tin tức thời sự việt nam", "thành phố việt nam"], ["vietnam city", "breaking news"]),
    "Kinh doanh & Tài chính": (["kinh tế tài chính việt nam", "tòa nhà văn phòng"], ["business finance", "city skyline"]),
    "Công nghệ & AI": (["công nghệ trí tuệ nhân tạo", "máy tính công nghệ"], ["technology computer", "artificial intelligence"]),
    "Thể thao": (["sân vận động bóng đá", "thể thao thi đấu"], ["sports stadium", "football match"]),
    "Giải trí & Showbiz": (["sân khấu âm nhạc", "sự kiện giải trí"], ["concert stage", "music performance"]),
    "Đời sống & Xã hội": (["đời sống đường phố việt nam", "đô thị việt nam"], ["vietnam street", "urban city"]),
    "Giáo dục": (["trường học học sinh", "đại học giáo dục"], ["university students", "classroom"]),
    "Sức khỏe & Y tế": (["bệnh viện y tế", "bác sĩ khám bệnh"], ["hospital doctor", "medical"]),
    "Xe & Giao thông": (["giao thông đường phố", "ô tô cao tốc"], ["highway traffic", "modern car"]),
    "Du lịch & Ẩm thực": (["du lịch việt nam", "ẩm thực đường phố"], ["vietnam travel", "asian food"]),
}

# Từ khóa trong URL ảnh thường là icon/banner quảng cáo cần loại bỏ
IGNORED_IMAGE_PATTERNS = (
    "logo",
    "icon",
    "avatar",
    "banner",
    "ads",
    "sprite",
    "pixel",
    "tracking",
    "blank",
    "placeholder",
    "default",
    "1x1",
    ".svg",
    ".gif",
)


@dataclass
class Article:
    """Cấu trúc dữ liệu đại diện cho một bài báo đã thu thập."""

    url: str
    source: str
    title: str
    summary: str
    content: str
    published_at: str
    slug: str
    image_paths: list[Path] = field(default_factory=list)


class HistoryDB:
    """Quản lý lịch sử các bài báo đã xử lý bằng SQLite để tránh làm trùng tin."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_articles (
                    url TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    published_at TEXT,
                    processed_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'done',
                    video_path TEXT
                )
                """
            )
            conn.commit()

    def is_processed(self, url: str) -> bool:
        """Kiểm tra bài báo đã từng được xử lý hay chưa."""
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT 1 FROM processed_articles WHERE url = ? LIMIT 1",
                (url,),
            )
            return cur.fetchone() is not None

    def mark_processed(
        self,
        article: Article,
        status: str = "done",
        video_path: str | Path | None = None,
    ) -> None:
        """Lưu trạng thái bài báo vào lịch sử."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO processed_articles
                (url, source, title, published_at, processed_at, status, video_path)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    article.url,
                    article.source,
                    article.title,
                    article.published_at,
                    now_iso,
                    status,
                    str(video_path) if video_path else None,
                ),
            )
            conn.commit()


class NewsCrawler:
    """Bộ thu thập tin tức từ RSS và trích xuất nội dung + hình ảnh chất lượng cao."""

    def __init__(self, config: dict[str, Any], history_db: HistoryDB) -> None:
        self.crawler_cfg = config.get("crawler", {})
        self.general_cfg = config.get("general", {})
        self.history_db = history_db

        self.rss_feeds: list[dict[str, str]] = self.crawler_cfg.get("rss_feeds", [])
        self.max_entries_per_feed: int = int(
            self.crawler_cfg.get("max_entries_per_feed", 15)
        )
        self.min_images: int = int(self.crawler_cfg.get("min_images", 2))
        self.max_images: int = int(self.crawler_cfg.get("max_images", 5))
        self.min_video_images: int = int(self.crawler_cfg.get("min_video_images", 3))
        self.auto_fill_images: bool = bool(
            self.crawler_cfg.get("auto_fill_images", True)
        )
        self.min_image_width: int = int(self.crawler_cfg.get("min_image_width", 600))
        self.fallback_image_width: int = int(
            self.crawler_cfg.get("fallback_image_width", 450)
        )
        self.timeout: int = int(self.crawler_cfg.get("request_timeout", 15))
        self.temp_dir = Path(self.general_cfg.get("temp_dir", "temp"))

        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    @staticmethod
    def _make_slug(url: str) -> str:
        digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"news_{ts}_{digest}"

    @staticmethod
    def _clean_text(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    def _fetch_html(self, url: str) -> str | None:
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except requests.RequestException as exc:
            logger.warning("Không thể tải URL %s: %s", url, exc)
            return None

    def _find_content_container(self, soup: BeautifulSoup, url: str):
        domain = urlparse(url).netloc.lower()
        for site_key, selectors in SITE_CONTENT_SELECTORS.items():
            if site_key in domain:
                for selector in selectors:
                    node = soup.select_one(selector)
                    if node and (len(node.find_all("p")) >= 2 or len(node.find_all("img")) >= 1):
                        return node

        # Fallback thông minh: chấm điểm các khối bài viết thay vì lấy mù thẻ <article> đầu tiên (hay dính thẻ tin liên quan)
        best_node = None
        best_score = 0
        fallback_selectors = (
            "div.article__body",
            "div.cms-body",
            "div.detail-content",
            "div.article-body",
            "div.post-content",
            "div.entry-content",
            "div.content-detail",
            "article",
            "main",
            "div.content",
        )
        for sel in fallback_selectors:
            for node in soup.select(sel):
                p_text_len = sum(
                    len(p.get_text(" ", strip=True))
                    for p in node.find_all("p")
                    if len(p.get_text(" ", strip=True)) >= 25
                )
                img_bonus = min(len(node.find_all("img")), 10) * 120
                score = p_text_len + img_bonus
                if score > best_score:
                    best_score = score
                    best_node = node

        if best_node is not None and best_score >= 250:
            return best_node
        return soup.body or soup

    def _extract_article_body(self, container: BeautifulSoup) -> str:
        paragraphs: list[str] = []
        for p in container.find_all("p"):
            # Bỏ qua chú thích ảnh hoặc tên tác giả ngắn
            classes = " ".join(p.get("class") or []).lower()
            if any(skip in classes for skip in ("image", "caption", "author", "source")):
                continue
            text = self._clean_text(p.get_text(" ", strip=True))
            if len(text) >= 25:
                paragraphs.append(text)
        return "\n".join(paragraphs)

    @staticmethod
    def _parse_srcset_best(srcset: str) -> str | None:
        """Chọn URL có độ phân giải cao nhất từ thuộc tính srcset."""
        candidates: list[tuple[int, str]] = []
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            url = tokens[0]
            score = 0
            if len(tokens) > 1:
                match = re.match(r"(\d+)(w|x)", tokens[1])
                if match:
                    score = int(match.group(1))
            candidates.append((score, url))
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    def _extract_candidate_image_urls(
        self,
        soup: BeautifulSoup,
        container: BeautifulSoup,
        base_url: str,
        include_og: bool = True,
    ) -> list[str]:
        raw_urls: list[str] = []

        # 1. Lấy ảnh chất lượng cao nhất trong nội dung chính bài báo
        for img in container.find_all("img"):
            chosen: str | None = None
            # Ưu tiên ảnh gốc kích thước lớn nhất (data-large-src / data-original / data-srcset)
            for attr in ("data-large-src", "data-original", "data-full-src"):
                val = img.get(attr)
                if val and not str(val).startswith("data:image"):
                    chosen = str(val).strip()
                    break
            if not chosen:
                for attr in ("data-srcset", "srcset"):
                    if img.get(attr):
                        chosen = self._parse_srcset_best(str(img[attr]))
                        if chosen:
                            break
            if not chosen:
                for attr in ("data-src", "data-lazy-src", "src"):
                    val = img.get(attr)
                    if val and not str(val).startswith("data:image"):
                        chosen = str(val).strip()
                        break
            if chosen:
                raw_urls.append(urljoin(base_url, chosen))

        # 2. Chỉ đưa og:image xuống cuối cùng làm phương án dự phòng (tránh lấy thumbnail cắt ngang 600x315 thay vì ảnh gốc bài viết)
        if include_og:
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                raw_urls.append(urljoin(base_url, str(og_img["content"]).strip()))

        # 3. Loại trùng và lọc URL rác/icon
        clean_urls: list[str] = []
        seen: set[str] = set()
        for url in raw_urls:
            if not url.startswith(("http://", "https://")):
                continue
            lower = url.lower()
            if any(pat in lower for pat in IGNORED_IMAGE_PATTERNS):
                continue
            if url not in seen:
                seen.add(url)
                clean_urls.append(url)
        return clean_urls

    @staticmethod
    def _open_image_bytes(raw_bytes: bytes) -> Image.Image:
        """Mở ảnh bằng Pillow (hỗ trợ JPG/PNG/WebP/AVIF, có fallback FFmpeg cho AVIF nếu hệ thống thiếu libavif)."""
        try:
            with Image.open(BytesIO(raw_bytes)) as img:
                return img.convert("RGB").copy()
        except Exception:
            import subprocess
            import imageio_ffmpeg

            ff = imageio_ffmpeg.get_ffmpeg_exe()
            proc = subprocess.run(
                [
                    ff,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "pipe:1",
                ],
                input=raw_bytes,
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout:
                with Image.open(BytesIO(proc.stdout)) as decoded:
                    return decoded.convert("RGB").copy()
            raise

    def _download_quality_images(
        self, image_urls: list[str], dest_dir: Path
    ) -> list[Path]:
        """
        Tải ảnh và ưu tiên các ảnh sắc nét độ phân giải cao (đặc biệt ưu tiên ảnh dọc/cao
        để dựng video 9:16 không bị bể hình hay zoom quá mức).
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        high_res: list[tuple[float, Image.Image, str]] = []
        fallback_res: list[tuple[float, Image.Image, str]] = []

        # Quét rộng hơn một chút (tối đa 16 URL đầu) để chọn ra max_images ảnh nét nhất
        scan_limit = max(self.max_images * 3, 12)
        for idx, img_url in enumerate(image_urls[:scan_limit]):
            if len(high_res) >= self.max_images + 2:
                break
            try:
                resp = self.session.get(img_url, timeout=self.timeout)
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower()
                if "image" not in content_type and not img_url.lower().endswith(
                    (".jpg", ".jpeg", ".png", ".webp", ".avif")
                ):
                    continue

                rgb_copy = self._open_image_bytes(resp.content)
                width, height = rgb_copy.size
                if width < self.fallback_image_width or height < 300:
                    logger.debug(
                        "Bỏ qua ảnh kích thước nhỏ (%dx%d): %s",
                        width,
                        height,
                        img_url,
                    )
                    continue
                aspect = width / max(height, 1)
                # Loại bỏ banner siêu rộng hoặc cột quảng cáo siêu hẹp
                if aspect > 2.4 or aspect < 0.35:
                    logger.debug(
                        "Bỏ qua ảnh tỷ lệ bất thường (%dx%d): %s",
                        width,
                        height,
                        img_url,
                    )
                    continue

                # Điểm ưu tiên: độ sắc nét (chiều cao càng gần 1920 càng ít phải phóng to -> cực nét trên 9:16!)
                vertical_bonus = 1.35 if height >= width else 1.0
                quality_score = float(width * height) * vertical_bonus
                if width >= self.min_image_width and height >= 480:
                    high_res.append((quality_score, rgb_copy, img_url))
                else:
                    fallback_res.append((quality_score, rgb_copy, img_url))
            except Exception as exc:
                logger.debug("Không thể tải/xử lý ảnh #%d (%s): %s", idx, img_url, exc)

        # Chọn ra các ảnh nét nhất nhưng vẫn giữ thứ tự tự nhiên xuất hiện trong bài
        if len(high_res) > self.max_images:
            # Sắp xếp lấy top max_images ảnh nét nhất (ưu tiên ảnh cao >= 800px / dọc)
            indexed = list(enumerate(high_res))
            top_indices = {
                i
                for i, _ in sorted(
                    indexed, key=lambda pair: pair[1][0], reverse=True
                )[: self.max_images]
            }
            selected = [item for i, item in indexed if i in top_indices]
        else:
            selected = list(high_res)

        if len(selected) < self.min_images and fallback_res:
            fallback_res.sort(key=lambda item: item[0], reverse=True)
            need = self.max_images - len(selected)
            selected.extend(fallback_res[:need])

        saved_paths: list[Path] = []
        for idx, (_score, rgb_img, _url) in enumerate(selected, start=1):
            out_path = dest_dir / f"img_{idx:02d}.jpg"
            rgb_img.save(out_path, format="JPEG", quality=95, subsampling=0)
            saved_paths.append(out_path)
            logger.info(
                "Đã tải ảnh HD #%d (%dx%d) -> %s",
                idx,
                rgb_img.width,
                rgb_img.height,
                out_path.name,
            )

        return saved_paths

    def fetch_new_articles(self, limit: int = 1) -> list[Article]:
        """
        Quét lần lượt danh sách RSS để lấy tối đa `limit` bài viết mới chưa xử lý,
        đầy đủ nội dung và đủ số ảnh chất lượng cao.
        """
        collected: list[Article] = []

        for feed_cfg in self.rss_feeds:
            if len(collected) >= limit:
                break

            source_name = feed_cfg.get("name", "Unknown")
            feed_url = feed_cfg.get("url", "")
            if not feed_url:
                continue

            logger.info("Đang đọc RSS [%s]: %s", source_name, feed_url)
            rss_xml = self._fetch_html(feed_url)
            if not rss_xml:
                continue

            parsed_feed = feedparser.parse(rss_xml)
            entries = parsed_feed.entries[: self.max_entries_per_feed]
            logger.info("Tìm thấy %d mục tin từ %s", len(entries), source_name)

            for entry in entries:
                if len(collected) >= limit:
                    break

                url = entry.get("link", "").strip()
                title = self._clean_text(entry.get("title", ""))
                if not url or not title:
                    continue

                if self.history_db.is_processed(url):
                    continue

                logger.info("Đang phân tích bài mới: %s", title)
                html = self._fetch_html(url)
                if not html:
                    continue

                soup = BeautifulSoup(html, "html.parser")
                container = self._find_content_container(soup, url)
                body_text = self._extract_article_body(container)

                # Tóm tắt ngắn từ RSS (bỏ thẻ HTML nếu có)
                raw_summary = entry.get("summary", "")
                summary_text = self._clean_text(
                    BeautifulSoup(raw_summary, "html.parser").get_text(" ", strip=True)
                )

                if len(body_text) < 200:
                    logger.warning(
                        "Nội dung bài quá ngắn (%d ký tự), bỏ qua: %s",
                        len(body_text),
                        url,
                    )
                    continue

                slug = self._make_slug(url)
                img_dir = self.temp_dir / slug / "images"
                candidate_imgs = self._extract_candidate_image_urls(
                    soup, container, url
                )
                downloaded_imgs = self._download_quality_images(candidate_imgs, img_dir)

                if len(downloaded_imgs) < self.min_images and not self.auto_fill_images:
                    logger.warning(
                        "Bài chỉ có %d/%d ảnh đạt chuẩn, bỏ qua: %s",
                        len(downloaded_imgs),
                        self.min_images,
                        title,
                    )
                    # Dọn ảnh tạm của bài bị bỏ qua
                    for path in downloaded_imgs:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                    continue
                if len(downloaded_imgs) < self.min_video_images:
                    logger.info(
                        "Bài hiện có %d/%d ảnh -> sẽ tự tìm thêm ảnh minh họa theo nội dung tin.",
                        len(downloaded_imgs),
                        self.min_video_images,
                    )

                article = Article(
                    url=url,
                    source=source_name,
                    title=title,
                    summary=summary_text,
                    content=body_text,
                    published_at=entry.get("published", ""),
                    slug=slug,
                    image_paths=downloaded_imgs,
                )
                collected.append(article)
                logger.info(
                    "Thu thập thành công bài [%s] với %d ảnh chất lượng cao.",
                    article.title,
                    len(article.image_paths),
                )

        if not collected:
            logger.warning("Không tìm thấy bài báo mới nào đủ điều kiện trong đợt quét này.")
        return collected

    def fetch_article_from_url(
        self, url: str, ignore_history: bool = True
    ) -> Article:
        """
        Thu thập trực tiếp 1 bài báo từ đường link do người dùng cung cấp.
        Cho phép dựng video ngay cả khi bài chỉ có 1 ảnh chất lượng tốt.
        """
        clean_url = url.strip()
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("Đường link không hợp lệ (cần bắt đầu bằng http:// hoặc https://).")

        if not ignore_history and self.history_db.is_processed(clean_url):
            raise ValueError("Link bài báo này đã từng được tạo video trước đó.")

        parsed = urlparse(clean_url)
        domain = parsed.netloc.lower().replace("www.", "")
        source_map = {
            "vnexpress.net": "VnExpress",
            "tuoitre.vn": "TuoiTre",
            "thanhnien.vn": "ThanhNien",
            "dantri.com.vn": "DanTri",
            "vietnamnet.vn": "VietnamNet",
            "kenh14.vn": "Kenh14",
            "soha.vn": "Soha",
            "cafef.vn": "CafeF",
            "cafebiz.vn": "CafeBiz",
            "laodong.vn": "LaoDong",
            "tienphong.vn": "TienPhong",
            "vtv.vn": "VTV",
            "zingnews.vn": "ZNews",
            "znews.vn": "ZNews",
        }
        source_name = next(
            (name for key, name in source_map.items() if key in domain),
            domain.split(".")[0].capitalize() if domain else "TinTuc",
        )

        logger.info("Đang tải trực tiếp bài báo từ link [%s]: %s", source_name, clean_url)
        html = self._fetch_html(clean_url)
        if not html:
            raise RuntimeError(f"Không thể truy cập hoặc tải nội dung từ link: {clean_url}")

        soup = BeautifulSoup(html, "html.parser")

        # Trích xuất tiêu đề (ưu tiên h1 -> og:title -> title)
        title = ""
        h1 = soup.find("h1")
        if h1:
            title = self._clean_text(h1.get_text(" ", strip=True))
        if not title:
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                title = self._clean_text(str(og_title["content"]))
        if not title and soup.title:
            title = self._clean_text(soup.title.get_text(" ", strip=True))
        if not title:
            title = f"Tin nóng từ {source_name}"

        # Trích xuất mô tả ngắn (og:description)
        summary = ""
        og_desc = soup.find("meta", property="og:description") or soup.find(
            "meta", attrs={"name": "description"}
        )
        if og_desc and og_desc.get("content"):
            summary = self._clean_text(str(og_desc["content"]))

        # Trích xuất nội dung chính
        container = self._find_content_container(soup, clean_url)
        body_text = self._extract_article_body(container)
        if len(body_text) < 120:
            # Fallback quét toàn trang nếu trang có cấu trúc DOM lạ
            body_text = self._extract_article_body(soup.body or soup)
        if len(body_text) < 80 and summary:
            body_text = f"{title}. {summary}"
        if len(body_text) < 50:
            raise RuntimeError("Không trích xuất đủ nội dung văn bản từ đường link này.")

        # Tải 2-5 ảnh chất lượng cao (ưu tiên ảnh trong nội dung bài trước, chỉ fallback toàn trang nếu thiếu)
        slug = self._make_slug(clean_url)
        img_dir = self.temp_dir / slug / "images"
        candidate_imgs = self._extract_candidate_image_urls(
            soup, container, clean_url, include_og=False
        )
        if len(candidate_imgs) < self.min_images:
            extra_imgs = self._extract_candidate_image_urls(
                soup, soup.body or soup, clean_url, include_og=True
            )
            for u in extra_imgs:
                if u not in candidate_imgs:
                    candidate_imgs.append(u)
        downloaded_imgs = self._download_quality_images(candidate_imgs, img_dir)

        if not downloaded_imgs and not self.auto_fill_images:
            raise RuntimeError(
                "Không tải được hình ảnh nào đạt độ phân giải chuẩn từ bài báo này."
            )
        if len(downloaded_imgs) < self.min_video_images:
            logger.info(
                "Link bài báo chỉ có %d/%d ảnh -> sẽ tự tìm thêm ảnh minh họa theo nội dung.",
                len(downloaded_imgs),
                self.min_video_images,
            )

        article = Article(
            url=clean_url,
            source=source_name,
            title=title,
            summary=summary,
            content=body_text,
            published_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
            slug=slug,
            image_paths=downloaded_imgs,
        )
        logger.info(
            "Đã trích xuất thành công từ link: '%s' (%d ảnh).",
            article.title,
            len(article.image_paths),
        )
        return article

    def download_custom_images(
        self, image_inputs: list[str], dest_dir: Path
    ) -> list[Path]:
        """
        Tải danh sách ảnh do người dùng truyền vào (giữ nguyên thứ tự).
        Hỗ trợ cả đường link URL (http/https) và đường dẫn file ảnh trên máy.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved_paths: list[Path] = []
        seen: set[str] = set()

        for idx, raw in enumerate(image_inputs, start=1):
            item = str(raw).strip().strip('"').strip("'")
            if not item or item in seen:
                continue
            seen.add(item)

            try:
                if item.startswith(("http://", "https://")):
                    parsed = urlparse(item)
                    headers = {
                        "Referer": f"{parsed.scheme}://{parsed.netloc}/",
                        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    }
                    resp = self.session.get(
                        item, headers=headers, timeout=self.timeout
                    )
                    resp.raise_for_status()
                    img_bytes = resp.content
                else:
                    local_path = Path(item)
                    if not local_path.is_file():
                        logger.warning("Không tìm thấy file ảnh cục bộ: %s", item)
                        continue
                    img_bytes = local_path.read_bytes()

                with Image.open(BytesIO(img_bytes)) as img:
                    width, height = img.size
                    if width < 200 or height < 200:
                        logger.warning(
                            "Bỏ qua ảnh kích thước quá nhỏ (%dx%d): %s",
                            width,
                            height,
                            item,
                        )
                        continue
                    rgb_img = img.convert("RGB").copy()

                out_path = dest_dir / f"custom_{len(saved_paths) + 1:02d}.jpg"
                rgb_img.save(out_path, format="JPEG", quality=95, subsampling=0)
                saved_paths.append(out_path)
                logger.info(
                    "Đã chuẩn bị ảnh #%d (%dx%d) -> %s",
                    len(saved_paths),
                    rgb_img.width,
                    rgb_img.height,
                    out_path.name,
                )
            except Exception as exc:
                logger.warning("Không thể tải/đọc ảnh #%d (%s): %s", idx, item, exc)

        return saved_paths

    # =========================================================================
    # TỰ ĐỘNG TÌM THÊM ẢNH MINH HỌA TRÊN MẠNG KHI BÀI THIẾU ẢNH (< 3 ẢNH)
    # =========================================================================

    @staticmethod
    def _extract_fallback_image_queries(
        title: str, content: str = "", topic: str = ""
    ) -> tuple[list[str], list[str]]:
        """Trả về (cụm từ tiếng Việt cho Bing, cụm từ tiếng Anh cho Openverse/Wikimedia)."""
        haystack = f"{title} {content[:600]}".lower()
        vn_queries: list[str] = []
        en_queries: list[str] = []

        for vn_terms, v_list, e_list in VIETNAMESE_IMAGE_KEYWORDS:
            if any(term in haystack for term in vn_terms):
                for q in v_list:
                    if q not in vn_queries:
                        vn_queries.append(q)
                for q in e_list:
                    if q not in en_queries:
                        en_queries.append(q)
                if len(vn_queries) >= 4:
                    break

        # Luôn bổ sung tiêu đề ngắn (5-6 từ đầu) nếu chưa khớp từ khóa nào
        short_title = " ".join(str(title or "").split()[:6]).strip()
        if short_title and short_title not in vn_queries:
            vn_queries.append(short_title)

        t_vn, t_en = TOPIC_FALLBACK_KEYWORDS.get(
            topic,
            (["tin tức việt nam", "thành phố việt nam"], ["vietnam city", "breaking news"]),
        )
        for q in t_vn:
            if q not in vn_queries:
                vn_queries.append(q)
        for q in t_en:
            if q not in en_queries:
                en_queries.append(q)

        return vn_queries[:5], en_queries[:4]

    def _search_bing_images(self, query: str, limit: int = 12) -> list[str]:
        """Tìm ảnh chụp thực tế từ thẻ kết quả a.iusc của Bing (kiểm tra khớp tiêu đề)."""
        try:
            resp = self.session.get(
                "https://www.bing.com/images/search",
                params={"q": query, "form": "HDRSC3", "first": 1},
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            soup = BeautifulSoup(resp.text, "html.parser")
            cards = soup.select("a.iusc")
            if not cards:
                return []

            query_tokens = [w for w in query.lower().split() if len(w) >= 2]
            clean: list[str] = []
            seen: set[str] = set()
            for a in cards:
                raw_m = a.get("m")
                if not raw_m:
                    continue
                try:
                    meta = json.loads(str(raw_m))
                except Exception:
                    continue
                url = html_lib.unescape(str(meta.get("murl") or "")).strip()
                title_txt = str(meta.get("t") or "").lower()
                if not url.startswith(("http://", "https://")) or url in seen:
                    continue
                lower = url.lower()
                if any(pat in lower for pat in IGNORED_IMAGE_PATTERNS):
                    continue
                if any(dom in lower for dom in BLOCKED_WEB_IMAGE_DOMAINS):
                    continue
                # Yêu cầu tiêu đề hoặc URL phải có ít nhất 1 từ khớp từ khóa để tránh ảnh rác
                if query_tokens and not any(
                    tok in title_txt or tok in lower for tok in query_tokens
                ):
                    continue
                seen.add(url)
                clean.append(url)
                if len(clean) >= limit:
                    break
            return clean
        except Exception as exc:
            logger.debug("Bing image search lỗi (%s): %s", query, exc)
            return []

    def _search_flickr_images(self, query: str, limit: int = 12) -> list[str]:
        """Tìm ảnh chụp HD thực tế (1024px) qua Flickr Public Photos JSON Feed (miễn phí, không cần key)."""
        try:
            tokens = [t.strip() for t in re.split(r"[\s,]+", query.strip()) if t.strip()]
            if not tokens:
                return []
            tags_str = ",".join(tokens[:3])
            resp = self.session.get(
                "https://www.flickr.com/services/feeds/photos_public.gne",
                params={
                    "format": "json",
                    "nojsoncallback": 1,
                    "tags": tags_str,
                    "tagmode": "all" if len(tokens) <= 2 else "any",
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            items = resp.json().get("items") or []
            urls: list[str] = []
            for item in items:
                media_m = str((item.get("media") or {}).get("m") or "").strip()
                if not media_m.startswith(("http://", "https://")):
                    continue
                # Nâng cấp từ _m.jpg (240px) lên _b.jpg (1024px HD)
                hd_url = re.sub(r"_m(\.[a-zA-Z0-9]+)$", r"_b\1", media_m)
                urls.append(hd_url)
                if len(urls) >= limit:
                    break
            return urls
        except Exception as exc:
            logger.debug("Flickr public feed lỗi (%s): %s", query, exc)
            return []

    def _search_openverse_images(self, query: str, limit: int = 10) -> list[str]:
        """Tìm ảnh chụp thật (photograph) miễn phí bản quyền qua Openverse API."""
        try:
            resp = self.session.get(
                "https://api.openverse.org/v1/images/",
                params={
                    "q": query,
                    "page_size": limit,
                    "category": "photograph",
                    "extension": "jpg",
                    "mature": "false",
                },
                headers={
                    "User-Agent": "VideoAutoNews/1.0 (https://github.com/jonson42/VideoAuto)",
                    "Accept": "application/json",
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            results = resp.json().get("results") or []
            urls: list[str] = []
            for item in results:
                w = int(item.get("width") or 0)
                h = int(item.get("height") or 0)
                url = str(item.get("url") or "").strip()
                if not url.startswith(("http://", "https://")):
                    continue
                lower = url.lower()
                if any(pat in lower for pat in IGNORED_IMAGE_PATTERNS):
                    continue
                if w and h and (w < 600 or h < 400):
                    continue
                urls.append(url)
            return urls
        except Exception as exc:
            logger.debug("Openverse search lỗi (%s): %s", query, exc)
            return []

    def _search_wikimedia_images(self, query: str, limit: int = 8) -> list[str]:
        """Nguồn dự phòng tìm ảnh chất lượng cao từ Wikimedia Commons."""
        try:
            resp = self.session.get(
                "https://commons.wikimedia.org/w/api.php",
                params={
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": f"{query} filetype:bitmap",
                    "gsrnamespace": 6,
                    "gsrlimit": limit,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "iiurlwidth": 1280,
                },
                headers={
                    "User-Agent": "VideoAutoNews/1.0 (https://github.com/jonson42/VideoAuto)",
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return []
            pages = (resp.json().get("query") or {}).get("pages") or {}
            urls: list[str] = []
            for page in pages.values():
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime") or "").lower()
                if "svg" in mime or "gif" in mime or "tiff" in mime:
                    continue
                w = int(info.get("width") or 0)
                h = int(info.get("height") or 0)
                if w < 450 or h < 300:
                    continue
                url = str(info.get("thumburl") or info.get("url") or "").strip()
                if url.startswith(("http://", "https://")):
                    urls.append(url)
            return urls
        except Exception as exc:
            logger.debug("Wikimedia search lỗi (%s): %s", query, exc)
            return []

    def supplement_images_online(
        self,
        existing_paths: list[Path],
        dest_dir: Path,
        title: str,
        content: str = "",
        topic: str = "",
        search_keywords: list[str] | None = None,
        target_count: int | None = None,
    ) -> list[Path]:
        """
        Nếu số lượng ảnh < target_count (mặc định 3), tự động tìm thêm ảnh minh họa
        phù hợp nội dung tin từ Openverse & Wikimedia Commons để đủ số lượng.
        """
        min_needed = target_count if target_count is not None else self.min_video_images
        result_paths = list(existing_paths)
        if not self.auto_fill_images or len(result_paths) >= min_needed:
            return result_paths

        missing = min_needed - len(result_paths)
        fb_vn, fb_en = self._extract_fallback_image_queries(title, content, topic)

        # Tách từ khóa AI (thường tiếng Anh) vào en_queries, giữ tiếng Việt ở vn_queries
        vn_queries: list[str] = list(fb_vn)
        en_queries: list[str] = []
        for kw in search_keywords or []:
            clean_kw = str(kw).strip()
            if not clean_kw:
                continue
            if all(ord(ch) < 128 for ch in clean_kw):
                if clean_kw not in en_queries:
                    en_queries.append(clean_kw)
            else:
                if clean_kw not in vn_queries:
                    vn_queries.insert(0, clean_kw)
        for q in fb_en:
            if q not in en_queries:
                en_queries.append(q)

        logger.info(
            "Bài hiện có %d/%d ảnh -> tự tìm thêm %d ảnh trên mạng (từ khóa: %s)...",
            len(result_paths),
            min_needed,
            missing,
            ", ".join(en_queries[:3]),
        )

        dest_dir.mkdir(parents=True, exist_ok=True)
        tried_urls: set[str] = set()
        web_idx = 0

        def _try_download_candidates(
            candidates: list[str], label: str, max_take: int = 10
        ) -> None:
            nonlocal web_idx
            taken_this_call = 0
            for img_url in candidates:
                if len(result_paths) >= min_needed or taken_this_call >= max_take:
                    return
                if img_url in tried_urls:
                    continue
                tried_urls.add(img_url)
                try:
                    parsed = urlparse(img_url)
                    headers = {
                        "Referer": f"{parsed.scheme}://{parsed.netloc}/",
                        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                    }
                    resp = self.session.get(
                        img_url, headers=headers, timeout=self.timeout
                    )
                    resp.raise_for_status()
                    with Image.open(BytesIO(resp.content)) as img:
                        width, height = img.size
                        if width < 480 or height < 320:
                            continue
                        aspect = width / max(height, 1)
                        if aspect > 2.5 or aspect < 0.4:
                            continue
                        rgb_img = img.convert("RGB").copy()

                    web_idx += 1
                    taken_this_call += 1
                    out_path = dest_dir / f"web_auto_{web_idx:02d}.jpg"
                    rgb_img.save(out_path, format="JPEG", quality=95, subsampling=0)
                    result_paths.append(out_path)
                    logger.info(
                        "Đã tự tìm & tải ảnh bổ sung #%d (%dx%d | '%s') -> %s",
                        web_idx,
                        rgb_img.width,
                        rgb_img.height,
                        label,
                        out_path.name,
                    )
                except Exception as exc:
                    logger.debug("Bỏ qua ảnh tìm kiếm lỗi (%s): %s", img_url, exc)

        # Ưu tiên 1: Flickr Public HD Photos (mỗi từ khóa lấy tối đa 1 ảnh trước để đa dạng góc chụp)
        per_kw_limit = 1 if len(en_queries) >= missing else missing
        for en_q in en_queries:
            if len(result_paths) >= min_needed:
                break
            _try_download_candidates(
                self._search_flickr_images(en_q, limit=15),
                en_q,
                max_take=per_kw_limit,
            )

        # Nếu vẫn chưa đủ, cho phép lấy thêm từ từ khóa đầu tiên hoặc Openverse/Wikimedia
        if len(result_paths) < min_needed:
            for en_q in en_queries:
                if len(result_paths) >= min_needed:
                    break
                cands = self._search_flickr_images(en_q, limit=15)
                cands.extend(self._search_openverse_images(en_q, limit=8))
                if len(cands) < 3:
                    cands.extend(self._search_wikimedia_images(en_q, limit=6))
                _try_download_candidates(cands, en_q, max_take=min_needed)

        if len(result_paths) < min_needed:
            logger.warning(
                "Chỉ tìm bổ sung được tổng %d/%d ảnh cho bài '%s'.",
                len(result_paths),
                min_needed,
                title,
            )
        return result_paths
