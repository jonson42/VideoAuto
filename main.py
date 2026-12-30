"""
main.py - File điều phối chính kết nối toàn bộ pipeline:
Thu thập tin RSS -> AI viết kịch bản -> Edge-TTS & Dựng video 9:16 -> Đăng bài & Hẹn giờ APScheduler.

Cách chạy:
  - Chạy ngay 1 lần để kiểm tra:       python main.py --now
  - Chạy thử chỉ xuất video (ko đăng): python main.py --now --no-upload
  - Chạy nền tự động theo khung giờ:   python main.py
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from crawler import Article, HistoryDB, NewsCrawler
from summarizer import NewsSummarizer
from telegram_notifier import TelegramNotifier
from tts_and_video import TTSAndVideoBuilder
from uploader import VideoUploader


def setup_logging(log_dir: str | Path) -> None:
    """Cấu hình ghi log ra cả terminal (hỗ trợ tiếng Việt UTF-8) và file xoay vòng."""
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    # Đảm bảo console Windows hiển thị tiếng Việt có dấu không bị lỗi font/UnicodeEncodeError
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        log_path / "app.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)


def load_config(config_path: str | Path) -> dict[str, Any]:
    path = Path(config_path)
    if not path.is_file():
        example_path = path.with_name("config.example.json")
        if example_path.is_file():
            shutil.copyfile(example_path, path)
        else:
            raise FileNotFoundError(f"Không tìm thấy file cấu hình: {path.resolve()}")
    cfg = json.loads(path.read_text(encoding="utf-8"))

    # Cho phép ghi đè nhanh qua biến môi trường (tiện lợi cho GitHub Actions / Docker)
    if os.getenv("AI_PROVIDER"):
        cfg.setdefault("ai", {})["provider"] = os.getenv("AI_PROVIDER", "").strip()
    if os.getenv("GEMINI_MODEL"):
        cfg.setdefault("ai", {})["gemini_model"] = os.getenv("GEMINI_MODEL", "").strip()
    if os.getenv("OPENAI_MODEL"):
        cfg.setdefault("ai", {})["openai_model"] = os.getenv("OPENAI_MODEL", "").strip()
    if os.getenv("TTS_PROVIDER"):
        cfg.setdefault("tts", {})["provider"] = os.getenv("TTS_PROVIDER", "").strip()
    if os.getenv("VIDEO_BITRATE"):
        cfg.setdefault("video", {})["bitrate"] = os.getenv("VIDEO_BITRATE", "").strip()
    outro_env = os.getenv("OUTRO_ENABLED", "").strip().lower()
    if outro_env in ("1", "true", "yes", "on"):
        cfg.setdefault("video", {})["outro_enabled"] = True
    elif outro_env in ("0", "false", "no", "off"):
        cfg.setdefault("video", {})["outro_enabled"] = False
    platform_mode = os.getenv("VIDEO_PLATFORM_MODE", "").strip().lower()
    if platform_mode in ("1", "facebook", "fb"):
        cfg.setdefault("video", {})["export_platforms"] = ["facebook"]
    elif platform_mode in ("2", "tiktok", "tt"):
        cfg.setdefault("video", {})["export_platforms"] = ["tiktok"]
    elif platform_mode in ("3", "both", "all"):
        cfg.setdefault("video", {})["export_platforms"] = ["tiktok", "facebook"]
    if os.getenv("TELEGRAM_ENABLED", "").lower() in ("1", "true", "yes"):
        cfg.setdefault("telegram", {})["enabled"] = True

    return cfg


def _build_platform_caption_and_tags(
    platform: str,
    caption: str,
    base_hashtags: list[str],
    source: str,
    topic: str = "",
) -> tuple[str, list[str]]:
    """
    Tùy chỉnh caption và hashtag chuẩn SEO theo CHỦ ĐỀ (tránh spam hashtag chung chung
    như #facebookreels, #fyp, #xuhuong làm loãng thuật toán phân loại chủ đề).
    """
    generic_ban = {
        "#fyp",
        "#xuhuong",
        "#shorts",
        "#viral",
        "#reels",
        "#facebookreels",
        "#trending",
    }
    clean_tags = [
        t.strip()
        for t in base_hashtags
        if t.strip() and t.strip().lower() not in generic_ban
    ]

    if platform == "tiktok":
        merged = list(dict.fromkeys(clean_tags))[:5]
        if len(merged) < 3:
            for fallback in ("#tintuc24h", "#tinnong"):
                if fallback not in merged:
                    merged.append(fallback)
        return caption.strip(), merged[:5]

    if platform == "facebook":
        # Facebook Reels ưu tiên 3-5 hashtag sát chủ đề + mô tả giàu từ khóa chủ đề
        merged = list(dict.fromkeys(clean_tags))[:5]
        if len(merged) < 3:
            for fallback in ("#tintuc", "#thoisu"):
                if fallback not in merged:
                    merged.append(fallback)
        topic_prefix = f"Chủ đề: {topic}\n" if topic else ""
        final_caption = f"{topic_prefix}{caption.strip()}"
        return final_caption, merged[:5]

    return caption.strip(), clean_tags[:5]


def _build_platform_title(
    platform: str,
    headline: str,
    source: str,
) -> str:
    """Tạo tiêu đề (Title) ngắn gọn, chuẩn đăng lên TikTok hoặc Facebook."""
    clean_hl = " ".join(str(headline or "").split()).strip()
    if platform == "tiktok":
        return f"🔥 {clean_hl}" if clean_hl and not clean_hl.startswith("🔥") else clean_hl
    if platform == "facebook":
        prefix = f"[{source}] " if source else ""
        if clean_hl.startswith("["):
            return clean_hl
        return f"{prefix}{clean_hl}".strip()
    return clean_hl


def save_video_metadata(
    output_dir: Path,
    slug: str,
    article_url: str,
    source: str,
    headline: str,
    caption: str,
    hashtags: list[str],
    video_path: Path,
    srt_path: Path,
    platform: str = "tiktok",
    resolution: str = "1080x1920",
    title: str = "",
    topic: str = "",
    facebook_topics: list[str] | None = None,
    pinned_comment: str = "",
) -> Path:
    """Lưu file JSON metadata đi kèm từng video nền tảng để dễ copy title/caption/chủ đề/bình luận."""
    meta_path = output_dir / f"{video_path.stem}_meta.json"
    final_title = title.strip() or _build_platform_title(platform, headline, source)
    meta = {
        "platform": platform,
        "resolution": resolution,
        "source": source,
        "article_url": article_url,
        "topic": topic,
        "facebook_topics": facebook_topics or ([topic] if topic else []),
        "pinned_comment": pinned_comment,
        "title": final_title,
        "headline": headline,
        "caption": caption,
        "hashtags": hashtags,
        "full_caption": f"{caption}\n\n{' '.join(hashtags)}".strip(),
        "video_path": str(video_path.resolve()),
        "srt_path": str(srt_path.resolve()),
    }
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meta_path


def process_articles(
    config: dict[str, Any],
    articles: list[Article],
    history_db: HistoryDB,
    force_no_upload: bool = False,
    script_style: str | None = None,
    target_platforms: list[str] | None = None,
    send_telegram: bool = False,
    progress_callback: Callable[[int, str], None] | None = None,
) -> list[Path]:
    """Chạy Bước 2 -> Bước 5 cho danh sách bài báo đã thu thập và trả về danh sách file video."""
    logger = logging.getLogger("pipeline")
    general_cfg = config.get("general", {})
    video_cfg = config.get("video", {})

    output_dir = Path(general_cfg.get("output_dir", "output"))
    temp_dir = Path(general_cfg.get("temp_dir", "temp"))
    cleanup_temp = bool(general_cfg.get("cleanup_temp", True))

    raw_platforms = target_platforms or video_cfg.get(
        "export_platforms", ["tiktok", "facebook"]
    )
    platforms = [
        str(p).lower().strip()
        for p in raw_platforms
        if str(p).lower().strip() in ("tiktok", "facebook")
    ]
    platforms = list(dict.fromkeys(platforms)) or ["tiktok", "facebook"]

    summarizer = NewsSummarizer(config)
    crawler = NewsCrawler(config, history_db)
    builder = TTSAndVideoBuilder(config)
    uploader = VideoUploader(config)
    notifier = TelegramNotifier(config)
    should_send_tg = bool(send_telegram or notifier.enabled)

    created_videos: list[Path] = []
    total = len(articles)

    def notify(pct: int, msg: str) -> None:
        if progress_callback:
            try:
                progress_callback(pct, msg)
            except Exception:
                pass

    for idx, article in enumerate(articles, start=1):
        base_pct = int(((idx - 1) / max(total, 1)) * 100)
        span = int(100 / max(total, 1))
        logger.info(
            "--- Đang xử lý bài %d/%d (%s): [%s] %s ---",
            idx,
            total,
            " + ".join(p.upper() for p in platforms),
            article.source,
            article.title,
        )
        article_temp_dir = temp_dir / article.slug
        try:
            # Bước 2: AI tóm tắt kịch bản
            notify(base_pct + int(span * 0.2), f"[{idx}/{total}] AI đang viết kịch bản viral...")
            script = summarizer.generate_script(article, style=script_style)

            # Bước 2.5: Nếu số ảnh < min_video_images (mặc định 3) -> tự tìm thêm ảnh minh họa trên mạng
            if crawler.auto_fill_images and len(article.image_paths) < crawler.min_video_images:
                notify(
                    base_pct + int(span * 0.35),
                    f"[{idx}/{total}] Thiếu ảnh ({len(article.image_paths)}/{crawler.min_video_images}) - đang tìm thêm ảnh theo nội dung...",
                )
                article.image_paths = crawler.supplement_images_online(
                    existing_paths=article.image_paths,
                    dest_dir=article_temp_dir / "images",
                    title=article.title,
                    content=article.content,
                    topic=script.topic,
                    search_keywords=script.image_keywords,
                )
            if not article.image_paths:
                raise RuntimeError("Không có hình ảnh nào (kể cả tìm bổ sung) để dựng video.")

            # Bước 3 & 4: Edge-TTS tạo audio/SRT + dựng video riêng cho từng nền tảng
            label_plats = " & ".join(p.capitalize() for p in platforms)
            notify(
                base_pct + int(span * 0.45),
                f"[{idx}/{total}] Đang tạo giọng đọc & dựng video ({label_plats})...",
            )
            variant_results = builder.build_video_variants(
                slug=article.slug,
                headline=script.headline,
                source=article.source,
                spoken_script=script.spoken_script,
                image_paths=article.image_paths,
                platforms=platforms,
                topic=script.topic,
            )

            platform_videos: dict[str, Path] = {}
            platform_captions: dict[str, tuple[str, list[str]]] = {}
            for plat, render_res in variant_results.items():
                plat_cap, plat_tags = _build_platform_caption_and_tags(
                    platform=plat,
                    caption=script.caption,
                    base_hashtags=script.hashtags,
                    source=article.source,
                    topic=script.topic,
                )
                plat_title = _build_platform_title(
                    platform=plat,
                    headline=script.headline,
                    source=article.source,
                )
                meta_path = save_video_metadata(
                    output_dir=output_dir,
                    slug=article.slug,
                    article_url=article.url,
                    source=article.source,
                    headline=script.headline,
                    caption=plat_cap,
                    hashtags=plat_tags,
                    video_path=render_res.video_path,
                    srt_path=render_res.srt_path,
                    platform=plat,
                    resolution=render_res.resolution,
                    title=plat_title,
                    topic=script.topic,
                    facebook_topics=script.facebook_topics,
                    pinned_comment=script.pinned_comment,
                )
                platform_videos[plat] = render_res.video_path
                platform_captions[plat] = (plat_cap, plat_tags)
                created_videos.append(render_res.video_path)
                logger.info(
                    "Đã lưu metadata [%s] -> %s", plat.upper(), meta_path.name
                )

                # Gửi video + gói Title/Caption/Topics/Comment về Telegram nếu bật
                if should_send_tg:
                    full_cap_str = f"{plat_cap}\n\n{' '.join(plat_tags)}".strip()
                    notifier.send_video_package(
                        video_path=render_res.video_path,
                        platform=plat,
                        title=plat_title,
                        full_caption=full_cap_str,
                        topic=script.topic,
                        facebook_topics=script.facebook_topics,
                        pinned_comment=script.pinned_comment,
                        article_url=article.url,
                        duration=render_res.duration,
                        resolution=render_res.resolution,
                    )

            primary_video = next(iter(platform_videos.values()))

            # Bước 5: Tự động đăng đúng video lên từng nền tảng (nếu bật auto_upload)
            notify(base_pct + int(span * 0.88), f"[{idx}/{total}] Kiểm tra đăng bài tự động...")
            upload_results = uploader.upload_all(
                video_path=primary_video,
                caption=script.caption,
                hashtags=script.hashtags,
                force_no_upload=force_no_upload,
                platform_videos=platform_videos,
                platform_captions=platform_captions,
            )
            for platform_name, res in upload_results.items():
                level = logging.INFO if res.success else logging.ERROR
                logger.log(
                    level,
                    "Kết quả đăng [%s]: success=%s | %s",
                    platform_name,
                    res.success,
                    res.message,
                )

            history_db.mark_processed(
                article=article,
                status="done",
                video_path=primary_video,
            )
            logger.info(
                "Hoàn tất bài báo (%d video): %s",
                len(platform_videos),
                ", ".join(p.name for p in platform_videos.values()),
            )
            notify(
                base_pct + span,
                f"[{idx}/{total}] Hoàn tất {len(platform_videos)} video ({label_plats})",
            )

        except Exception as exc:
            logger.exception("Lỗi khi xử lý bài '%s': %s", article.title, exc)
            notify(base_pct + span, f"[{idx}/{total}] Lỗi: {exc}")
        finally:
            if cleanup_temp and article_temp_dir.exists():
                try:
                    shutil.rmtree(article_temp_dir, ignore_errors=True)
                    logger.debug("Đã dọn thư mục tạm: %s", article_temp_dir)
                except Exception:
                    pass

    return created_videos


def run_pipeline(
    config: dict[str, Any],
    force_no_upload: bool = False,
    limit: int | None = None,
    script_style: str | None = None,
    target_platforms: list[str] | None = None,
    send_telegram: bool = False,
    progress_callback: Callable[[int, str], None] | None = None,
) -> list[Path]:
    """Thực thi một lượt tự động quét RSS từ Bước 1 đến Bước 5."""
    logger = logging.getLogger("pipeline")
    general_cfg = config.get("general", {})

    db_path = Path(general_cfg.get("db_path", "data/history.db"))
    videos_per_run = limit if limit is not None else int(general_cfg.get("videos_per_run", 1))

    logger.info("=" * 65)
    logger.info("BẮT ĐẦU PHIÊN QUÉT RSS & DỰNG VIDEO TỰ ĐỘNG (số lượng: %d)", videos_per_run)
    logger.info("=" * 65)
    if progress_callback:
        progress_callback(5, "Bước 1: Đang quét tin nóng từ các nguồn RSS...")

    history_db = HistoryDB(db_path)
    crawler = NewsCrawler(config, history_db)

    articles = crawler.fetch_new_articles(limit=videos_per_run)
    if not articles:
        logger.info("Kết thúc phiên: Không có bài báo mới cần xử lý.")
        if progress_callback:
            progress_callback(100, "Không tìm thấy bài báo mới nào chưa xử lý.")
        return []

    created = process_articles(
        config=config,
        articles=articles,
        history_db=history_db,
        force_no_upload=force_no_upload,
        script_style=script_style,
        target_platforms=target_platforms,
        send_telegram=send_telegram,
        progress_callback=progress_callback,
    )
    logger.info("KẾT THÚC PHIÊN LÀM VIỆC. Đã tạo %d video.", len(created))
    return created


def run_url_pipeline(
    config: dict[str, Any],
    urls: list[str],
    force_no_upload: bool = False,
    ignore_history: bool = True,
    script_style: str | None = "viral",
    target_platforms: list[str] | None = None,
    send_telegram: bool = False,
    progress_callback: Callable[[int, str], None] | None = None,
) -> list[Path]:
    """Tạo video hot trực tiếp từ 1 hoặc nhiều link bài báo do người dùng cung cấp."""
    logger = logging.getLogger("pipeline")
    general_cfg = config.get("general", {})
    db_path = Path(general_cfg.get("db_path", "data/history.db"))

    clean_urls = [u.strip() for u in urls if u.strip()]
    if not clean_urls:
        raise ValueError("Chưa nhập đường link bài báo nào.")

    logger.info("=" * 65)
    logger.info("BẮT ĐẦU TẠO VIDEO HOT TỪ %d LINK BÀI BÁO", len(clean_urls))
    logger.info("=" * 65)

    history_db = HistoryDB(db_path)
    crawler = NewsCrawler(config, history_db)

    articles: list[Article] = []
    for idx, url in enumerate(clean_urls, start=1):
        if progress_callback:
            progress_callback(
                int((idx / (len(clean_urls) + 1)) * 20),
                f"Đang đọc nội dung & tải ảnh từ link {idx}/{len(clean_urls)}...",
            )
        try:
            art = crawler.fetch_article_from_url(url, ignore_history=ignore_history)
            articles.append(art)
        except Exception as exc:
            logger.error("Bỏ qua link '%s': %s", url, exc)

    if not articles:
        if progress_callback:
            progress_callback(100, "Không trích xuất được bài báo hợp lệ nào từ link đã nhập.")
        return []

    created = process_articles(
        config=config,
        articles=articles,
        history_db=history_db,
        force_no_upload=force_no_upload,
        script_style=script_style,
        target_platforms=target_platforms,
        send_telegram=send_telegram,
        progress_callback=progress_callback,
    )
    logger.info("HOÀN TẤT TẠO VIDEO TỪ LINK. Tổng số video: %d", len(created))
    return created


def _derive_headline_from_content(content: str, max_words: int = 12) -> str:
    """Rút gọn câu/dòng đầu tiên của nội dung thành tiêu đề hiển thị trên video."""
    first_line = next(
        (ln.strip() for ln in content.splitlines() if ln.strip()),
        content.strip(),
    )
    first_sentence = re.split(r"[.!?\n]", first_line, maxsplit=1)[0].strip()
    words = first_sentence.split()
    if not words:
        return "Tin tức mới nhất"
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]).rstrip(",;:") + "..."


def _sanitize_custom_spoken_text(text: str) -> str:
    """Làm sạch nhẹ ký tự markdown/khoảng trắng thừa nhưng giữ nguyên lời đọc."""
    cleaned = re.sub(r"[*_#`~>|]", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def run_custom_content_pipeline(
    config: dict[str, Any],
    content: str,
    image_urls: list[str],
    title: str = "",
    source: str = "Bản Tin",
    use_ai: bool = False,
    force_no_upload: bool = True,
    script_style: str | None = "viral",
    target_platforms: list[str] | None = None,
    append_outro: bool = True,
    outro_video_path: str = "data/video_ended.mp4",
    progress_callback: Callable[[int, str], None] | None = None,
) -> list[Path]:
    """
    Tạo video trực tiếp từ nội dung văn bản và danh sách link ảnh do người dùng truyền vào.
    Mặc định ghép video kết (data/video_ended.mp4) vào cuối mỗi video xuất ra.
    """
    logger = logging.getLogger("pipeline")
    clean_content = str(content or "").strip()
    if not clean_content:
        raise ValueError("Vui lòng nhập nội dung / kịch bản video.")

    clean_images = [str(u).strip() for u in (image_urls or []) if str(u).strip()]
    if not clean_images:
        raise ValueError("Vui lòng nhập ít nhất 1 link ảnh.")

    run_cfg = copy.deepcopy(config)
    general_cfg = run_cfg.get("general", {})
    video_cfg = run_cfg.setdefault("video", {})

    # Đảm bảo ghép đuôi video kết (data/video_ended.mp4) khi bật append_outro
    if append_outro:
        configured_outro = str(outro_video_path or video_cfg.get("outro_video_path") or "data/video_ended.mp4").strip()
        if not Path(configured_outro).is_file() and Path("data/video_ended.mp4").is_file():
            configured_outro = "data/video_ended.mp4"
        video_cfg["outro_enabled"] = True
        video_cfg["outro_video_path"] = configured_outro
    else:
        video_cfg["outro_enabled"] = False

    output_dir = Path(general_cfg.get("output_dir", "output"))
    temp_dir = Path(general_cfg.get("temp_dir", "temp"))
    db_path = Path(general_cfg.get("db_path", "data/history.db"))
    cleanup_temp = bool(general_cfg.get("cleanup_temp", True))
    output_dir.mkdir(parents=True, exist_ok=True)

    raw_platforms = target_platforms or video_cfg.get(
        "export_platforms", ["tiktok", "facebook"]
    )
    platforms = [
        str(p).lower().strip()
        for p in raw_platforms
        if str(p).lower().strip() in ("tiktok", "facebook")
    ]
    platforms = list(dict.fromkeys(platforms)) or ["tiktok", "facebook"]

    def notify(pct: int, msg: str) -> None:
        if progress_callback:
            try:
                progress_callback(pct, msg)
            except Exception:
                pass

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    digest = hashlib.md5(
        f"{clean_content[:200]}|{','.join(clean_images[:3])}|{ts}".encode("utf-8")
    ).hexdigest()[:10]
    slug = f"custom_{ts}_{digest}"
    clean_source = str(source or "").strip() or "Bản Tin"
    clean_title = str(title or "").strip() or _derive_headline_from_content(clean_content)

    logger.info("=" * 65)
    logger.info(
        "BẮT ĐẦU TẠO VIDEO TỪ NỘI DUNG & %d ẢNH (%s | outro=%s)",
        len(clean_images),
        " + ".join(p.upper() for p in platforms),
        video_cfg.get("outro_video_path") if append_outro else "OFF",
    )
    logger.info("=" * 65)

    history_db = HistoryDB(db_path)
    crawler = NewsCrawler(run_cfg, history_db)
    article_temp_dir = temp_dir / slug
    img_dir = article_temp_dir / "images"

    created_videos: list[Path] = []
    try:
        notify(12, f"Đang tải & kiểm tra {len(clean_images)} ảnh truyền vào...")
        downloaded_imgs = crawler.download_custom_images(clean_images, img_dir)
        if not downloaded_imgs:
            raise RuntimeError(
                "Không tải được ảnh hợp lệ nào từ danh sách link ảnh đã nhập."
            )

        article = Article(
            url=f"custom://{slug}",
            source=clean_source,
            title=clean_title,
            summary=clean_content[:240],
            content=clean_content,
            published_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
            slug=slug,
            image_paths=downloaded_imgs,
        )

        if use_ai:
            notify(28, "AI đang biên tập lại kịch bản & tạo SEO metadata...")
            summarizer = NewsSummarizer(run_cfg)
            script = summarizer.generate_script(article, style=script_style)
            headline = str(title or "").strip() or script.headline
            spoken_script = script.spoken_script
            base_caption = script.caption
            base_hashtags = script.hashtags
            topic = script.topic
            fb_topics = script.facebook_topics
            pinned_comment = script.pinned_comment
            ai_img_keywords = script.image_keywords
        else:
            notify(28, "Đang chuẩn bị kịch bản nguyên văn để đọc...")
            headline = clean_title
            spoken_script = _sanitize_custom_spoken_text(clean_content)
            if len(spoken_script) < 5:
                raise ValueError("Nội dung lời đọc quá ngắn.")
            first_para = clean_content.splitlines()[0].strip()
            base_caption = first_para if len(first_para) <= 220 else first_para[:217] + "..."
            base_hashtags = list(
                run_cfg.get("upload", {}).get(
                    "default_hashtags", ["#tintuc", "#thoisu", "#tin24h"]
                )
            )
            topic = "Tin tức & Thời sự"
            fb_topics = [topic]
            pinned_comment = "Bạn nghĩ sao về thông tin này? Hãy để lại bình luận nhé!"
            ai_img_keywords = []

        # Nếu ảnh truyền vào < 3 ảnh -> tự tìm bổ sung theo nội dung
        if crawler.auto_fill_images and len(downloaded_imgs) < crawler.min_video_images:
            notify(
                38,
                f"Đang tìm thêm ảnh minh họa trên mạng cho đủ {crawler.min_video_images} ảnh...",
            )
            downloaded_imgs = crawler.supplement_images_online(
                existing_paths=downloaded_imgs,
                dest_dir=img_dir,
                title=headline,
                content=clean_content,
                topic=topic,
                search_keywords=ai_img_keywords,
            )

        label_plats = " & ".join(p.capitalize() for p in platforms)
        outro_note = " + ghép outro bản quyền" if append_outro else ""
        notify(
            48,
            f"Đang tạo giọng đọc & dựng video ({label_plats}){outro_note}...",
        )

        builder = TTSAndVideoBuilder(run_cfg)
        variant_results = builder.build_video_variants(
            slug=slug,
            headline=headline,
            source=clean_source,
            spoken_script=spoken_script,
            image_paths=downloaded_imgs,
            platforms=platforms,
            topic=topic,
        )

        platform_videos: dict[str, Path] = {}
        platform_captions: dict[str, tuple[str, list[str]]] = {}
        for plat, render_res in variant_results.items():
            plat_cap, plat_tags = _build_platform_caption_and_tags(
                platform=plat,
                caption=base_caption,
                base_hashtags=base_hashtags,
                source=clean_source,
                topic=topic,
            )
            plat_title = _build_platform_title(
                platform=plat,
                headline=headline,
                source=clean_source,
            )
            meta_path = save_video_metadata(
                output_dir=output_dir,
                slug=slug,
                article_url=article.url,
                source=clean_source,
                headline=headline,
                caption=plat_cap,
                hashtags=plat_tags,
                video_path=render_res.video_path,
                srt_path=render_res.srt_path,
                platform=plat,
                resolution=render_res.resolution,
                title=plat_title,
                topic=topic,
                facebook_topics=fb_topics,
                pinned_comment=pinned_comment,
            )
            platform_videos[plat] = render_res.video_path
            platform_captions[plat] = (plat_cap, plat_tags)
            created_videos.append(render_res.video_path)
            logger.info("Đã lưu metadata [%s] -> %s", plat.upper(), meta_path.name)

        primary_video = next(iter(platform_videos.values()))

        notify(90, "Kiểm tra đăng bài tự động...")
        uploader = VideoUploader(run_cfg)
        upload_results = uploader.upload_all(
            video_path=primary_video,
            caption=base_caption,
            hashtags=base_hashtags,
            force_no_upload=force_no_upload,
            platform_videos=platform_videos,
            platform_captions=platform_captions,
        )
        for platform_name, res in upload_results.items():
            level = logging.INFO if res.success else logging.ERROR
            logger.log(
                level,
                "Kết quả đăng [%s]: success=%s | %s",
                platform_name,
                res.success,
                res.message,
            )

        history_db.mark_processed(
            article=article,
            status="done",
            video_path=primary_video,
        )
        logger.info(
            "HOÀN TẤT VIDEO TỪ NỘI DUNG & ẢNH (%d video): %s",
            len(platform_videos),
            ", ".join(p.name for p in platform_videos.values()),
        )
        notify(100, f"Hoàn tất {len(platform_videos)} video ({label_plats}){outro_note}!")
        return created_videos
    finally:
        if cleanup_temp and article_temp_dir.exists():
            try:
                shutil.rmtree(article_temp_dir, ignore_errors=True)
            except Exception:
                pass


def start_scheduler(
    config: dict[str, Any],
    force_no_upload: bool = False,
    send_telegram: bool = False,
) -> None:
    """Khởi chạy bộ hẹn giờ APScheduler theo các khung giờ trong config.json."""
    logger = logging.getLogger("scheduler")
    tz_name = config.get("general", {}).get("timezone", "Asia/Ho_Chi_Minh")
    tz = ZoneInfo(tz_name)

    schedule_times: list[str] = config.get("schedule", {}).get(
        "schedule_times", ["07:00", "11:00", "14:00", "21:00"]
    )
    if not schedule_times:
        raise ValueError("Danh sách schedule.schedule_times trong config.json đang rỗng.")

    scheduler = BlockingScheduler(timezone=tz)

    for time_str in schedule_times:
        parts = time_str.strip().split(":")
        if len(parts) != 2:
            logger.warning("Bỏ qua khung giờ không hợp lệ (cần HH:MM): %s", time_str)
            continue
        hour, minute = int(parts[0]), int(parts[1])
        trigger = CronTrigger(hour=hour, minute=minute, timezone=tz)
        scheduler.add_job(
            run_pipeline,
            trigger=trigger,
            kwargs={
                "config": config,
                "force_no_upload": force_no_upload,
                "send_telegram": send_telegram,
            },
            id=f"news_video_{hour:02d}_{minute:02d}",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
        )
        logger.info("Đã đăng ký lịch chạy hàng ngày lúc %02d:%02d (%s)", hour, minute, tz_name)

    logger.info(
        "Bộ hẹn giờ đang chạy nền... Nhấn Ctrl+C để dừng chương trình."
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Đã nhận tín hiệu dừng. Tắt bộ hẹn giờ an toàn.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Tool tự động tổng hợp tin tức, dựng video dọc 9:16 và đăng bài theo lịch."
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Đường dẫn tới file cấu hình JSON (mặc định: config.json).",
    )
    parser.add_argument(
        "--now",
        action="store_true",
        help="Chạy ngay lập tức 1 lượt thay vì chờ tới khung giờ hẹn.",
    )
    parser.add_argument(
        "--no-upload",
        action="store_true",
        help="Ghi đè auto_upload=false cho phiên chạy hiện tại (chỉ xuất video ra output/).",
    )
    parser.add_argument(
        "--url",
        nargs="+",
        help="Tạo video trực tiếp từ 1 hoặc nhiều đường link bài báo.",
    )
    parser.add_argument(
        "--content",
        default=None,
        help="Nội dung văn bản / kịch bản truyền trực tiếp để tạo video.",
    )
    parser.add_argument(
        "--images",
        nargs="+",
        default=None,
        help="Danh sách link ảnh (hoặc đường dẫn file ảnh) dùng kèm --content.",
    )
    parser.add_argument(
        "--title",
        default="",
        help="Tiêu đề hiển thị trên video khi dùng --content.",
    )
    parser.add_argument(
        "--source",
        default="Bản Tin",
        help="Nhãn nguồn hiển thị trên video khi dùng --content.",
    )
    parser.add_argument(
        "--use-ai",
        action="store_true",
        help="Dùng AI biên tập lại kịch bản & tạo SEO metadata khi dùng --content.",
    )
    parser.add_argument(
        "--no-outro",
        action="store_true",
        help="Tắt ghép đuôi video kết data/video_ended.mp4 khi dùng --content.",
    )
    parser.add_argument(
        "--style",
        choices=["viral", "news", "story"],
        default=None,
        help="Phong cách kịch bản: viral (giật tít hot), news (thời sự), story (kể chuyện).",
    )
    parser.add_argument(
        "--platforms",
        nargs="+",
        choices=["tiktok", "facebook"],
        default=None,
        help="Nền tảng cần xuất video riêng (mặc định: cả tiktok và facebook).",
    )
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="Tự động gửi video và caption/chủ đề/bình luận ghim về Telegram sau khi dựng.",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    config = load_config(args.config)
    setup_logging(config.get("general", {}).get("log_dir", "logs"))

    if args.content:
        run_custom_content_pipeline(
            config,
            content=args.content,
            image_urls=args.images or [],
            title=args.title,
            source=args.source,
            use_ai=args.use_ai,
            force_no_upload=args.no_upload,
            script_style=args.style or "viral",
            target_platforms=args.platforms,
            append_outro=not args.no_outro,
        )
    elif args.url:
        run_url_pipeline(
            config,
            urls=args.url,
            force_no_upload=args.no_upload,
            script_style=args.style or "viral",
            target_platforms=args.platforms,
            send_telegram=args.telegram,
        )
    elif args.now:
        run_pipeline(
            config,
            force_no_upload=args.no_upload,
            script_style=args.style,
            target_platforms=args.platforms,
            send_telegram=args.telegram,
        )
    else:
        start_scheduler(
            config,
            force_no_upload=args.no_upload,
            send_telegram=args.telegram,
        )


if __name__ == "__main__":
    main()
