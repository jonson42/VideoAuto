"""
gui_app.py - Giao diện Desktop hiện đại cho công cụ tự động tổng hợp tin tức
và dựng video ngắn 9:16 (TikTok / Facebook Reels).

Tính năng chính:
  1. Dán 1 hoặc nhiều link bài báo để tạo video hot ngay theo phong cách Viral/News/Story.
  2. Tự động quét RSS báo Việt Nam & dựng video ngay hoặc bật lịch chạy tự động hàng ngày.
  3. Quản lý danh sách video đã tạo, mở xem video, copy caption + hashtag chỉ bằng 1 click.
  4. Chỉnh sửa & lưu trực tiếp cấu hình API Key, giọng đọc, khung giờ, nguồn RSS ngay trên app.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from main import load_config, run_pipeline, run_url_pipeline, setup_logging

CONFIG_FILE = Path("config.json")

# Bảng màu Dark Slate hiện đại
COLORS = {
    "bg": "#0F172A",
    "panel": "#1E293B",
    "panel_alt": "#162033",
    "input_bg": "#0B1220",
    "border": "#334155",
    "fg": "#F8FAFC",
    "muted": "#94A3B8",
    "accent": "#3B82F6",
    "accent_hover": "#2563EB",
    "danger": "#EF4444",
    "success": "#10B981",
    "warning": "#F59E0B",
    "hot": "#F43F5E",
}

STYLE_OPTIONS = [
    ("Tin nóng Viral / Giật tít (Hot TikTok)", "viral"),
    ("Bản tin Thời sự 24H (Chuyên nghiệp)", "news"),
    ("Kể chuyện cuốn hút (Gần gũi)", "story"),
]

VOICE_OPTIONS = [
    "vi-VN-HoaiMyNeural",
    "vi-VN-NamMinhNeural",
]


class QueueLogHandler(logging.Handler):
    """Đẩy log Python sang hàng đợi an toàn cho luồng giao diện Tkinter."""

    def __init__(self, log_queue: queue.Queue[tuple[str, str]]) -> None:
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.log_queue.put((record.levelname, msg))
        except Exception:
            pass


class NewsVideoStudioApp:
    """Ứng dụng Desktop quản lý toàn bộ luồng tạo video tin tức tự động."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Auto News Video Studio 9:16 - TikTok / Reels")
        self.root.geometry("1080x760")
        self.root.minsize(960, 680)
        self.root.configure(bg=COLORS["bg"])

        load_dotenv()
        self.config: dict[str, Any] = load_config(CONFIG_FILE)
        setup_logging(self.config.get("general", {}).get("log_dir", "logs"))

        self.log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._attach_gui_logger()

        self.is_running = False
        self.scheduler: BackgroundScheduler | None = None
        self.scheduler_active = False

        self._setup_ttk_theme()
        self._build_header()
        self._build_tabs()
        self._load_settings_into_ui()
        self._refresh_output_list()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_log_queue)

    def _attach_gui_logger(self) -> None:
        handler = QueueLogHandler(self.log_queue)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s | %(levelname)-7s | %(message)s",
                datefmt="%H:%M:%S",
            )
        )
        logging.getLogger().addHandler(handler)

    def _setup_ttk_theme(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=COLORS["bg"], foreground=COLORS["fg"], font=("Segoe UI", 10))
        style.configure("TFrame", background=COLORS["bg"])
        style.configure("Card.TFrame", background=COLORS["panel"])
        style.configure("TLabel", background=COLORS["bg"], foreground=COLORS["fg"])
        style.configure("Card.TLabel", background=COLORS["panel"], foreground=COLORS["fg"])
        style.configure("Muted.TLabel", background=COLORS["panel"], foreground=COLORS["muted"], font=("Segoe UI", 9))
        style.configure("CardTitle.TLabel", background=COLORS["panel"], foreground=COLORS["fg"], font=("Segoe UI", 11, "bold"))

        style.configure("TNotebook", background=COLORS["bg"], borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=COLORS["panel"],
            foreground=COLORS["muted"],
            padding=(16, 8),
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["accent"])],
            foreground=[("selected", "#FFFFFF")],
        )

        style.configure(
            "TCombobox",
            fieldbackground=COLORS["input_bg"],
            background=COLORS["panel"],
            foreground=COLORS["fg"],
            arrowcolor=COLORS["fg"],
        )
        style.map("TCombobox", fieldbackground=[("readonly", COLORS["input_bg"])])

        style.configure(
            "TCheckbutton",
            background=COLORS["panel"],
            foreground=COLORS["fg"],
        )
        style.map("TCheckbutton", background=[("active", COLORS["panel"])])

        style.configure(
            "Treeview",
            background=COLORS["input_bg"],
            foreground=COLORS["fg"],
            fieldbackground=COLORS["input_bg"],
            rowheight=28,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=COLORS["panel"],
            foreground=COLORS["fg"],
            font=("Segoe UI", 10, "bold"),
        )
        style.map("Treeview", background=[("selected", COLORS["accent"])])

        style.configure(
            "Green.Horizontal.TProgressbar",
            troughcolor=COLORS["input_bg"],
            background=COLORS["success"],
            thickness=10,
        )

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        command,
        bg: str = COLORS["accent"],
        fg: str = "#FFFFFF",
        font: tuple[str, int, str] = ("Segoe UI", 10, "bold"),
        padx: int = 14,
        pady: int = 8,
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=COLORS["accent_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            cursor="hand2",
            font=font,
            padx=padx,
            pady=pady,
        )
        return btn

    # =========================================================================
    # HEADER & NOTEBOOK TABS
    # =========================================================================

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=COLORS["panel"], height=64)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        left = tk.Frame(header, bg=COLORS["panel"])
        left.pack(side="left", padx=18, pady=10)
        tk.Label(
            left,
            text="AUTO NEWS VIDEO STUDIO 9:16",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 14, "bold"),
        ).pack(anchor="w")
        tk.Label(
            left,
            text="Tự động quét tin nóng RSS hoặc dán Link bài báo -> Tạo video viral TikTok / Reels",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
        ).pack(anchor="w")

        right = tk.Frame(header, bg=COLORS["panel"])
        right.pack(side="right", padx=18)
        self.scheduler_badge = tk.Label(
            right,
            text="  LỊCH TỰ ĐỘNG: ĐANG TẮT  ",
            bg="#334155",
            fg="#E2E8F0",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=5,
        )
        self.scheduler_badge.pack(side="right")

    def _build_tabs(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=12)

        self.tab_main = ttk.Frame(self.notebook)
        self.tab_output = ttk.Frame(self.notebook)
        self.tab_settings = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_main, text="  Tạo Video (Link / Tự Quét)  ")
        self.notebook.add(self.tab_output, text="  Video Đã Tạo (Output)  ")
        self.notebook.add(self.tab_settings, text="  Cài Đặt Nhanh  ")

        self._build_main_tab()
        self._build_output_tab()
        self._build_settings_tab()

    # =========================================================================
    # TAB 1: TẠO VIDEO (DÁN LINK HOẶC TỰ QUÉT RSS)
    # =========================================================================

    def _build_main_tab(self) -> None:
        top_row = tk.Frame(self.tab_main, bg=COLORS["bg"])
        top_row.pack(fill="x", pady=(4, 10))
        top_row.columnconfigure(0, weight=3)
        top_row.columnconfigure(1, weight=2)

        # --- CARD TRÁI: TẠO VIDEO HOT TỪ LINK ---
        url_card = tk.Frame(
            top_row,
            bg=COLORS["panel"],
            highlightbackground=COLORS["border"],
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        url_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        title_row = tk.Frame(url_card, bg=COLORS["panel"])
        title_row.pack(fill="x")
        tk.Label(
            title_row,
            text="1. Tạo Video Hot Từ Link Bài Báo",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 11, "bold"),
        ).pack(side="left")

        btn_clear = self._make_button(
            title_row, "Xóa", self._clear_url_box, bg="#334155", padx=8, pady=3, font=("Segoe UI", 9, "bold")
        )
        btn_clear.pack(side="right", padx=(6, 0))
        btn_paste = self._make_button(
            title_row, "Dán Link", self._paste_clipboard_url, bg="#475569", padx=8, pady=3, font=("Segoe UI", 9, "bold")
        )
        btn_paste.pack(side="right")

        tk.Label(
            url_card,
            text="Dán 1 hoặc nhiều link (mỗi dòng 1 link: VnExpress, Tuổi Trẻ, Dân Trí, Kenh14, CafeF...):",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(4, 6))

        self.url_text = tk.Text(
            url_card,
            height=4,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 10),
            padx=8,
            pady=6,
            highlightbackground=COLORS["border"],
            highlightthickness=1,
        )
        self.url_text.pack(fill="x", pady=(0, 8))

        url_opts = tk.Frame(url_card, bg=COLORS["panel"])
        url_opts.pack(fill="x", pady=(0, 8))

        tk.Label(url_opts, text="Phong cách:", bg=COLORS["panel"], fg=COLORS["fg"]).pack(side="left")
        self.style_var = tk.StringVar(value=STYLE_OPTIONS[0][0])
        self.style_combo = ttk.Combobox(
            url_opts,
            textvariable=self.style_var,
            values=[label for label, _ in STYLE_OPTIONS],
            state="readonly",
            width=33,
        )
        self.style_combo.pack(side="left", padx=(6, 12))

        self.ignore_history_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            url_opts,
            text="Làm lại nếu đã có",
            variable=self.ignore_history_var,
        ).pack(side="left")

        self.btn_run_url = self._make_button(
            url_card,
            "TẠO VIDEO HOT TỪ LINK NÀY",
            self._on_run_from_urls,
            bg=COLORS["hot"],
            pady=9,
        )
        self.btn_run_url.pack(fill="x")

        # --- CARD PHẢI: TỰ ĐỘNG QUÉT RSS & HẸN GIỜ ---
        rss_card = tk.Frame(
            top_row,
            bg=COLORS["panel"],
            highlightbackground=COLORS["border"],
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        rss_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        tk.Label(
            rss_card,
            text="2. Tự Động Quét Tin Nóng (RSS)",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w")

        tk.Label(
            rss_card,
            text="Tự tìm bài nổi bật mới nhất chưa từng làm từ danh sách báo RSS.",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Segoe UI", 9),
            wraplength=360,
            justify="left",
        ).pack(anchor="w", pady=(4, 10))

        rss_opts = tk.Frame(rss_card, bg=COLORS["panel"])
        rss_opts.pack(fill="x", pady=(0, 8))

        tk.Label(rss_opts, text="Số video/lượt:", bg=COLORS["panel"], fg=COLORS["fg"]).pack(side="left")
        self.count_var = tk.IntVar(value=int(self.config.get("general", {}).get("videos_per_run", 1)))
        self.count_spin = tk.Spinbox(
            rss_opts,
            from_=1,
            to=5,
            width=4,
            textvariable=self.count_var,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            buttonbackground=COLORS["panel"],
            relief="flat",
            font=("Segoe UI", 10, "bold"),
        )
        self.count_spin.pack(side="left", padx=(6, 14))

        self.quick_upload_var = tk.BooleanVar(
            value=bool(self.config.get("upload", {}).get("auto_upload", False))
        )
        ttk.Checkbutton(
            rss_opts,
            text="Tự đăng TikTok/FB",
            variable=self.quick_upload_var,
        ).pack(side="left")

        self.btn_run_rss = self._make_button(
            rss_card,
            "QUÉT RSS & TẠO VIDEO NGAY",
            self._on_run_rss_now,
            bg=COLORS["accent"],
            pady=9,
        )
        self.btn_run_rss.pack(fill="x", pady=(2, 8))

        self.btn_toggle_sched = self._make_button(
            rss_card,
            "BẬT LỊCH CHẠY TỰ ĐỘNG HÀNG NGÀY",
            self._on_toggle_scheduler,
            bg=COLORS["success"],
            pady=8,
        )
        self.btn_toggle_sched.pack(fill="x")

        # --- THANH TIẾN TRÌNH & TRẠNG THÁI ---
        prog_frame = tk.Frame(self.tab_main, bg=COLORS["panel"], padx=14, pady=10)
        prog_frame.pack(fill="x", pady=(0, 10))

        status_row = tk.Frame(prog_frame, bg=COLORS["panel"])
        status_row.pack(fill="x", pady=(0, 6))

        self.status_label = tk.Label(
            status_row,
            text="Sẵn sàng. Hãy dán link bài báo hoặc bấm Quét RSS để bắt đầu!",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 10, "bold"),
        )
        self.status_label.pack(side="left")

        self.pct_label = tk.Label(
            status_row,
            text="0%",
            bg=COLORS["panel"],
            fg=COLORS["success"],
            font=("Segoe UI", 10, "bold"),
        )
        self.pct_label.pack(side="right")

        self.progress = ttk.Progressbar(
            prog_frame,
            style="Green.Horizontal.TProgressbar",
            mode="determinate",
            maximum=100,
        )
        self.progress.pack(fill="x")

        # --- NHẬT KÝ HOẠT ĐỘNG (LIVE LOG) ---
        log_frame = tk.Frame(self.tab_main, bg=COLORS["panel"], padx=12, pady=10)
        log_frame.pack(fill="both", expand=True)

        log_header = tk.Frame(log_frame, bg=COLORS["panel"])
        log_header.pack(fill="x", pady=(0, 6))
        tk.Label(
            log_header,
            text="Nhật ký xử lý trực tiếp",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")
        self._make_button(
            log_header,
            "Xóa log",
            self._clear_logs,
            bg="#334155",
            padx=8,
            pady=2,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_frame,
            bg=COLORS["input_bg"],
            fg="#E2E8F0",
            font=("Consolas", 9),
            relief="flat",
            state="disabled",
            wrap="word",
        )
        self.log_box.pack(fill="both", expand=True)
        self.log_box.tag_config("INFO", foreground="#CBD5E1")
        self.log_box.tag_config("WARNING", foreground="#FBBF24")
        self.log_box.tag_config("ERROR", foreground="#F87171")
        self.log_box.tag_config("SUCCESS", foreground="#34D399")

    # =========================================================================
    # TAB 2: DANH SÁCH VIDEO ĐÃ TẠO (OUTPUT)
    # =========================================================================

    def _build_output_tab(self) -> None:
        toolbar = tk.Frame(self.tab_output, bg=COLORS["bg"])
        toolbar.pack(fill="x", pady=(6, 8))

        self._make_button(toolbar, "Mở xem Video", self._open_selected_video, bg=COLORS["accent"]).pack(side="left", padx=(0, 8))
        self._make_button(toolbar, "Copy Caption + Hashtag", self._copy_selected_caption, bg=COLORS["success"]).pack(side="left", padx=(0, 8))
        self._make_button(toolbar, "Mở thư mục Output", self._open_output_dir, bg="#475569").pack(side="left", padx=(0, 8))
        self._make_button(toolbar, "Làm mới", self._refresh_output_list, bg="#334155").pack(side="right")

        columns = ("filename", "headline", "created", "size")
        self.video_tree = ttk.Treeview(self.tab_output, columns=columns, show="headings", height=12)
        self.video_tree.heading("filename", text="Tên file MP4")
        self.video_tree.heading("headline", text="Tiêu đề bài tin")
        self.video_tree.heading("created", text="Thời gian tạo")
        self.video_tree.heading("size", text="Dung lượng")

        self.video_tree.column("filename", width=230, anchor="w")
        self.video_tree.column("headline", width=460, anchor="w")
        self.video_tree.column("created", width=150, anchor="center")
        self.video_tree.column("size", width=100, anchor="e")
        self.video_tree.pack(fill="both", expand=True, pady=(0, 10))
        self.video_tree.bind("<<TreeviewSelect>>", self._on_select_video)
        self.video_tree.bind("<Double-1>", lambda _e: self._open_selected_video())

        meta_card = tk.Frame(self.tab_output, bg=COLORS["panel"], padx=12, pady=10)
        meta_card.pack(fill="x")
        tk.Label(
            meta_card,
            text="Caption & Hashtag gợi ý (chọn 1 video ở trên để xem / copy đăng bài):",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 6))

        self.caption_preview = tk.Text(
            meta_card,
            height=5,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            font=("Segoe UI", 10),
            relief="flat",
            padx=8,
            pady=6,
            wrap="word",
        )
        self.caption_preview.pack(fill="x")

    # =========================================================================
    # TAB 3: CÀI ĐẶT NHANH (LƯU THẲNG VÀO CONFIG.JSON)
    # =========================================================================

    def _build_settings_tab(self) -> None:
        container = tk.Frame(self.tab_settings, bg=COLORS["bg"])
        container.pack(fill="both", expand=True, pady=6)
        container.columnconfigure(0, weight=1)
        container.columnconfigure(1, weight=1)

        # --- Cột trái: AI & Giọng đọc / Video ---
        left_card = tk.Frame(container, bg=COLORS["panel"], padx=14, pady=12)
        left_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        tk.Label(left_card, text="Cấu hình AI & Video", bg=COLORS["panel"], fg=COLORS["fg"], font=("Segoe UI", 11, "bold")).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        self.cfg_provider = tk.StringVar()
        self.cfg_gemini_key = tk.StringVar()
        self.cfg_gemini_model = tk.StringVar()
        self.cfg_openai_key = tk.StringVar()
        self.cfg_openai_model = tk.StringVar()
        self.cfg_voice = tk.StringVar()
        self.cfg_rate = tk.StringVar()
        self.cfg_bg_mode = tk.StringVar()
        self.cfg_badge = tk.StringVar()

        rows_left = [
            ("AI Provider:", ttk.Combobox(left_card, textvariable=self.cfg_provider, values=["gemini", "openai"], state="readonly")),
            ("Gemini API Key:", tk.Entry(left_card, textvariable=self.cfg_gemini_key, show="*", bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"], relief="flat")),
            ("Gemini Model:", tk.Entry(left_card, textvariable=self.cfg_gemini_model, bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"], relief="flat")),
            ("OpenAI API Key:", tk.Entry(left_card, textvariable=self.cfg_openai_key, show="*", bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"], relief="flat")),
            ("OpenAI Model:", tk.Entry(left_card, textvariable=self.cfg_openai_model, bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"], relief="flat")),
            ("Giọng đọc TTS:", ttk.Combobox(left_card, textvariable=self.cfg_voice, values=VOICE_OPTIONS, state="readonly")),
            ("Tốc độ đọc:", ttk.Combobox(left_card, textvariable=self.cfg_rate, values=["-5%", "+0%", "+5%", "+10%", "+15%"], state="readonly")),
            ("Kiểu khung ảnh:", ttk.Combobox(left_card, textvariable=self.cfg_bg_mode, values=["cover", "blur_bg"], state="readonly")),
            ("Nhãn tiêu đề:", tk.Entry(left_card, textvariable=self.cfg_badge, bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"], relief="flat")),
        ]
        self._key_entries: list[tk.Entry] = []
        for idx, (label_text, widget) in enumerate(rows_left, start=1):
            tk.Label(left_card, text=label_text, bg=COLORS["panel"], fg=COLORS["fg"]).grid(row=idx, column=0, sticky="w", pady=5, padx=(0, 8))
            widget.grid(row=idx, column=1, sticky="ew", pady=5, ipady=4)
            if isinstance(widget, tk.Entry) and widget.cget("show") == "*":
                self._key_entries.append(widget)

        left_card.columnconfigure(1, weight=1)
        self.show_keys_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            left_card,
            text="Hiện API Key",
            variable=self.show_keys_var,
            command=self._toggle_show_keys,
        ).grid(row=len(rows_left) + 1, column=1, sticky="w", pady=(6, 0))

        # --- Cột phải: Lịch chạy, Upload & Nguồn RSS ---
        right_card = tk.Frame(container, bg=COLORS["panel"], padx=14, pady=12)
        right_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right_card.columnconfigure(1, weight=1)

        tk.Label(right_card, text="Lịch chạy, Đăng bài & Nguồn RSS", bg=COLORS["panel"], fg=COLORS["fg"], font=("Segoe UI", 11, "bold")).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        self.cfg_auto_upload = tk.BooleanVar()
        self.cfg_tiktok = tk.BooleanVar()
        self.cfg_facebook = tk.BooleanVar()
        self.cfg_schedules = tk.StringVar()

        ttk.Checkbutton(right_card, text="Bật tự động đăng bài sau khi dựng (auto_upload)", variable=self.cfg_auto_upload).grid(row=1, column=0, columnspan=2, sticky="w", pady=3)
        plat_row = tk.Frame(right_card, bg=COLORS["panel"])
        plat_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=3)
        ttk.Checkbutton(plat_row, text="Đăng TikTok", variable=self.cfg_tiktok).pack(side="left", padx=(0, 18))
        ttk.Checkbutton(plat_row, text="Đăng Facebook", variable=self.cfg_facebook).pack(side="left")

        tk.Label(right_card, text="Khung giờ (HH:MM):", bg=COLORS["panel"], fg=COLORS["fg"]).grid(row=3, column=0, sticky="w", pady=6, padx=(0, 8))
        tk.Entry(
            right_card,
            textvariable=self.cfg_schedules,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
        ).grid(row=3, column=1, sticky="ew", pady=6, ipady=4)

        tk.Label(
            right_card,
            text="Danh sách nguồn RSS (mỗi dòng: TênBáo | URL):",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(10, 4))

        self.cfg_rss_text = tk.Text(
            right_card,
            height=9,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            font=("Consolas", 9),
            relief="flat",
            padx=8,
            pady=6,
        )
        self.cfg_rss_text.grid(row=5, column=0, columnspan=2, sticky="nsew", pady=(0, 10))
        right_card.rowconfigure(5, weight=1)

        btn_row = tk.Frame(right_card, bg=COLORS["panel"])
        btn_row.grid(row=6, column=0, columnspan=2, sticky="ew")
        self._make_button(btn_row, "LƯU CÀI ĐẶT VÀO CONFIG.JSON", self._save_settings_from_ui, bg=COLORS["success"]).pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._make_button(btn_row, "Mở JSON đầy đủ", lambda: os.startfile(CONFIG_FILE.resolve()), bg="#475569").pack(side="right")

    # =========================================================================
    # LOGIC XỬ LÝ SỰ KIỆN & WORKER THREADS
    # =========================================================================

    def _toggle_show_keys(self) -> None:
        show_char = "" if self.show_keys_var.get() else "*"
        for entry in self._key_entries:
            entry.configure(show=show_char)

    def _load_settings_into_ui(self) -> None:
        ai = self.config.get("ai", {})
        tts = self.config.get("tts", {})
        video = self.config.get("video", {})
        upload = self.config.get("upload", {})
        platforms = upload.get("platforms", {})
        sched = self.config.get("schedule", {})
        feeds = self.config.get("crawler", {}).get("rss_feeds", [])

        self.cfg_provider.set(ai.get("provider", "gemini"))
        self.cfg_gemini_key.set(ai.get("gemini_api_key", ""))
        self.cfg_gemini_model.set(ai.get("gemini_model", "gemini-2.5-flash"))
        self.cfg_openai_key.set(ai.get("openai_api_key", ""))
        self.cfg_openai_model.set(ai.get("openai_model", "gpt-4o-mini"))
        self.cfg_voice.set(tts.get("voice", "vi-VN-HoaiMyNeural"))
        self.cfg_rate.set(tts.get("rate", "+5%"))
        self.cfg_bg_mode.set(video.get("bg_mode", "cover"))
        self.cfg_badge.set(video.get("header_badge", "TIN NÓNG 24H"))

        self.cfg_auto_upload.set(bool(upload.get("auto_upload", False)))
        self.quick_upload_var.set(bool(upload.get("auto_upload", False)))
        self.cfg_tiktok.set(bool(platforms.get("tiktok", False)))
        self.cfg_facebook.set(bool(platforms.get("facebook", False)))
        self.cfg_schedules.set(", ".join(sched.get("schedule_times", ["07:30", "12:00", "19:30"])))

        self.cfg_rss_text.delete("1.0", "end")
        for f in feeds:
            self.cfg_rss_text.insert("end", f"{f.get('name', 'News')} | {f.get('url', '')}\n")

    def _save_settings_from_ui(self) -> None:
        try:
            self.config = load_config(CONFIG_FILE)
            self.config.setdefault("ai", {})
            self.config["ai"]["provider"] = self.cfg_provider.get().strip()
            self.config["ai"]["gemini_api_key"] = self.cfg_gemini_key.get().strip()
            self.config["ai"]["gemini_model"] = self.cfg_gemini_model.get().strip()
            self.config["ai"]["openai_api_key"] = self.cfg_openai_key.get().strip()
            self.config["ai"]["openai_model"] = self.cfg_openai_model.get().strip()

            self.config.setdefault("tts", {})
            self.config["tts"]["voice"] = self.cfg_voice.get().strip()
            self.config["tts"]["rate"] = self.cfg_rate.get().strip()

            self.config.setdefault("video", {})
            self.config["video"]["bg_mode"] = self.cfg_bg_mode.get().strip()
            self.config["video"]["header_badge"] = self.cfg_badge.get().strip() or "TIN NÓNG 24H"

            self.config.setdefault("upload", {})
            self.config["upload"]["auto_upload"] = bool(self.cfg_auto_upload.get())
            self.config["upload"].setdefault("platforms", {})
            self.config["upload"]["platforms"]["tiktok"] = bool(self.cfg_tiktok.get())
            self.config["upload"]["platforms"]["facebook"] = bool(self.cfg_facebook.get())

            raw_times = [t.strip() for t in self.cfg_schedules.get().split(",") if t.strip()]
            valid_times: list[str] = []
            for t in raw_times:
                parts = t.split(":")
                if len(parts) != 2 or not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
                    raise ValueError(f"Khung giờ không hợp lệ: '{t}' (cần dạng HH:MM, VD: 07:30)")
                valid_times.append(f"{int(parts[0]):02d}:{int(parts[1]):02d}")
            self.config.setdefault("schedule", {})
            self.config["schedule"]["schedule_times"] = valid_times

            feeds: list[dict[str, str]] = []
            for line in self.cfg_rss_text.get("1.0", "end").splitlines():
                line = line.strip()
                if not line:
                    continue
                if "|" in line:
                    name, url = [p.strip() for p in line.split("|", 1)]
                else:
                    name, url = "RSS", line
                if url.startswith(("http://", "https://")):
                    feeds.append({"name": name or "RSS", "url": url})
            if feeds:
                self.config.setdefault("crawler", {})
                self.config["crawler"]["rss_feeds"] = feeds

            CONFIG_FILE.write_text(
                json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self.quick_upload_var.set(bool(self.cfg_auto_upload.get()))
            logging.getLogger("gui").info("Đã lưu cấu hình mới vào config.json thành công.")
            messagebox.showinfo("Thành công", "Đã lưu cài đặt vào config.json!")
        except Exception as exc:
            messagebox.showerror("Lỗi lưu cài đặt", str(exc))

    def _selected_style_code(self) -> str:
        chosen_label = self.style_var.get()
        for label, code in STYLE_OPTIONS:
            if label == chosen_label:
                return code
        return "viral"

    def _validate_api_key_ready(self) -> bool:
        self.config = load_config(CONFIG_FILE)
        ai_cfg = self.config.get("ai", {})
        provider = str(ai_cfg.get("provider", "gemini")).lower()
        if provider == "gemini":
            key = os.getenv("GEMINI_API_KEY") or ai_cfg.get("gemini_api_key", "")
            if not key or "YOUR_GEMINI_API_KEY" in key:
                messagebox.showwarning(
                    "Thiếu Gemini API Key",
                    "Bạn chưa điền Gemini API Key!\n\nHãy chuyển sang tab 'Cài Đặt Nhanh', dán Gemini API Key và bấm 'LƯU CÀI ĐẶT' trước khi chạy.",
                )
                self.notebook.select(self.tab_settings)
                return False
        else:
            key = os.getenv("OPENAI_API_KEY") or ai_cfg.get("openai_api_key", "")
            if not key or "YOUR_OPENAI_API_KEY" in key:
                messagebox.showwarning(
                    "Thiếu OpenAI API Key",
                    "Bạn chưa điền OpenAI API Key!\n\nHãy chuyển sang tab 'Cài Đặt Nhanh', dán OpenAI API Key và bấm 'LƯU CÀI ĐẶT'.",
                )
                self.notebook.select(self.tab_settings)
                return False
        return True

    def _set_busy(self, busy: bool) -> None:
        self.is_running = busy
        state = "disabled" if busy else "normal"
        self.btn_run_url.configure(state=state)
        self.btn_run_rss.configure(state=state)

    def _update_progress(self, pct: int, msg: str) -> None:
        def _apply() -> None:
            clamped = max(0, min(100, int(pct)))
            self.progress["value"] = clamped
            self.pct_label.configure(text=f"{clamped}%")
            self.status_label.configure(text=msg)

        self.root.after(0, _apply)

    def _paste_clipboard_url(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
            if clip:
                current = self.url_text.get("1.0", "end").strip()
                if current:
                    self.url_text.insert("end", "\n" + clip)
                else:
                    self.url_text.insert("1.0", clip)
        except tk.TclError:
            pass

    def _clear_url_box(self) -> None:
        self.url_text.delete("1.0", "end")

    def _clear_logs(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _on_run_from_urls(self) -> None:
        if self.is_running:
            messagebox.showinfo("Đang xử lý", "Hệ thống đang dựng video, vui lòng đợi hoàn tất.")
            return
        raw = self.url_text.get("1.0", "end").strip()
        urls = [line.strip() for line in raw.splitlines() if line.strip()]
        if not urls:
            messagebox.showwarning("Chưa có Link", "Vui lòng dán ít nhất 1 đường link bài báo vào ô nhập!")
            return
        if not self._validate_api_key_ready():
            return

        style_code = self._selected_style_code()
        ignore_history = bool(self.ignore_history_var.get())
        force_no_upload = not bool(self.quick_upload_var.get())

        self._set_busy(True)
        self._update_progress(2, f"Đang chuẩn bị tạo video hot từ {len(urls)} link...")

        def worker() -> None:
            try:
                cfg = load_config(CONFIG_FILE)
                if not force_no_upload:
                    cfg.setdefault("upload", {})["auto_upload"] = True
                videos = run_url_pipeline(
                    config=cfg,
                    urls=urls,
                    force_no_upload=force_no_upload,
                    ignore_history=ignore_history,
                    script_style=style_code,
                    progress_callback=self._update_progress,
                )
                self.root.after(0, self._refresh_output_list)
                if videos:
                    self._update_progress(100, f"Hoàn tất! Đã tạo {len(videos)} video hot -> xem trong tab Video Đã Tạo.")
                    self.root.after(
                        0,
                        lambda: messagebox.showinfo(
                            "Tạo video thành công!",
                            f"Đã tạo thành công {len(videos)} video 9:16:\n"
                            + "\n".join(f"- {v.name}" for v in videos),
                        ),
                    )
                else:
                    self._update_progress(100, "Không tạo được video nào. Hãy kiểm tra Nhật ký bên dưới.")
            except Exception as exc:
                logging.getLogger("gui").exception("Lỗi tạo video từ link: %s", exc)
                self._update_progress(0, f"Lỗi: {exc}")
                self.root.after(0, lambda err=str(exc): messagebox.showerror("Lỗi", err))
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_run_rss_now(self) -> None:
        if self.is_running:
            messagebox.showinfo("Đang xử lý", "Hệ thống đang dựng video, vui lòng đợi hoàn tất.")
            return
        if not self._validate_api_key_ready():
            return

        limit = max(1, int(self.count_var.get()))
        style_code = self._selected_style_code()
        force_no_upload = not bool(self.quick_upload_var.get())

        self._set_busy(True)
        self._update_progress(2, f"Đang quét RSS để tạo {limit} video tin nóng...")

        def worker() -> None:
            try:
                cfg = load_config(CONFIG_FILE)
                if not force_no_upload:
                    cfg.setdefault("upload", {})["auto_upload"] = True
                videos = run_pipeline(
                    config=cfg,
                    force_no_upload=force_no_upload,
                    limit=limit,
                    script_style=style_code,
                    progress_callback=self._update_progress,
                )
                self.root.after(0, self._refresh_output_list)
                if videos:
                    self._update_progress(100, f"Hoàn tất! Đã tạo {len(videos)} video từ RSS.")
                    self.root.after(
                        0,
                        lambda: messagebox.showinfo(
                            "Quét RSS hoàn tất!",
                            f"Đã tạo thành công {len(videos)} video 9:16:\n"
                            + "\n".join(f"- {v.name}" for v in videos),
                        ),
                    )
                else:
                    self._update_progress(100, "Không có bài mới chưa xử lý trong RSS.")
            except Exception as exc:
                logging.getLogger("gui").exception("Lỗi quét RSS: %s", exc)
                self._update_progress(0, f"Lỗi: {exc}")
                self.root.after(0, lambda err=str(exc): messagebox.showerror("Lỗi", err))
            finally:
                self.root.after(0, lambda: self._set_busy(False))

        threading.Thread(target=worker, daemon=True).start()

    def _scheduled_job_wrapper(self) -> None:
        if self.is_running:
            logging.getLogger("scheduler").warning("Bỏ qua lịch chạy vì đang có tiến trình dựng video khác.")
            return
        self.root.after(0, lambda: self._set_busy(True))
        try:
            cfg = load_config(CONFIG_FILE)
            run_pipeline(
                config=cfg,
                force_no_upload=False,
                progress_callback=self._update_progress,
            )
            self.root.after(0, self._refresh_output_list)
        except Exception as exc:
            logging.getLogger("scheduler").exception("Lỗi khi chạy theo lịch: %s", exc)
        finally:
            self.root.after(0, lambda: self._set_busy(False))
            self.root.after(500, self._refresh_scheduler_badge)

    def _refresh_scheduler_badge(self) -> None:
        if not self.scheduler_active or not self.scheduler:
            self.scheduler_badge.configure(
                text="  LỊCH TỰ ĐỘNG: ĐANG TẮT  ",
                bg="#334155",
                fg="#E2E8F0",
            )
            return

        jobs = self.scheduler.get_jobs()
        next_runs = [j.next_run_time for j in jobs if j.next_run_time]
        if next_runs:
            nearest = min(next_runs).strftime("%H:%M %d/%m")
            text = f"  LỊCH TỰ ĐỘNG: ĐANG CHẠY (Kế tiếp: {nearest})  "
        else:
            text = "  LỊCH TỰ ĐỘNG: ĐANG CHẠY  "
        self.scheduler_badge.configure(text=text, bg=COLORS["success"], fg="#FFFFFF")

    def _on_toggle_scheduler(self) -> None:
        if self.scheduler_active:
            if self.scheduler:
                self.scheduler.shutdown(wait=False)
                self.scheduler = None
            self.scheduler_active = False
            self.btn_toggle_sched.configure(
                text="BẬT LỊCH CHẠY TỰ ĐỘNG HÀNG NGÀY",
                bg=COLORS["success"],
            )
            self._refresh_scheduler_badge()
            logging.getLogger("scheduler").info("Đã TẮT lịch chạy tự động.")
            return

        if not self._validate_api_key_ready():
            return

        cfg = load_config(CONFIG_FILE)
        tz_name = cfg.get("general", {}).get("timezone", "Asia/Ho_Chi_Minh")
        tz = ZoneInfo(tz_name)
        times = cfg.get("schedule", {}).get("schedule_times", ["07:30", "12:00", "19:30"])

        sched = BackgroundScheduler(timezone=tz)
        added = 0
        for t_str in times:
            parts = str(t_str).strip().split(":")
            if len(parts) != 2:
                continue
            h, m = int(parts[0]), int(parts[1])
            sched.add_job(
                self._scheduled_job_wrapper,
                trigger=CronTrigger(hour=h, minute=m, timezone=tz),
                id=f"gui_news_{h:02d}_{m:02d}",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=300,
            )
            added += 1

        if added == 0:
            messagebox.showwarning("Thiếu khung giờ", "Vui lòng cấu hình khung giờ hợp lệ (VD: 07:30, 12:00, 19:30).")
            return

        sched.start()
        self.scheduler = sched
        self.scheduler_active = True
        self.btn_toggle_sched.configure(
            text="TẮT LỊCH CHẠY TỰ ĐỘNG",
            bg=COLORS["danger"],
        )
        self._refresh_scheduler_badge()
        logging.getLogger("scheduler").info(
            "Đã BẬT lịch chạy tự động hàng ngày (%s) theo múi giờ %s.",
            ", ".join(times),
            tz_name,
        )

    # =========================================================================
    # QUẢN LÝ OUTPUT & LOG QUEUE
    # =========================================================================

    def _get_output_dir(self) -> Path:
        out_dir = Path(self.config.get("general", {}).get("output_dir", "output"))
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _refresh_output_list(self) -> None:
        out_dir = self._get_output_dir()
        for item in self.video_tree.get_children():
            self.video_tree.delete(item)

        mp4_files = sorted(
            out_dir.glob("*.mp4"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for mp4 in mp4_files:
            meta_file = mp4.with_name(f"{mp4.stem}_meta.json")
            headline = "(Chưa có metadata)"
            if meta_file.is_file():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    headline = meta.get("headline") or headline
                except Exception:
                    pass
            mtime = datetime.fromtimestamp(mp4.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            size_mb = f"{mp4.stat().st_size / (1024 * 1024):.1f} MB"
            self.video_tree.insert("", "end", iid=str(mp4), values=(mp4.name, headline, mtime, size_mb))

    def _get_selected_video(self) -> Path | None:
        sel = self.video_tree.selection()
        if not sel:
            return None
        return Path(sel[0])

    def _on_select_video(self, _event=None) -> None:
        video = self._get_selected_video()
        self.caption_preview.delete("1.0", "end")
        if not video:
            return
        meta_file = video.with_name(f"{video.stem}_meta.json")
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                full_cap = meta.get("full_caption") or meta.get("caption", "")
                self.caption_preview.insert("1.0", full_cap)
            except Exception as exc:
                self.caption_preview.insert("1.0", f"Không đọc được metadata: {exc}")

    def _open_selected_video(self) -> None:
        video = self._get_selected_video()
        if not video or not video.is_file():
            messagebox.showinfo("Chọn video", "Vui lòng chọn 1 video trong danh sách.")
            return
        os.startfile(video.resolve())

    def _copy_selected_caption(self) -> None:
        text = self.caption_preview.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo("Chưa có caption", "Vui lòng chọn 1 video có metadata caption.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        messagebox.showinfo("Đã copy", "Đã sao chép Caption & Hashtag vào Clipboard!")

    def _open_output_dir(self) -> None:
        os.startfile(self._get_output_dir().resolve())

    def _poll_log_queue(self) -> None:
        try:
            while True:
                level, msg = self.log_queue.get_nowait()
                tag = level if level in ("INFO", "WARNING", "ERROR") else "INFO"
                if "thành công" in msg.lower() or "hoàn tất" in msg.lower():
                    tag = "SUCCESS"
                self.log_box.configure(state="normal")
                self.log_box.insert("end", msg + "\n", tag)
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(150, self._poll_log_queue)

    def _on_close(self) -> None:
        if self.scheduler:
            try:
                self.scheduler.shutdown(wait=False)
            except Exception:
                pass
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    NewsVideoStudioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
