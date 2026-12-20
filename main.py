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
import json
import logging
import shutil
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from crawler import Article, HistoryDB, NewsCrawler
from summarizer import NewsSummarizer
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
    return json.loads(path.read_text(encoding="utf-8"))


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
) -> Path:
    """Lưu file JSON metadata đi kèm video để người dùng dễ copy caption/hashtag nếu tự đăng."""
    meta_path = output_dir / f"{slug}_meta.json"
    meta = {
        "source": source,
        "article_url": article_url,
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
    progress_callback: Callable[[int, str], None] | None = None,
) -> list[Path]:
    """Chạy Bước 2 -> Bước 5 cho danh sách bài báo đã thu thập và trả về danh sách file video."""
    logger = logging.getLogger("pipeline")
    general_cfg = config.get("general", {})

    output_dir = Path(general_cfg.get("output_dir", "output"))
    temp_dir = Path(general_cfg.get("temp_dir", "temp"))
    cleanup_temp = bool(general_cfg.get("cleanup_temp", True))

    summarizer = NewsSummarizer(config)
    builder = TTSAndVideoBuilder(config)
    uploader = VideoUploader(config)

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
            "--- Đang xử lý bài %d/%d: [%s] %s ---",
            idx,
            total,
            article.source,
            article.title,
        )
        article_temp_dir = temp_dir / article.slug
        try:
            # Bước 2: AI tóm tắt kịch bản
            notify(base_pct + int(span * 0.2), f"[{idx}/{total}] AI đang viết kịch bản viral...")
            script = summarizer.generate_script(article, style=script_style)

            # Bước 3 & 4: Edge-TTS tạo audio/SRT + MoviePy dựng video 9:16
            notify(base_pct + int(span * 0.45), f"[{idx}/{total}] Đang tạo giọng đọc & dựng video 9:16...")
            render_res = builder.build_video(
                slug=article.slug,
                headline=script.headline,
                source=article.source,
                spoken_script=script.spoken_script,
                image_paths=article.image_paths,
            )

            meta_path = save_video_metadata(
                output_dir=output_dir,
                slug=article.slug,
                article_url=article.url,
                source=article.source,
                headline=script.headline,
                caption=script.caption,
                hashtags=script.hashtags,
                video_path=render_res.video_path,
                srt_path=render_res.srt_path,
            )
            logger.info("Đã lưu metadata caption/hashtag -> %s", meta_path.name)

            # Bước 5: Tự động đăng bài (nếu bật auto_upload)
            notify(base_pct + int(span * 0.85), f"[{idx}/{total}] Kiểm tra đăng bài tự động...")
            upload_results = uploader.upload_all(
                video_path=render_res.video_path,
                caption=script.caption,
                hashtags=script.hashtags,
                force_no_upload=force_no_upload,
            )
            for platform, res in upload_results.items():
                level = logging.INFO if res.success else logging.ERROR
                logger.log(
                    level,
                    "Kết quả đăng [%s]: success=%s | %s",
                    platform,
                    res.success,
                    res.message,
                )

            history_db.mark_processed(
                article=article,
                status="done",
                video_path=render_res.video_path,
            )
            created_videos.append(render_res.video_path)
            logger.info("Hoàn tất bài báo: %s", render_res.video_path)
            notify(base_pct + span, f"[{idx}/{total}] Hoàn tất: {render_res.video_path.name}")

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
        progress_callback=progress_callback,
    )
    logger.info("HOÀN TẤT TẠO VIDEO TỪ LINK. Tổng số video: %d", len(created))
    return created


def start_scheduler(config: dict[str, Any], force_no_upload: bool = False) -> None:
    """Khởi chạy bộ hẹn giờ APScheduler theo các khung giờ trong config.json."""
    logger = logging.getLogger("scheduler")
    tz_name = config.get("general", {}).get("timezone", "Asia/Ho_Chi_Minh")
    tz = ZoneInfo(tz_name)

    schedule_times: list[str] = config.get("schedule", {}).get(
        "schedule_times", ["07:30", "12:00", "19:30"]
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
            kwargs={"config": config, "force_no_upload": force_no_upload},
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
        "--style",
        choices=["viral", "news", "story"],
        default=None,
        help="Phong cách kịch bản: viral (giật tít hot), news (thời sự), story (kể chuyện).",
    )
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    args = parse_args()
    config = load_config(args.config)
    setup_logging(config.get("general", {}).get("log_dir", "logs"))

    if args.url:
        run_url_pipeline(
            config,
            urls=args.url,
            force_no_upload=args.no_upload,
            script_style=args.style or "viral",
        )
    elif args.now:
        run_pipeline(
            config,
            force_no_upload=args.no_upload,
            script_style=args.style,
        )
    else:
        start_scheduler(config, force_no_upload=args.no_upload)


if __name__ == "__main__":
    main()
