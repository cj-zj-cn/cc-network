"""Single-window model browser with opt-in distributed inference."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import threading
from time import monotonic
import tkinter as tk
from tkinter import filedialog, ttk
import webbrowser

from . import desktop_settings, hall_catalog, hall_download, hall_local, public_pool, runtime
from .hall_catalog import Catalog, Preferences
from .hall_share import SharePanel
from .hall_widgets import (
    FONT,
    INK,
    LINE,
    MINT,
    MUTED,
    NAVY,
    PALE,
    PAPER,
    TEAL,
    WHITE,
    ModelList,
    NodeList,
    action,
    artwork,
    box,
    canvas,
    label,
    layers,
)

AUTO = "自动选择（推荐）"
TABS = {"global": "全球模型", "local": "本机模型", "downloads": "下载管理", "share": "共享推理"}


def size(n):
    return f"{n / (1 << 30):.2f} GiB"


def transfer_size(n):
    """Use the same binary units for progress, speed and the model banner."""
    if n < 1024:
        return f"{n:.0f} B"
    if n < 1 << 20:
        return f"{n / 1024:.2f} KiB"
    if n < 1 << 30:
        return f"{n / (1 << 20):.2f} MiB"
    return size(n)


def _scan(directory, remembered, emit, stop):
    tags = hall_local.ollama_tags()
    paths = list(dict.fromkeys([*hall_local.discover(directory), *remembered]))
    failed = 0
    for index, path in enumerate(paths, 1):
        if stop.is_set():
            return
        emit("scan_status", f"正在校验本机模型    {index} / {len(paths)}")
        try:
            model = hall_local.inspect(path)
        except (OSError, ValueError):
            failed += 1
        else:
            emit("found", (model, tags.get(path, "")))
    return failed


class Hall:
    def __init__(self, root, *, start=True):
        self.root = root
        root.title("CC Network   ·   模型大厅")
        root.configure(bg=PAPER)
        root.minsize(1020, 650)
        root.geometry(
            f"{min(1180, root.winfo_screenwidth() - 28)}x{min(742, root.winfo_screenheight() - 88)}"
        )
        root.option_add("*Font", (FONT, -14))
        root.option_add("*TCombobox*Listbox.font", (FONT, -14))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.profile = desktop_settings.profile_dir().parent / "model-hall.json"
        self.prefs = Preferences.load(self.profile)
        self.directory = self.prefs.directory or hall_local.model_dir()
        self.catalog = Catalog()
        self.catalog_cache = self.profile.with_name("models-v1.json")
        cached = hall_catalog.load_cached(self.catalog_cache)
        if cached:
            self.catalog.apply_online(cached)
        self.selected = self.catalog.items[0]
        self.gpu = None
        self.page = self.last_list = "global"
        self.importing = self.downloading = self.chat_enabled = False
        self.stopping = threading.Event()
        self.cancel = threading.Event()
        self.events = SimpleQueue()
        self.running = set()
        self._pool_refresh = 0 if start else float("inf")
        self._pool_epoch = 0
        self.percent = tk.IntVar(root, self.prefs.percent)
        self.public_node = tk.BooleanVar(root, self.prefs.upnp)
        self.public_node.trace_add("write", self._save_network)
        self.search = tk.StringVar(root)
        self.status = tk.StringVar(root, "浏览模型无需下载文件，也不会占用显卡。")
        self.hardware = tk.StringVar(root, "正在检测显卡…" if start else "未检测显卡")
        self.scan_message = tk.StringVar(root)
        self.catalog_message = tk.StringVar(root, "已加载上次目录" if cached else "已加载内置目录")
        self.source = tk.StringVar(root, AUTO)
        self.folder = tk.StringVar(root, str(self.directory))
        self.dl_status = tk.StringVar(root, "等待开始")
        self.dl_amount = tk.StringVar(root)
        self.dl_speed = tk.StringVar(root)
        self._speed_expires = None
        self.chat_job = None
        self.pending_scan = set()
        self._header()
        self._footer()
        body = box(root, PAPER)
        body.pack(fill="both", expand=True, padx=23, pady=(20, 16))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.content = box(body, PAPER)
        self.content.grid(row=0, column=0, sticky="nsew")
        self.side = box(body, PAPER, width=348)
        self.side.grid(row=0, column=1, sticky="nsew", padx=(18, 0))
        self.side.pack_propagate(False)
        self._detail()
        self._directory_view()
        self._download_view()
        self._use_view()
        self.share = SharePanel(self)
        self.search.trace_add("write", self._filter)
        self.percent.trace_add("write", lambda *_: self._capacity())
        self.navigate("global")
        self.timer = root.after(60, self._drain)
        if start:
            self.refresh_catalog()
            self.refresh()

    def _header(self):
        top = box(self.root, NAVY, height=68)
        top.pack(fill="x")
        top.pack_propagate(False)
        logo = canvas(top, width=41, height=44)
        logo.pack(side="left", padx=(20, 8))
        layers(logo, 21, 21, ("#23887f", "#41c6aa", MINT), 20)
        label(top, "CC Network", 22, WHITE, True).pack(side="left", padx=(0, 43))
        self.tabs = {}
        for key, title in TABS.items():
            tab = box(top, NAVY)
            tab.pack(side="left", padx=(0, 28), fill="y")
            under = box(tab, NAVY, height=3)
            under.pack(fill="x", side="bottom")
            b = tk.Button(
                tab,
                text=title,
                command=lambda value=key: self.navigate(value),
                font=(FONT, -15, "bold"),
                bg=NAVY,
                fg="#b5c7ce",
                activebackground=NAVY,
                activeforeground=MINT,
                bd=0,
                highlightthickness=0,
                cursor="hand2",
                padx=4,
            )
            b.pack(fill="both", expand=True, pady=(3, 0))
            self.tabs[key] = (b, under)
        self.network = tk.StringVar(top, "未共享")
        label(top, self.network, 13, "#cedee4").pack(side="right", padx=(5, 26))
        dot = canvas(top, width=16, height=20)
        dot.pack(side="right")
        self.dot = dot
        dot.create_oval(4, 6, 12, 14, fill="#f2be73", outline="", tags="network")
        self.node_stop = action(
            top, "停止发现节点", lambda: self.share.toggle_node(), "dark", padx=9, pady=5
        )

    def _footer(self):
        bar = box(self.root, WHITE)
        bar.pack(side="bottom", fill="x")
        label(bar, "Windows  ·  测试版", 12, MUTED).pack(side="right", padx=22, pady=10)
        label(bar, self.status, 13, TEAL, width=1).pack(fill="x", expand=True, side="left", padx=23)

    def _directory_view(self):
        self.list_page = area = box(self.content, PAPER)
        head = box(area, PAPER)
        head.pack(fill="x", pady=(1, 5))
        self.heading = label(head, "模型大厅", 24, INK, True)
        self.heading.pack(side="left")
        self.import_btn = action(head, "＋  加载本地模型", self.choose_file, "teal", pady=6)
        self.import_btn.pack(side="right")
        self.catalog_btn = action(head, "刷新目录", self.refresh_catalog, "plain", padx=4, pady=6)
        self.catalog_btn.pack(side="right", padx=(4, 8))
        search = tk.Frame(head, bg=WHITE, highlightthickness=1, highlightbackground=LINE)
        search.pack(side="right", padx=(8, 12), fill="y")
        glass = canvas(search, width=32, height=32)
        glass.pack(side="left", padx=(2, 0))
        glass.create_oval(9, 9, 20, 20, outline=MUTED, width=2)
        glass.create_line(19, 19, 24, 24, fill=MUTED, width=2)
        self.query = entry = tk.Entry(
            search,
            font=(FONT, -14),
            bg=WHITE,
            fg=INK,
            bd=0,
            textvariable=self.search,
            width=15,
            insertbackground=TEAL,
        )
        entry.pack(side="left", expand=True, fill="x", padx=(0, 3))
        self.placeholder = label(search, "搜索模型", 13, MUTED)
        self.placeholder.bind("<Button-1>", lambda _: entry.focus_set())
        self.clear = action(search, "×", lambda: self.search.set(""), "plain", padx=5, pady=1)
        self.clear.pack(side="right")
        entry.bind("<FocusIn>", lambda _: self.placeholder.place_forget())
        entry.bind("<FocusOut>", lambda _: self._placeholder())
        entry.bind("<Escape>", lambda _: self.search.set(""))
        entry.bind("<Return>", lambda _: self.use() if self.rows() else None)
        label(area, self.catalog_message, 12, MUTED).pack(anchor="w", pady=(0, 7))
        footer = box(area, PAPER)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        self.list_hint = label(footer, "双击模型查看使用方式", 12, MUTED)
        self.list_hint.pack(side="left")
        self.scan_btn = action(
            footer, "重新扫描", self.refresh, "plain", pady=2, padx=4, font=(FONT, -13, "bold")
        )
        self.scan_btn.pack(side="right")
        label(footer, self.scan_message, 12, MUTED, width=1).pack(
            side="right", fill="x", expand=True, padx=12
        )
        self.listing = ModelList(area, self.select, self.use)
        self.listing.pack(fill="both", expand=True)
        self.nodes = NodeList(area)

    def _placeholder(self):
        if not self.search.get() and self.root.focus_get() != self.query:
            self.placeholder.place(x=36, rely=0.5, anchor="w")
        else:
            self.placeholder.place_forget()

    def _detail(self):
        area = box(self.side, WHITE)
        area.pack(fill="x")
        self.cover = canvas(area, width=1, height=87)
        self.cover.configure(bg=NAVY)
        self.cover.pack(fill="x")
        self.cover.bind("<Configure>", lambda _: artwork(self.cover, self.selected))
        info = box(area, WHITE, padx=17, pady=8)
        info.pack(fill="x")
        self.file_info = label(info, "", 13, INK, width=1, wraplength=305)
        self.file_info.pack(fill="x")
        self.pool_info = label(info, "", 12, MUTED, width=1)
        self.pool_info.pack(fill="x", pady=(3, 0))
        line = box(info)
        line.pack(fill="x", pady=(3, 10))
        self.sha = label(line, "", 12, MUTED, width=1)
        self.sha.pack(side="left", fill="x", expand=True)
        self.copy = action(
            line, "复制摘要", self._copy, "plain", font=(FONT, -12, "bold"), pady=2, padx=4
        )
        self.copy.pack(side="right")
        line = box(info)
        line.pack(fill="x")
        self.use_button = action(line, "使用模型", self.use, "teal")
        self.use_button.pack(side="left", fill="x", expand=True)
        self.source_button = action(line, "下载模型", self._source)
        self.source_button.pack(side="right", padx=(9, 0), fill="x", expand=True)
        gpu = box(self.side, padx=18, pady=6)
        gpu.pack(fill="both", expand=True, pady=(10, 0))
        row = box(gpu)
        row.pack(fill="x")
        label(row, "显存分配", 17, INK, True).pack(side="left")
        self.probe_btn = action(
            row, "重新检测", self.probe, "plain", font=(FONT, -12, "bold"), pady=2, padx=3
        )
        self.probe_btn.pack(side="right")
        label(gpu, self.hardware, 13, INK, width=1).pack(fill="x", pady=(6, 2))
        self.free = label(gpu, "", 13, MUTED)
        self.free.pack(fill="x")
        row = box(gpu)
        row.pack(fill="x", pady=(6, 0))
        label(row, "使用空闲显存", 14, INK, True).pack(side="left")
        self.reset_btn = action(
            row,
            "恢复 85%",
            lambda: self.percent.set(85),
            "plain",
            padx=4,
            pady=1,
            font=(FONT, -12, "bold"),
        )
        self.reset_btn.pack(side="left", padx=10)
        self.percent_text = label(row, "", 19, TEAL, True)
        self.percent_text.pack(side="right")
        self.slider = tk.Scale(
            gpu,
            from_=1,
            to=100,
            showvalue=False,
            orient="horizontal",
            resolution=1,
            variable=self.percent,
            highlightthickness=0,
            bd=0,
            sliderrelief="flat",
            troughcolor="#d6e8e5",
            bg=TEAL,
            activebackground="#0c9c89",
            width=12,
            sliderlength=19,
            cursor="hand2",
        )
        self.slider.pack(fill="x", pady=(5, 4))
        self.usable = label(gpu, "", 12, MUTED)
        self.usable.pack(fill="x")
        line = box(gpu)
        line.pack(fill="x", pady=(7, 4))
        self.local_count = label(line, "", 14, INK, True)
        self.local_count.pack(side="left")
        self.missing = label(line, "", 13, TEAL)
        self.missing.pack(side="right")
        self.blocks = canvas(gpu, width=1, height=11)
        self.blocks.pack(fill="x")
        self.blocks.bind("<Configure>", lambda _: self._capacity())
        self.save_btn = action(gpu, "开始共享", lambda: self.share.toggle(), "teal", pady=6)
        self.save_btn.pack(side="bottom", fill="x", pady=(6, 0))
        self.share_hint = label(gpu, "同模型参与者可见公网 IP、端口、GPU 和预算。", 12, MUTED)
        self.share_hint.pack(side="bottom", fill="x")
        self.public_btn = tk.Checkbutton(
            gpu,
            variable=self.public_node,
            text="共享时提供发现和助连 · UPnP 临时映射 UDP 47681",
            font=(FONT, -12),
            bg=gpu["bg"],
            activebackground=gpu["bg"],
            fg=INK,
            bd=0,
            padx=0,
            pady=0,
            highlightthickness=0,
            anchor="w",
        )
        self.public_btn.pack(side="bottom", fill="x", pady=(2, 1))

    def _download_view(self):
        self.download_page = area = box(self.content, padx=24, pady=20)
        label(area, "下载管理", 22, INK, True).pack(anchor="w")
        banner = box(area, PALE, padx=16, pady=14)
        banner.pack(fill="x", pady=(18, 16))
        label(banner, hall_download.MODEL_NAME, 16, INK, True).pack(anchor="w")
        label(
            banner,
            f"文件大小 {size(hall_download.MODEL_BYTES)}    ·    3 个分片    ·    SHA-256 校验并自动合并",
            13,
            TEAL,
        ).pack(anchor="w", pady=(5, 0))
        row = box(area)
        row.pack(fill="x")
        label(row, "模型来源", 14, INK, True).pack(side="left", padx=(0, 15))
        self.combo = ttk.Combobox(
            row,
            textvariable=self.source,
            values=[AUTO, *hall_download.SOURCES],
            state="readonly",
            font=(FONT, -14),
        )
        self.combo.pack(side="left")
        order = " → ".join(hall_download.source_order(hall_download.windows_geoid()))
        label(area, f"自动下载顺序：{order}。", 13, MUTED).pack(
            anchor="w", pady=(7, 15)
        )
        label(area, "保存位置", 14, INK, True).pack(anchor="w")
        row = box(area)
        row.pack(fill="x", pady=(6, 4))
        self.folder_btn = action(row, "更改目录", self.choose_folder, pady=6)
        self.folder_btn.pack(side="right")
        tk.Entry(
            row,
            textvariable=self.folder,
            state="readonly",
            readonlybackground=PAPER,
            fg=INK,
            relief="flat",
            font=(FONT, -13),
        ).pack(side="left", fill="both", expand=True, padx=(0, 8))
        self.space = label(area, "", 13, MUTED)
        self.space.pack(anchor="w")
        label(area, self.dl_status, 13, TEAL, width=1, wraplength=530).pack(fill="x", pady=(18, 6))
        self.progress = ttk.Progressbar(area, maximum=100)
        self.progress.pack(fill="x")
        metrics = box(area)
        metrics.pack(fill="x", pady=(7, 0))
        label(metrics, self.dl_amount, 14, INK, True).pack(side="left")
        label(metrics, self.dl_speed, 14, TEAL, True).pack(side="right")
        row = box(area)
        row.pack(fill="x", pady=(12, 9))
        self.start_btn = action(row, "开始下载", self.begin_download, "teal")
        self.start_btn.pack(side="left")
        self.cancel_btn = action(row, "取消下载", self.cancel_download)
        self.cancel_btn.pack(side="left", padx=10)
        label(area, "再次下载可复用同一目录下已校验的完整分片。", 13, MUTED).pack(anchor="w")

    def _clear_transfer(self):
        self._speed_expires = None
        self.dl_amount.set("")
        self.dl_speed.set("")

    def _show_progress(self, title, n, total, rate, sampled_at):
        value = n * 100 / max(1, total)
        self.progress.configure(value=value)
        self.dl_status.set(f"{title}    {value:.1f}%")
        if rate is None:
            # Verification and merging report local work, not network bytes.
            if self.dl_amount.get():
                self._clear_transfer()
            return
        self.dl_amount.set(f"已下载  {transfer_size(n)} / {transfer_size(total)}")
        self.dl_speed.set(f"下载速度  {transfer_size(rate)}/s")
        self._speed_expires = sampled_at + 2 if rate else None

    def _download_state(self):
        busy = self.downloading
        ready = self.catalog.first.model is not None
        checking = "scan" in self.running or self.importing
        self.combo.configure(state="disabled" if busy else "readonly")
        self.folder_btn.configure(state="disabled" if busy else "normal")
        self.start_btn.configure(
            state="disabled" if busy or ready or checking else "normal",
            text="下载中…"
            if busy
            else "本机已就绪"
            if ready
            else "本机校验中…"
            if checking
            else "开始下载",
        )
        self.cancel_btn.configure(
            state="normal" if busy and not self.cancel.is_set() else "disabled"
        )
        if ready and not busy:
            self.space.configure(text="已识别本机文件，无需重复下载。可在右侧打开所在目录。")
            self.progress.configure(value=100)
            self.dl_status.set("本机已有相同模型，文件已通过校验。")
        elif not busy and self.dl_status.get().startswith("本机已有"):
            self.progress.configure(value=0)
            self.dl_status.set("等待开始")
        if not busy and not ready and self.page == "downloads":
            try:
                needed = hall_download.required_bytes(self.directory)
                self.space.configure(
                    text=f"预计还需 {size(needed)} 空间，建议预留 20 GB。"
                    if needed
                    else "已存在同名文件，开始后仅校验，不覆盖。"
                )
            except (OSError, ValueError):
                self.space.configure(text="请选择本机磁盘上的普通目录。")
                self.start_btn.configure(state="disabled")

    def choose_folder(self):
        directory = filedialog.askdirectory(parent=self.root, title="选择模型保存目录")
        if directory:
            try:
                hall_download.required_bytes(Path(directory))
            except (OSError, ValueError):
                self.status.set("请选择本机磁盘上的普通目录。")
                return
            self.directory = self.prefs.directory = Path(directory)
            self.folder.set(directory)
            self._save("已保存模型目录。")
            self.dl_status.set("等待开始")
            self.progress.configure(value=0)
            self._download_state()

    def begin_download(self):
        if self.downloading or self.catalog.first.model or self.importing or "scan" in self.running:
            return
        directory = self.directory
        source = None if self.source.get() == AUTO else self.source.get()
        cancel = self.cancel
        cancel.clear()
        self.downloading = True
        self.dl_status.set("准备下载…")
        self._clear_transfer()
        self.progress.configure(value=0)
        self._download_state()

        def worker(emit):
            def progress(title, n, total, rate=None):
                emit("progress", (title, n, total, rate, monotonic()))

            path = hall_download.download(directory, source, progress, cancel)
            progress("正在加载模型", 1, 1)
            model = hall_local.inspect(path)
            if cancel.is_set():
                raise InterruptedError
            if model.digest != hall_download.MODEL_SHA256:
                raise ValueError("文件校验不符")
            return model

        self._run("download", worker)

    def cancel_download(self):
        if self.downloading:
            self.cancel.set()
            self._clear_transfer()
            self.dl_status.set("正在取消，请稍候…")
            self._download_state()

    def _use_view(self):
        self.use_page = area = box(self.content, padx=24, pady=18)
        action(area, "‹  返回列表", lambda: self.navigate(self.last_list), "plain", padx=0).pack(
            anchor="w"
        )
        self.use_title = label(area, "", 21, INK, True, width=1)
        self.use_title.pack(fill="x", pady=(5, 15))
        panel = box(area, PALE, padx=15, pady=12)
        panel.pack(fill="x")
        label(panel, "双机共享推理", 15, TEAL, True).pack(anchor="w")
        label(
            panel,
            "在大厅选中模型后点「开始共享」，自动匹配使用相同 GGUF 的设备。联合试算通过后，双方均可提问。",
            13,
            INK,
            wraplength=515,
        ).pack(anchor="w", pady=(5, 0))
        self.chat_hint = label(area, "", 13, MUTED, width=1, wraplength=520)
        self.chat_hint.pack(fill="x", pady=(17, 8))
        self.chat_btn = action(area, "本机试聊", self.enable_chat, "teal")
        self.chat_btn.pack(anchor="w")
        self.chat_box = box(area)
        row = box(self.chat_box)
        row.pack(fill="x", side="bottom", pady=(10, 0))
        self.send_btn = action(row, "发送", self.send, "teal")
        self.send_btn.pack(side="right")
        self.prompt = tk.Entry(
            row, bg=PAPER, fg=INK, relief="flat", font=(FONT, -15), insertbackground=TEAL
        )
        self.prompt.pack(side="left", expand=True, fill="both", padx=(0, 10))
        self.prompt.bind("<Return>", lambda _: self.send())
        self.answer = tk.Text(
            self.chat_box,
            state="disabled",
            wrap="char",
            width=1,
            height=1,
            bg=PAPER,
            fg=INK,
            relief="flat",
            font=(FONT, -15),
            padx=12,
            pady=10,
        )
        self.answer.pack(fill="both", expand=True)

    def use(self):
        if self.share.job:
            self.navigate("share")
            return
        if self.selected.preview:
            self.status.set(self.selected.release_info)
            return
        if self.page != "use" and (self.page == "downloads" or self.rows()):
            self.navigate("use")

    def _offer_chat(self):
        if self.chat_enabled:
            return
        tag = self.selected.tag
        self.chat_hint.configure(
            text=f"可在这台电脑上使用 Ollama 试聊    ·    {tag}"
            if tag
            else "本机试聊需要已安装并识别的 Ollama 模型。共享推理使用本地 GGUF，无需 Ollama。"
        )
        self.chat_btn.configure(state="normal" if tag else "disabled")

    def enable_chat(self):
        if not self.selected.tag or self.chat_enabled:
            return
        self.chat_enabled = True
        self.chat_btn.pack_forget()
        self.chat_box.pack(fill="both", expand=True)
        self.chat_hint.configure(
            text=f"本机 Ollama    ·    {self.selected.tag}    ·    每次提问独立生成回答"
        )
        self.prompt.focus_set()

    def _write(self, text, clear=False):
        self.answer.configure(state="normal")
        if clear:
            self.answer.delete("1.0", "end")
        self.answer.insert("end", text)
        self.answer.see("end")
        self.answer.configure(state="disabled")

    def send(self):
        prompt = self.prompt.get().strip()
        tag = self.selected.tag
        digest = self.selected.digest
        if not self.chat_enabled or self.chat_job or not tag or not prompt:
            return
        self.chat_job = job = threading.Event()
        self.send_btn.configure(state="disabled")
        self._write(prompt + "\n\n", True)
        self.status.set("正在等待本机 Ollama 回答…")
        self.prompt.delete(0, "end")

        async def respond(emit):
            from mycellm.cc_windows import ask

            if not any(
                path.name == "sha256-" + digest and name == tag
                for path, name in hall_local.ollama_tags().items()
            ):
                raise ValueError("本机模型已变更，请返回列表重新扫描。")
            if job.is_set():
                return
            task = asyncio.create_task(ask(tag, prompt, lambda text: emit("text", text)))
            while not task.done():
                if job.is_set():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return
                await asyncio.wait([task], timeout=0.1)
            await task

        self._run(job, lambda emit: asyncio.run(respond(emit)))

    def navigate(self, key):
        sharing = bool(self.share.job)
        if sharing and key not in ("global", "local", "share"):
            self.status.set("请先停止当前共享，再下载或使用其他模型。")
            return
        if not sharing and self.page == "share" and key != "share":
            self.share._write("")
        if self.chat_job:
            self.chat_job.set()
            self.chat_job = None
        self.chat_enabled = False
        self._write("", True)
        self.prompt.delete(0, "end")
        self.chat_box.pack_forget()
        self.chat_btn.pack(anchor="w")
        self.send_btn.configure(state="normal")
        for page in (self.list_page, self.download_page, self.use_page, self.share.page):
            page.pack_forget()
        self.page = key
        if key in ("global", "local"):
            self.last_list = key
            self.heading.configure(text="模型大厅" if key == "global" else "本机模型")
            self.search.set("")
            self.list_page.pack(fill="both", expand=True)
            self.status.set(
                f"正在后台共享 {self.share.item.title}。点击「共享推理」返回。"
                if sharing
                else "浏览模型无需下载文件，也不会占用显卡。"
                if key == "global"
                else "仅显示已校验的本机模型。"
            )
            self.refresh_pool_soon()
        elif key == "downloads":
            self.select(self.catalog.first)
            self.download_page.pack(fill="both", expand=True)
            self.status.set("当前支持自动下载 Qwen2.5 14B 的 Q4_K_M 版本。")
        elif key == "share":
            self.share.page.pack(fill="both", expand=True)
            self.select(self.share.item if sharing else self.selected)
            if sharing:
                self.status.set("返回大厅可查看在线节点，当前共享会继续运行。")
            else:
                self.share.show()
        else:
            self.select(self.selected)
            self.use_page.pack(fill="both", expand=True)
            self.status.set("共享推理需双方确认。仅本机试聊时不会开放网络连接。")
        for name, (btn, line) in self.tabs.items():
            active = name == (self.last_list if key == "use" else key)
            btn.configure(fg=MINT if active else "#b5c7ce")
            line.configure(bg=MINT if active else NAVY)

    def rows(self):
        visible = self.catalog.visible(self.search.get(), local=self.last_list == "local")
        statuses = self.listing.pool_status
        return sorted(visible, key=lambda item: -statuses.get(item.digest, (-1,))[0])

    def _filter(self, *_):
        self._placeholder()
        rows = self.rows()
        if self.page in ("global", "local") and rows and self.selected not in rows:
            self.selected = rows[0]
        self.select(self.selected)

    def update_pool_status(self, digest, value):
        if value is None:
            self.listing.pool_status.pop(digest, None)
        else:
            self.listing.pool_status[digest] = value
        self._render_pool_status()
        self.listing.update_rows(self.rows(), self.selected, self.listing.empty_text, reveal=False)
        self.show_nodes()

    def show_nodes(self):
        """Render only data belonging to the live registration, never a catalog lookup."""
        share = self.share
        if not share.job or share.job.stopping.is_set():
            self.nodes.render("", "", ())
            self.nodes.pack_forget()
            self.list_hint.configure(text="双击模型查看使用方式")
            return
        if not self.nodes.winfo_manager():
            self.nodes.pack(side="bottom", fill="x", pady=(10, 0), before=self.listing)
        self.list_hint.configure(
            text="双击表头排序 · IP 和端口来自上次登记，直连时可能不同 · 算力按预算估算"
            if share.pool_mode == "direct"
            else "双击表头排序 · IP 和端口来自登记连接 · 算力按共享预算估算"
        )
        status = self.listing.pool_status.get(share.model.digest)
        pending = not share.pool_seed and share.pool_mode != "direct"
        note = "待登记" if pending else "正在获取节点…"
        rows = []
        if share.members is not None:
            members = sorted(share.members, key=lambda node: (node.pin != share.own_pin, node.pin))
            online = status[0] if status else len(members)
            note = f"{online} 台在线" if online == len(members) else f"显示 {len(members)} / {online} 台"
            for node in members:
                rows.append((
                    "本机" if node.pin == share.own_pin else node.pin.hex()[:7],
                    node.ip or "未公开", node.port, node.gpu, node.budget_bytes,
                    node.capacity, node.layers,
                ))
        elif share.hardware:
            capacity, (name, budget) = share.hardware
            if share.own_pin:
                note = "旧版目录仅提供汇总"
            rows.append(("本机", "待登记" if pending else "—", 0, name, budget,
                         capacity, share.model.layers))
        if share.pool_mode:
            note = f"{share.mode_note.get()} · {note}"
        self.nodes.render(share.item.title, note, tuple(rows))

    def _render_pool_status(self):
        item = self.selected
        value = self.listing.pool_status.get(item.digest)
        if value is None:
            self.pool_info.configure(
                text=f"共享算力 · {self.listing.unavailable(item)}"
                if item.digest else "需加载并校验 GGUF，按文件摘要查询算力"
            )
            return
        online, idle, covered, layers = value
        total = layers or (item.model.layers if item.model else 48 if item.automatic else 0)
        coverage = f"理论覆盖 {covered}/{total} 层" if total else "层覆盖待查"
        direct = self.share.pool_mode == "direct" and item.digest == self.listing.sharing_digest
        scope = "当前直连 · " if direct else ""
        self.pool_info.configure(text=f"{scope}在线 {online} · 可用路径 {idle} · {coverage}")

    def select(self, item):
        self.selected = item
        self._render_pool_status()
        rows = self.rows()
        empty = (
            "未找到匹配的模型，请更换关键词。"
            if self.search.get()
            else "暂无本机模型，可加载 GGUF 文件或前往下载管理。"
        )
        self.listing.update_rows(rows, item, empty)
        self._download_state()
        if not rows and self.page in ("global", "local") and not self.share.job:
            self.side.grid_remove()
            return
        self.side.grid()
        artwork(self.cover, item)
        self.file_info.configure(text=item.release_info)
        digest = item.digest
        self.sha.configure(
            text=f"SHA-256    {digest[:10]}…{digest[-8:]}"
            if digest
            else "" if item.preview else "加载本机文件后可查看 SHA-256"
        )
        self.copy.configure(state="normal" if digest else "disabled")
        self.use_button.configure(
            text="返回共享推理" if self.share.job else "使用模型",
            state="disabled"
            if item.preview or self.page == "use" or (self.share.job and self.page == "share")
            else "normal",
        )
        self.source_button.configure(
            text="模型资料" if item.preview else
            "打开目录" if item.model else "下载模型" if item.automatic else "打开下载来源",
            state="disabled"
            if self.share.job or (self.page == "downloads" and not item.model)
            else "normal",
        )
        self._capacity()
        if self.page == "use":
            self.use_title.configure(text=item.title)
            self._offer_chat()

    def _copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.selected.digest)
        self.status.set("已复制完整 SHA-256 摘要。")

    def _source(self):
        item = self.selected
        if item.model:
            try:
                directory = item.model.path.parent
                desktop_settings.check_drive(directory)
                if not directory.is_dir():
                    raise ValueError
                os.startfile(directory)
            except (ValueError, OSError):
                self.status.set("无法打开目录，请重新扫描本机模型。")
        elif item.automatic:
            self.navigate("downloads")
        elif item.url:
            url = item.url if item.preview else hall_download.source_page(
                item.url, item.modelscope, hall_download.windows_geoid()
            )
            webbrowser.open(url)

    def layer_count(self):
        if not self.gpu or not self.selected.model:
            return 0
        return hall_local.capacity(self.selected.model, self.gpu.free_bytes, self.percent.get())

    def _capacity(self):
        percent = self.percent.get()
        self.percent_text.configure(text=f"{percent}%")
        gpu = self.gpu
        self.free.configure(
            text=f"空闲 {size(gpu.free_bytes)}    /    共 {size(gpu.total_bytes)}"
            if gpu
            else "浏览模型无需显卡"
        )
        self.usable.configure(
            text=f"显存预算 {size(hall_local.budget(gpu.free_bytes, percent))}，含运行开销与缓存"
            if gpu
            else "检测到显卡后显示显存预算"
        )
        model = self.selected.model
        count = self.layer_count()
        total = model.layers if model and gpu else 0
        self.local_count.configure(
            text=f"预计可承担 {count} / {total} 层"
            if total
            else "加载模型后估算层数"
            if not model
            else "等待显卡检测"
        )
        self.missing.configure(
            text=(f"还需 {total - count} 层" if count < total else "可覆盖全部层") if total else ""
        )
        self.blocks.delete("all")
        step = self.blocks.winfo_width() / max(total, 1)
        for i in range(total or 1):
            self.blocks.create_rectangle(
                i * step,
                0,
                (i + 1) * step - min(1, step / 3),
                11,
                fill=TEAL if i < count else LINE,
                outline="",
            )

    def _save(self, message):
        try:
            self.prefs.save(self.profile)
        except OSError:
            self.status.set("无法写入本机设置，本次调整只在当前窗口有效。")
        else:
            self.status.set(message)

    def _save_network(self, *_):
        self.prefs.upnp = self.public_node.get()
        self._save("已保存共享时的发现服务设置。")

    def save_budget(self):
        self.prefs.percent = self.percent.get()
        self._save(f"已保存显存比例 {self.prefs.percent}%。")

    def choose_file(self):
        name = filedialog.askopenfilename(
            parent=self.root, title="加载本机完整模型", filetypes=[("GGUF 模型", "*.gguf")]
        )
        if name:
            self.load_file(Path(name))

    def load_file(self, path):
        if self.importing:
            return
        self.importing = True
        self.import_origin = self.page, self.selected, self.search.get()
        self.import_btn.configure(state="disabled", text="正在校验…")
        self.status.set("正在校验 GGUF 文件和 SHA-256，请稍候…")
        self._run("import", lambda emit: hall_local.inspect(path))

    def probe(self):
        if "probe" not in self.running:
            self.hardware.set("正在检测显卡…")
            self.probe_btn.configure(state="disabled")
            self._run(
                "probe", lambda emit: asyncio.run(runtime.probe(desktop_settings.runtime_dir()))
            )

    def refresh_catalog(self):
        if "catalog" not in self.running:
            self.catalog_message.set("正在更新模型目录…")
            self.catalog_btn.configure(state="disabled")
            self._run("catalog", lambda emit: asyncio.run(hall_catalog.refresh_online(self.catalog_cache)))

    def refresh(self):
        self.probe()
        if "scan" not in self.running:
            directory = self.directory
            files = self.prefs.files.copy()
            stop = self.stopping
            self.pending_scan = {item.model.path for item in self.catalog.items if item.model}
            for item in self.catalog.items:
                item.tag = ""
            self.scan_message.set("正在查找本机模型…")
            self._run("scan", lambda emit: _scan(directory, files, emit, stop))

    def _run(self, key, fn):
        events = self.events

        def emit(kind, data):
            events.put((key, kind, data))

        def worker():
            try:
                result = fn(emit)
            except InterruptedError:
                emit("error", "已取消")
            except Exception as exc:
                emit(
                    "error",
                    str(exc)
                    if isinstance(exc, ValueError) and str(exc)
                    else "请检查本机环境后重试",
                )
            else:
                emit("done", result)

        self.running.add(key)
        threading.Thread(target=worker, daemon=True).start()

    def refresh_pool_soon(self, *, invalidate=True):
        if self._pool_refresh != float("inf"):
            self._pool_refresh = 0
            if invalidate:
                self._pool_epoch += 1

    def _browse_pool(self):
        self._pool_refresh = monotonic() + 15
        active = self.listing.sharing_digest
        digests = tuple(dict.fromkeys(
            item.digest for item in [self.selected, *self.catalog.items]
            if item.digest and item.digest != active
        ))[:hall_catalog.MAX_MODELS + 64]
        seed = self.share.pool_seed or self.share.seed
        epoch = self._pool_epoch

        async def lookup():
            batches = [digests[i:i + 64] for i in range(0, len(digests), 64)]
            reports = await asyncio.gather(*(public_pool.browse_hall(batch, seed) for batch in batches))
            statuses = {}
            for snapshot, _ in reports:
                statuses.update(snapshot)
            reason = next((error for _, error in reports if error), "")
            return epoch, (statuses, reason)

        self._run("pool", lambda emit: asyncio.run(lookup()))

    def _drain(self):
        while True:
            try:
                key, kind, data = self.events.get_nowait()
            except Empty:
                break
            if key is self.share.job:
                self.share.handle(kind, data)
                continue
            if key is self.share.node:
                self.share.handle_node(kind, data)
                continue
            if kind in ("done", "error"):
                self.running.discard(key)
            if self.stopping.is_set():
                continue
            if kind == "progress":
                if not self.cancel.is_set():
                    self._show_progress(*data)
            elif kind == "scan_status":
                self.scan_message.set(data)
            elif kind == "found":
                model, tag = data
                self.pending_scan.discard(model.path)
                self.catalog.accept(model, tag)
                self._filter()
            elif kind == "text":
                if key is self.chat_job:
                    self._write(data)
            else:
                self._finish(key, kind == "done", data)
        if self.stopping.is_set() and not self._cleanup_pending():
            self.root.destroy()
            return
        if (
            not self.stopping.is_set() and self.page in ("global", "local")
            and "pool" not in self.running
            and monotonic() >= self._pool_refresh
        ):
            self._browse_pool()
        # A stalled stream generates no events. Never leave an old rate on screen.
        if self._speed_expires is not None and monotonic() >= self._speed_expires:
            self.dl_speed.set("下载速度  0 B/s")
            self._speed_expires = None
        self.timer = self.root.after(60, self._drain)

    def _finish(self, key, ok, result):
        if key == "catalog":
            self.catalog_btn.configure(state="normal")
            if ok:
                self.catalog.apply_online(result)
                if (self.page != "downloads"
                        and self.selected not in (*self.catalog.items, *self.catalog.previews)):
                    self.selected = self.catalog.items[0]
                self.catalog_message.set("在线模型目录已更新")
                self._filter()
                self.refresh_pool_soon(invalidate=False)
            else:
                self.catalog_message.set("在线目录更新失败，已保留可用目录")
        elif key == "pool":
            if ok:
                epoch, result = result
                if epoch != self._pool_epoch:
                    return
            statuses, reason = result if ok else ({}, "查询失败")
            active = self.listing.sharing_digest
            if active:
                statuses.pop(active, None)
                if active in self.listing.pool_status:
                    statuses[active] = self.listing.pool_status[active]
            self.listing.pool_reason = reason
            self.listing.pool_status = statuses
            self._render_pool_status()
            self.listing.update_rows(self.rows(), self.selected, self.listing.empty_text, reveal=False)
        elif key == "probe":
            self.gpu = result if ok else None
            self.hardware.set(
                self.gpu.name
                if self.gpu
                else "未检测到可用显卡"
                if ok
                else "显卡检测失败，请检查 Vulkan 运行库"
            )
            self.probe_btn.configure(state="normal")
            self._capacity()
        elif key == "scan":
            if ok:
                for path in self.pending_scan:
                    self.catalog.forget(path)
                self._filter()
                self.refresh_pool_soon(invalidate=False)
                self.scan_message.set(f"已跳过 {result} 个无效文件" if result else "")
            else:
                self.scan_message.set("扫描失败，可手动加载文件")
                self._download_state()
        elif key == "import":
            self.importing = False
            self.import_btn.configure(state="normal", text="＋  加载本地模型")
            if ok:
                self.pending_scan.discard(result.path)
                item = self.catalog.accept(result)
                if self.import_origin == (self.page, self.selected, self.search.get()):
                    self.selected = item
                    self.navigate("local")
                else:
                    self._filter()
                self.prefs.remember(result.path)
                self._save("已加载本机模型并校验 SHA-256。")
                self.refresh_pool_soon(invalidate=False)
            else:
                self.status.set(f"加载失败，{result}")
                self._download_state()
        elif key == "download":
            self.downloading = False
            self._clear_transfer()
            if ok:
                self.pending_scan.discard(result.path)
                self.catalog.accept(result)
                self.prefs.remember(result.path)
                self._save("模型已下载并校验，可在本机模型中查看。")
            else:
                self.dl_status.set(
                    "下载已取消。" if self.cancel.is_set() else f"下载失败，{result}"
                )
                self.status.set(self.dl_status.get())
            self._filter()
        elif key is self.chat_job:
            self.chat_job = None
            self.send_btn.configure(state="normal")
            self.status.set(
                "本机回答完成。"
                if ok
                else result
                if result.startswith("本机模型已变更")
                else "本机试聊失败，请检查 Ollama 是否已启动并安装了该模型。"
            )
            self.probe()

    def _cleanup_pending(self):
        return self.share.job or self.share.node or "download" in self.running

    def close(self):
        self.stopping.set()
        self.cancel.set()
        if self.share.job:
            self.share.stop()
        if self.share.node:
            self.share.node.stop()
        if self.chat_job:
            self.chat_job.set()
        if self._cleanup_pending():
            self.root.withdraw()
        else:
            self.root.after_cancel(self.timer)
            self.root.destroy()
