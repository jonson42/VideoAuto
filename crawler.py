"""
crawler.py - Module thu thập tin tức từ RSS báo chí Việt Nam, tải ảnh chất lượng cao
và lưu lịch sử chống trùng lặp bằng SQLite.
"""

from __future__ import annotations

import hashlib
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
                    if node:
                        return node

        # Fallback cho các trang báo khác
        for fallback in ("article", "main", "div.content", "div.article-body"):
            node = soup.select_one(fallback)
            if node:
                return node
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
        self, soup: BeautifulSoup, container: BeautifulSoup, base_url: str
    ) -> list[str]:
        raw_urls: list[str] = []

        # 1. Lấy ảnh trong nội dung chính bài báo
        for img in container.find_all("img"):
            chosen: str | None = None
            for attr in ("data-srcset", "srcset"):
                if img.get(attr):
                    chosen = self._parse_srcset_best(str(img[attr]))
                    if chosen:
                        break
            if not chosen:
                for attr in ("data-src", "data-original", "data-lazy-src", "src"):
                    val = img.get(attr)
                    if val and not str(val).startswith("data:image"):
                        chosen = str(val).strip()
                        break
            if chosen:
                raw_urls.append(urljoin(base_url, chosen))

        # 2. Bổ sung ảnh đại diện OpenGraph (thường có chất lượng rất tốt)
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

    def _download_quality_images(
        self, image_urls: list[str], dest_dir: Path
    ) -> list[Path]:
        """
        Tải ảnh và ưu tiên các ảnh có độ phân giải cao (>= min_image_width),
        tránh ảnh quá dẹt (banner) hoặc quá nhỏ gây mờ khi dựng video HD 1080x1920.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        high_res: list[tuple[int, Image.Image, str]] = []
        fallback_res: list[tuple[int, Image.Image, str]] = []

        for idx, img_url in enumerate(image_urls):
            if len(high_res) >= self.max_images:
                break
            try:
                resp = self.session.get(img_url, timeout=self.timeout)
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "").lower()
                if "image" not in content_type and not img_url.lower().endswith(
                    (".jpg", ".jpeg", ".png", ".webp")
                ):
                    continue

                with Image.open(BytesIO(resp.content)) as img:
                    width, height = img.size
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
                    if aspect > 2.6 or aspect < 0.35:
                        logger.debug(
                            "Bỏ qua ảnh tỷ lệ bất thường (%dx%d): %s",
                            width,
                            height,
                            img_url,
                        )
                        continue

                    rgb_copy = img.convert("RGB").copy()
                    area = width * height
                    if width >= self.min_image_width and height >= 360:
                        high_res.append((area, rgb_copy, img_url))
                    else:
                        fallback_res.append((area, rgb_copy, img_url))
            except Exception as exc:
                logger.debug("Không thể tải/xử lý ảnh #%d (%s): %s", idx, img_url, exc)

        # Ưu tiên ảnh độ phân giải cao nhất, chỉ lấy thêm ảnh dự phòng nếu chưa đủ
        selected = high_res[: self.max_images]
        if len(selected) < self.min_images and fallback_res:
            fallback_res.sort(key=lambda item: item[0], reverse=True)
            need = self.max_images - len(selected)
            selected.extend(fallback_res[:need])

        saved_paths: list[Path] = []
        for idx, (_area, rgb_img, _url) in enumerate(selected, start=1):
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

                if len(downloaded_imgs) < self.min_images:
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

        # Tải 1-3 ảnh chất lượng cao
        slug = self._make_slug(clean_url)
        img_dir = self.temp_dir / slug / "images"
        candidate_imgs = self._extract_candidate_image_urls(soup, container, clean_url)
        if not candidate_imgs:
            candidate_imgs = self._extract_candidate_image_urls(
                soup, soup.body or soup, clean_url
            )
        downloaded_imgs = self._download_quality_images(candidate_imgs, img_dir)

        if not downloaded_imgs:
            raise RuntimeError(
                "Không tải được hình ảnh nào đạt độ phân giải chuẩn từ bài báo này."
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
