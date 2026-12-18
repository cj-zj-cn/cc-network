"""Opt-in Windows pairing. Only the Tk thread touches widgets or the clipboard."""

from __future__ import annotations

import asyncio
import errno
import threading
import tkinter as tk
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import filedialog, ttk
from tkinter.scrolledtext import ScrolledText

from . import desktop_settings, peer, runtime
from .desktop import FONT, INK, MUTED, PAPER, TEAL, button, enable, label, panel, size
from .paired import Offer, Paired
from .peer_addresses import local_addresses as _addresses, pick_address
from .peer_helper import parse_helper
from .peer_routes import HelperUnavailable, choose_host
from .peer_wire import scope

_SAMPLE = "f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a"
_ROUTES = {"direct": "直连", "punch": "UDP 打洞直连", "relay": "CC 加密中继"}
_OFFLINE = "未连接   ·   不监听、不共享"
_PORT = 47681


def _source(digest):
    if digest == _SAMPLE:
        return "参考样本为 Qwen 官方 Qwen2.5-14B-Instruct-GGUF Q4_K_M，b13304 合并"
    return "来源未核实，请向伙伴确认公开版本，自行准备可信的单文件 GGUF"


def _message(error):
    # Don’t expose OS errors, raw native diagnostics or arbitrary peer data.
    if isinstance(error, HelperUnavailable):
        return "助连节点暂时无法连接。请确认节点在线，或换用新的助连码。"
    if isinstance(error, OSError) and error.errno in (errno.EADDRINUSE, 10048):
        return "自定义端口已被占用。请在网络设置中恢复自动选择后重试。"
    if isinstance(error, OSError) and error.errno in (errno.EADDRNOTAVAIL, 10049):
        return "网络已变化。请在网络设置中重新检测，再创建邀请。"
    if isinstance(error, OSError) and error.errno in (errno.EACCES, 10013):
        return "访问受限。若更改过端口，请在网络设置中恢复自动选择。"
    if isinstance(error, TimeoutError):
        return "连接、邀请或任务超时。请重建邀请，无法直连时可使用在线 CC 助连节点。"
    if isinstance(error, ConnectionError):
        return "连接或分层进程已中断，未完成的任务已取消。请核对网络和两端显存。"
    if type(error) in (ValueError, PermissionError) and len(error.args) == 1:
        text = str(error)
        if len(text) <= 96 and not text.isascii() and not any(c in text for c in "/\\\n"):
            return text
    return "无法完成操作，请检查网络、模型文件、显存和客户端是否完整。"


class _Activity:
    """One cancellable operation. Keep Tk alive until asyncio.run has joined all work."""

    def __init__(self, events, action, *args):
        self.events = events
        self.loop = self.main = self.session = None
        self.test_order = None
        self.stopping = threading.Event()
        threading.Thread(target=self._run, args=(action, args), daemon=False).start()

    def emit(self, kind, value=None):
        self.events.put((self, kind, value))

    def _run(self, action, args):
        async def run():
            self.loop = asyncio.get_running_loop()
            self.main = asyncio.current_task()
            if not self.stopping.is_set():
                await action(self, *args)

        message = ""
        try:
            asyncio.run(run())
        except asyncio.CancelledError:
            pass
        except Exception as error:
            message = _message(error)
        finally:
            self.emit("end", message)

    def stop(self):
        if not self.stopping.is_set():
            self.stopping.set()
            if self.main:
                with suppress(RuntimeError):
                    self.loop.call_soon_threadsafe(self.main.cancel)

    async def inspect(self, path):
        model = await asyncio.to_thread(desktop_settings.read_model, path)
        gpu = await runtime.probe(desktop_settings.runtime_dir())
        self.emit("model", (model, gpu))

    async def assist(self, bind, pairs, mib, minutes):
        helper = await peer.assist(
            bind,
            max_pairs=pairs,
            max_bytes=mib << 20,
            max_seconds=minutes * 60,
            preferred_port=_PORT,
        )
        try:
            self.emit("port", parse_helper(helper.address)[0][1])
            self.emit("invite", helper.address)
            await asyncio.sleep(minutes * 60)
        finally:
            await helper.close()

    async def connect(self, side, address, helpers, lan, relay, model, cut):
        async with AsyncExitStack() as resources:
            if side == "head":
                owner = await choose_host(address, helpers, allow_relay=relay, preferred_port=_PORT)
                resources.push_async_callback(owner.close)
                self.emit("port", owner.local_address[1])
                self.emit("invite", owner.invite)
                link = await owner.accept()
            else:
                link = await peer.join(address, allow_lan=lan, allow_relay=relay)
            resources.push_async_callback(link.close)
            self.session = Paired(link, side, self.emit, model=model, cut=cut)
            route = f"{_ROUTES[link.route]}   ·   握手往返 {link.rtt_ms:.0f} ms"
            self.emit("linked", (route, link.fingerprint[-20:], link.peer_fingerprint[-20:]))
            await self.session.run()

    def submit(self, kind, value):
        async def perform():
            if kind == "test_ask":
                from .test_chain_inference import run_order

                if self.test_order is not None:
                    return
                self.test_order = asyncio.current_task()
                try:
                    self.emit("answer", await run_order(self, *value))
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    self.emit("rejected", ("ask", _message(error)))
                finally:
                    self.test_order = None
                    self.emit("test_cc_end")
                return
            try:
                session = self.session
                if session is None:
                    raise PermissionError("当前推理路径已结束")
                if kind == "confirm":
                    session.confirm(value)
                    self.emit("confirmed")
                elif kind == "share":
                    session.share(value)
                elif kind == "ask":
                    self.emit("answer", await session.ask(value))
            except (RuntimeError, ValueError, OSError) as error:
                message = _message(error)
                if type(error) is RuntimeError:
                    message = "本组已有任务，请等待完成后重试。"
                self.emit("rejected", (kind, message))

        with suppress(RuntimeError):
            self.loop.call_soon_threadsafe(lambda: asyncio.create_task(perform()))


def open_paired(parent):
    existing = getattr(parent, "_cc_paired", None)
    if existing:
        existing.window.deiconify()
        existing.window.lift()
        return existing
    view = _PairedWindow(parent)
    parent._cc_paired = view
    return view


class _PairedWindow:
    def __init__(self, parent):
        self.window = win = tk.Toplevel(parent)
        win.title("CC Network · 原生双机推理")
        win.geometry("1050x660")
        win.minsize(996, 640)
        win.configure(bg=PAPER)
        win.option_add("*Font", (FONT, -14))
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Destroy>", self._destroyed)
        self.events = SimpleQueue()
        self.network = self.inspection = self.model = self.offer = self.role = None
        self.closing = self.stopping = self.confirming = self.sharing = False
        self.ready = self.busy = False
        self.capacity = 0
        self._quota_answer = None
        self.route = tk.StringVar(win, _OFFLINE)
        self.status = tk.StringVar(
            win, "创建邀请前先选择模型。收到邀请可直接加入。请只与信任的伙伴组队。"
        )
        head = panel(win, INK, padx=20, pady=10)
        head.pack(fill="x")
        label(head, "原生双机推理", "white", 20, True).pack(side="left")
        label(head, self.route, "#a6e2d8", 14).pack(side="left", padx=25)
        self.stop_btn = button(head, "停止并断开", self.stop)
        self.stop_btn.pack(side="right")
        label(win, self.status, TEAL, 14, True, width=1).pack(
            side="bottom", fill="x", padx=20, pady=9
        )
        left = panel(win, padx=15, pady=12, width=350)
        left.pack(side="left", fill="y", padx=(16, 12), pady=(14, 0))
        left.pack_propagate(False)
        right = panel(win, padx=16, pady=12)
        right.pack(side="left", fill="both", expand=True, padx=(0, 16), pady=(14, 0))
        self._connection(left)
        self._workspace(right)
        self.cut.trace_add("write", lambda *_: self._render())
        self._render()
        self.timer = win.after(40, self._drain)

    def _connection(self, parent):
        self.bind_ip = tk.StringVar(parent)
        self.port = tk.StringVar(parent, str(_PORT))
        self.helpers = tk.StringVar(parent)
        self.invite = tk.StringVar(parent)
        self.lan = tk.BooleanVar(parent)
        self.relay = tk.BooleanVar(parent, True)
        self.network_hint = tk.StringVar(parent)
        self.network_inputs = []
        self._manual_ip = ""
        self._advanced = False
        row = panel(parent)
        row.pack(fill="x")
        label(row, "01   组队", INK, 17, True).pack(side="left")
        self.settings_btn = button(row, "网络设置", self._toggle_settings)
        self.settings_btn.pack(side="right")
        row = panel(parent)
        row.pack(fill="x", pady=(7, 5))
        for title, local in [("异地组队", False), ("同一局域网", True)]:
            radio = tk.Radiobutton(
                row,
                text=title,
                variable=self.lan,
                value=local,
                bg="white",
                fg=INK,
                activebackground="white",
                selectcolor="white",
                highlightthickness=0,
            )
            radio.pack(side="left", padx=(0, 12))
            self.network_inputs.append(radio)
        self.normal = main = panel(parent)
        main.pack(fill="x")
        info = panel(main, PAPER, padx=10, pady=7)
        info.pack(fill="x")
        label(info, self.network_hint, TEAL, 13, True, wraplength=295, height=2).pack(fill="x")
        label(main, "我来创建", INK, 16, True).pack(fill="x", pady=(12, 2))
        label(main, "先在右侧选模型，再把邀请私发给伙伴。", MUTED, 13).pack(fill="x")
        label(main, "有助连码时粘贴到这里", MUTED, 13).pack(fill="x", pady=(6, 2))
        self.helper_entry = ttk.Entry(main, textvariable=self.helpers, show="●", font=(FONT, -14))
        self.helper_entry.pack(fill="x", ipady=2)
        self.network_inputs.append(self.helper_entry)
        self.host_btn = button(main, "创建一次性邀请", self._host, True)
        self.host_btn.pack(fill="x", pady=(6, 0))
        self.invite_title = tk.StringVar(parent, "我有邀请")
        label(main, self.invite_title, INK, 16, True).pack(fill="x", pady=(14, 2))
        self.join_tip = tk.StringVar(parent, "粘贴伙伴的邀请，或直接从剪贴板加入。")
        label(main, self.join_tip, MUTED, 13).pack(fill="x")
        row = panel(main)
        row.pack(fill="x", pady=5)
        self.copy_btn = button(row, "复制邀请", self._copy, True)
        self.invite_entry = ttk.Entry(
            row, textvariable=self.invite, show="●", width=1, font=(FONT, -14)
        )
        self.invite_entry.pack(fill="x", expand=True, ipady=1, pady=2)
        self.join_btn = button(main, "粘贴邀请并加入", self._join)
        self.join_btn.pack(fill="x")
        self.validity = tk.StringVar(parent)
        label(main, self.validity, MUTED, 13).pack(fill="x", pady=6)
        self.settings = area = panel(parent)
        label(area, "本机 IP   ·   默认自动选择", INK, 14, True).pack(fill="x")
        self.address = ttk.Combobox(
            area, textvariable=self.bind_ip, font=(FONT, -14), state="readonly"
        )
        self.address.bind("<<ComboboxSelected>>", self._selected_address)
        self.address.pack(fill="x", ipady=1, pady=4)
        label(area, "127.0.0.1 和 ::1 仅用于本机自测。", MUTED, 13).pack(fill="x")
        row = panel(area)
        row.pack(fill="x", pady=5)
        label(row, "UDP 端口", INK, 14, True).pack(side="left")
        self.port_box = ttk.Entry(row, textvariable=self.port, width=7, font=(FONT, -14))
        self.port_box.pack(side="left", padx=8)
        self.reset_btn = button(row, "恢复自动选择", self._reset_network)
        self.reset_btn.pack(side="right")
        label(area, f"推荐 {_PORT}，占用时自动换端口。", MUTED, 13).pack(fill="x")
        check = tk.Checkbutton(
            area,
            text="直连失败时允许加密中继",
            variable=self.relay,
            bg="white",
            fg=INK,
            activebackground="white",
        )
        check.pack(anchor="w", pady=5)
        self.network_inputs.extend([self.port_box, self.reset_btn, check])
        area = panel(area, PAPER, padx=10, pady=9)
        area.pack(fill="x", pady=(6, 0))
        label(area, "自愿提供 CC 助连", INK, 15, True).pack(fill="x")
        label(area, "仅协助会合和转发密文，不加入推理。", MUTED, 13).pack(fill="x")
        self.limit_pairs = tk.StringVar(parent, "8")
        self.limit_mib = tk.StringVar(parent, "256")
        self.limit_minutes = tk.StringVar(parent, "60")
        row = panel(area, PAPER)
        row.pack(fill="x", pady=5)
        for text, var in [
            ("并发组", self.limit_pairs),
            ("每组 MiB", self.limit_mib),
            ("分钟", self.limit_minutes),
        ]:
            box = ttk.Entry(row, width=4, textvariable=var, font=(FONT, -13))
            box.pack(side="left")
            self.network_inputs.append(box)
            label(row, text, MUTED, 12).pack(side="left", padx=(2, 7))
        self.assist_btn = button(area, "开启助连并生成助连码", self._assist)
        self.assist_btn.pack(fill="x")
        self.lan.trace_add("write", self._switch_network)
        self.helpers.trace_add("write", self._helper_changed)
        self._refresh_addresses()

    def _toggle_settings(self):
        self._advanced = not self._advanced
        if self._advanced:
            self._refresh_addresses()
            self.normal.pack_forget()
            self.settings.pack(fill="x")
            self.settings_btn.configure(text="返回组队")
        else:
            self.settings.pack_forget()
            self.normal.pack(fill="x")
            self.settings_btn.configure(text="网络设置")
            self._network_hint()

    def _selected_address(self, _event):
        self._manual_ip = self.bind_ip.get()
        self._network_hint()

    def _reset_network(self):
        self._manual_ip = ""
        self.port.set(str(_PORT))
        self.bind_ip.set("")
        self._refresh_addresses()
        self.status.set("已重新检测网络并恢复推荐端口。")

    def _switch_network(self, *_):
        self._manual_ip = ""
        self._refresh_addresses()
        if self.model:
            self._model_status()

    def _helper_changed(self, *_):
        self._network_hint()
        if self.model and not self.network:
            self._model_status()

    def _refresh_addresses(self):
        local = self.lan.get()
        addresses = _addresses()
        mode = "lan" if local else "wan"
        choices = [ip for ip in addresses if scope(ip) == mode]
        selected = pick_address(addresses, mode)
        if local:
            choices += ["127.0.0.1", "::1"]
            if self.bind_ip.get() in ("127.0.0.1", "::1"):
                selected = self.bind_ip.get()
        if self._manual_ip in choices:
            selected = self._manual_ip
        elif not local and not selected:
            # Display the real network adapter, never issue a private Internet invitation.
            selected = pick_address(addresses, "lan")
            choices = [ip for ip in addresses if scope(ip) == "lan"]
        self.address.configure(values=choices)
        self.bind_ip.set(selected or "")
        self._network_hint()

    def _network_hint(self):
        ip = self.bind_ip.get()
        if self.helpers.get().strip():
            text = "已填助连码。程序会自动选择发出连接的网卡，优先尝试直连。"
        elif self.lan.get():
            if not ip:
                text = "未检测到局域网。请连接同一网络，再重新检测。"
            elif scope(ip) == "loopback":
                text = "本机自测模式。其他电脑无法加入。"
            else:
                text = "已自动选择局域网。请让伙伴连接同一个网络。"
        elif ip and scope(ip) == "wan":
            text = "已自动选择公网地址。直连失败时，可用助连码重试。"
        else:
            text = "异地创建需要助连码，也可让伙伴创建。收到邀请可直接加入。"
        self.network_hint.set(text)

    def _workspace(self, parent):
        self.fingerprint = tk.StringVar(parent)
        self.code = tk.StringVar(parent)
        self.peer_id = tk.StringVar(parent)
        self.cut = tk.StringVar(parent, "18")
        self.local = tk.StringVar(parent, "选择本机 Qwen2 系列单文件 GGUF")
        self.digest = tk.StringVar(parent)
        self.expected = tk.StringVar(parent)
        self.source = tk.StringVar(parent, "双方准备相同文件，不传输权重。")
        self.allocation = tk.StringVar(parent)
        self.estimate = tk.StringVar(parent)
        row = panel(parent)
        row.pack(fill="x")
        label(row, "02   私下核对配对指纹", INK, 17, True).pack(side="left")
        label(row, self.peer_id, MUTED, 13).pack(side="right")
        row = panel(parent)
        row.pack(fill="x", pady=6)
        tk.Label(
            row,
            textvariable=self.fingerprint,
            width=21,
            anchor="w",
            bg="white",
            fg=TEAL,
            font=("Consolas", -16, "bold"),
        ).pack(side="left")
        self.confirm_btn = button(row, "确认伙伴", self._confirm)
        self.confirm_btn.pack(side="right")
        self.code_entry = ttk.Entry(row, textvariable=self.code, width=21, font=("Consolas", -16))
        self.code_entry.pack(side="left", fill="x", expand=True, padx=8, ipady=3)
        label(parent, "两端显示相同的 20 位指纹。请从伙伴处获取并在右侧输入。", MUTED, 13).pack(
            fill="x"
        )
        row = panel(parent)
        row.pack(fill="x", pady=(13, 5))
        label(row, "03   本地模型与层段", INK, 17, True).pack(side="left")
        self.choose_btn = button(row, "选择 GGUF", self._choose)
        self.choose_btn.pack(side="right")
        self.cut_box = ttk.Spinbox(
            row, textvariable=self.cut, from_=1, to=511, width=5, font=(FONT, -14)
        )
        self.cut_box.pack(side="right", padx=(6, 12))
        label(row, "A 承担前几层", MUTED, 13).pack(side="right")
        label(parent, self.local, INK, 14, True, width=1).pack(fill="x")
        for text, variable in [("本机 SHA-256", self.digest), ("约定 SHA-256", self.expected)]:
            row = panel(parent)
            row.pack(fill="x", pady=(3, 0))
            label(row, text, MUTED, 13).pack(side="left", padx=(0, 6))
            ttk.Entry(
                row, textvariable=variable, state="readonly", width=1, font=("Consolas", -13)
            ).pack(fill="x", expand=True)
        label(parent, self.source, MUTED, 13, width=1).pack(fill="x", pady=(4, 6))
        box = panel(parent, PAPER, padx=10, pady=7)
        box.pack(fill="x")
        self.share_btn = button(box, "确认共享显卡", self._share, True)
        self.share_btn.pack(side="right")
        label(box, self.allocation, TEAL, 14, True, width=1).pack(fill="x")
        label(box, self.estimate, MUTED, 13, width=1).pack(fill="x")
        label(
            parent,
            "伙伴可能接触输入、输出和中间数据。每次授权最多 30 分钟、32 次提问，可随时断开。",
            "#865323",
            13,
        ).pack(fill="x", pady=(6, 10))
        label(parent, "04   双机提问     ·     每次独立，双方轮流使用", INK, 16, True).pack(
            fill="x"
        )
        row = panel(parent)
        row.pack(side="bottom", fill="x", pady=(8, 0))
        self.ask_btn = button(row, "提问", self._ask, True)
        self.ask_btn.pack(side="right", padx=(8, 0))
        self.prompt = tk.Text(row, height=2, width=1, wrap="word", font=(FONT, -15), bd=1)
        self.prompt.pack(fill="x", expand=True)
        self.prompt.bind("<Control-Return>", self._ask)
        self.output = ScrolledText(
            parent,
            height=3,
            width=1,
            state="disabled",
            wrap="word",
            font=(FONT, -15),
            bg=PAPER,
            fg=INK,
            bd=0,
            padx=8,
            pady=5,
        )
        self.output.pack(fill="both", expand=True, pady=(6, 0))

    def _choose(self):
        path = filedialog.askopenfilename(
            parent=self.window, title="选择本机 GGUF", filetypes=[("GGUF", "*.gguf"), ("全部", "*")]
        )
        if path:
            self.select(Path(path))

    def select(self, path):
        if self.inspection or self.sharing or self.closing or self.role in ("assist", "head"):
            return
        self.model = None
        self.digest.set("")
        self.local.set("正在读取本机文件并检测 Vulkan…")
        self.inspection = _Activity(self.events, _Activity.inspect, Path(path))
        self.status.set("正在核验完整 SHA-256，大文件需要一些时间…")
        self._render()

    def _cut(self):
        value = self.cut.get()
        return int(value) if len(value) <= 3 and value.isdecimal() else 0

    def _plan(self):
        if self.offer:
            return self.offer
        if self.model and self.role != "tail":
            with suppress(ValueError):
                return Offer.local(self.model, self._cut())
        return None

    def _render(self):
        idle = not self.network and not self.inspection and not self.closing
        active = bool(self.network or self.inspection) and not self.stopping
        enable(self.stop_btn, active)
        enable(self.settings_btn, idle)
        self.address.configure(state="readonly" if idle else "disabled")
        self.validity.set(
            "助连码可在本次服务期间重复使用。"
            if self.role == "assist"
            else "邀请 10 分钟内有效，只能使用一次。"
        )
        for widget in self.network_inputs:
            enable(widget, idle)
        self.invite_entry.configure(state="normal" if idle else "readonly")
        enable(self.join_btn, idle)
        enable(self.assist_btn, idle)
        offering = active and self.role in ("head", "assist") and self.invite.get()
        enable(self.copy_btn, offering)
        if offering:
            helper = self.role == "assist"
            self.invite_title.set("分享助连码" if helper else "邀请伙伴")
            self.copy_btn.configure(text="复制助连码" if helper else "复制邀请")
            self.copy_btn.pack(side="right", before=self.invite_entry, padx=(6, 0))
        else:
            self.copy_btn.pack_forget()
            self.invite_title.set("我有邀请" if idle else "组队进度")
        enable(self.cut_box, idle)
        enable(
            self.choose_btn,
            idle or (self.role == "tail" and not self.inspection and not self.sharing and active),
        )
        confirm = active and self.fingerprint.get() and not self.confirming
        enable(self.confirm_btn, confirm)
        enable(self.code_entry, confirm)
        plan = self._plan()
        fits = False
        if plan:
            count = plan.count(self.role != "tail")
            self.allocation.set(
                f"A  第 1–{plan.cut} 层    →    B  第 {plan.cut + 1}–{plan.layers} 层"
                f"    ·    文件 {size(plan.size_bytes)}"
            )
            self.estimate.set(f"B 预计需 {size(plan.tail_bytes)} 显存，需核对本机模型")
            if self.model:
                try:
                    plan.check(self.model)
                except ValueError:
                    self.estimate.set("两端 GGUF 不符，请重选本机文件")
                else:
                    fits = count <= self.capacity
                    memory = self.model.overhead_bytes + count * max(self.model.layer_bytes)
                    self.estimate.set(
                        f"本机预计 {size(memory)} 显存，最多约 {self.capacity} 层"
                        + ("  ·  显存不足" if not fits else "  ·  需试算")
                    )
        else:
            self.allocation.set("双方需各承担至少一层，等待有效分配")
            self.estimate.set(f"本机预计最多 {self.capacity} 层" if self.model else "尚未检测显卡")
        enable(self.host_btn, idle and fits)
        enable(
            self.share_btn,
            active and self.offer and fits and not self.sharing and not self.inspection,
        )
        enable(self.ask_btn, active and self.ready and not self.busy)

    def _bind(self, helpers=""):
        local = self.lan.get()
        if self.bind_ip.get() in ("127.0.0.1", "::1") and not local:
            raise ValueError("本机自测请先选择「同一局域网」，再到网络设置选择自测地址。")
        self._refresh_addresses()
        ip = self.bind_ip.get()
        raw = self.port.get().strip() or str(_PORT)
        if (
            not raw.isascii()
            or not raw.isdecimal()
            or len(raw) > 5
            or not 1024 <= int(raw) <= 65535
        ):
            raise ValueError("端口应为 1024 到 65535 之间的整数，请到网络设置恢复自动选择。")
        if helpers:
            codes = helpers.replace(",", " ").replace("，", " ").split()
            if len(helpers) > 1024 or not 1 <= len(codes) <= 4:
                raise ValueError("请粘贴 1 到 4 个助连码，用空格隔开。")
            try:
                contacts = [parse_helper(code)[0][0] for code in codes]
            except ValueError:
                raise ValueError("这里需要 CC-H1 助连码。收到 CC-P1 邀请请直接加入。") from None
            if len({":" in host for host in contacts}) != 1:
                raise ValueError("这些助连码使用不同网络类型，请先只留一个助连码。")
            if local:
                if not ip or any(scope(host) != scope(ip) for host in contacts):
                    raise ValueError("请使用同一局域网的助连码，公网助连码请切换到异地组队。")
                family = 6 if ":" in contacts[0] else 4
                if (":" in ip) != (family == 6):
                    ip = pick_address(list(self.address["values"]), scope(ip), family)
                    if not ip:
                        raise ValueError("当前网络不支持此助连码，请换一个。")
            else:
                if any(scope(host) != "wan" for host in contacts):
                    raise ValueError("异地组队不能使用局域网或本机助连码。请联系公网助连节点。")
                # Only an authenticated rendezvous may use automatic outbound routing.
                ip = "::" if ":" in contacts[0] else "0.0.0.0"
        elif local and not ip:
            raise ValueError("未检测到局域网，请连接同一网络后重试。")
        elif not local and (not ip or scope(ip) != "wan"):
            raise ValueError("此网络没有可直接使用的公网地址。请粘贴助连码，或让伙伴创建邀请。")
        if int(raw) == _PORT:
            return ip
        return f"[{ip}]:{int(raw)}" if ":" in ip else f"{ip}:{int(raw)}"

    def _host(self):
        helpers = self.helpers.get().strip()
        try:
            address = self._bind(helpers)
        except ValueError as error:
            self.status.set(str(error))
            if not helpers:
                self.helper_entry.focus_set()
            return
        self.invite.set("")
        self._start("head", address, helpers, self.model, self._cut())

    def _join(self):
        invitation = self.invite.get().strip()
        if not invitation:
            try:
                invitation = self.window.clipboard_get().strip()
            except tk.TclError:
                invitation = ""
        if invitation.startswith("CC-H1."):
            self.status.set("这是助连码。创建者可粘贴到上方助连码框。加入请使用伙伴的 CC-P1 邀请。")
            return
        try:
            network = peer.invitation_scope(invitation)
        except ValueError:
            self.status.set("未找到完整邀请。请复制伙伴发来的 CC-P1 开头的邀请，再点加入。")
            return
        except PermissionError as error:
            self.status.set(str(error))
            return
        if network != "wan" and not self.lan.get():
            self.status.set("这是本机或局域网邀请。确认在同一网络后，选择「同一局域网」再加入。")
            return
        if network == "wan" and self.lan.get():
            self.status.set("这是公网邀请。请切换到「异地组队」再加入。")
            return
        self.invite.set("")
        self._start("tail", invitation, "", None, None)

    def _start(self, side, address, helpers, model, cut):
        self._set_output("")
        self.role = side
        self.status.set("正在寻找可达路径，优先直连…")
        self.network = _Activity(
            self.events,
            _Activity.connect,
            side,
            address,
            helpers,
            self.lan.get(),
            self.relay.get(),
            model,
            cut,
        )
        self._render()

    def _assist(self):
        try:
            bind = self._bind()
        except ValueError as error:
            self.status.set(
                "提供公网助连需要可达的公网地址。你仍可返回组队，使用别人的邀请或助连码。"
                if "公网地址" in str(error)
                else str(error)
            )
            return
        try:
            values = [int(v.get()) for v in (self.limit_pairs, self.limit_mib, self.limit_minutes)]
            if not all(1 <= value <= maximum for value, maximum in zip(values, (128, 65536, 1440))):
                raise ValueError
        except ValueError:
            self.status.set("助连限额为 1–128 组、每组 1–65536 MiB、1–1440 分钟。")
            return
        self.invite.set("")
        if self._advanced:
            self._toggle_settings()
        self.role = "assist"
        self.status.set("正在开启 CC 助连…")
        self.network = _Activity(self.events, _Activity.assist, bind, *values)
        self._render()

    def _copy(self):
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append(self.invite.get())
            self.status.set("已复制，请私下发送。请注意系统剪贴板历史。")
        except tk.TclError:
            self.status.set("复制失败，请重试。")

    def _confirm(self):
        self.confirming = True
        self.network.submit("confirm", self.code.get())
        self._render()

    def _share(self):
        self.sharing = True
        self.status.set("已授权，正在复核文件、运行库和显存，等待伙伴共享…")
        self.network.submit("share", self.model)
        self._render()

    def _ask(self, event=None):
        if self.ready and not self.busy and not self.stopping:
            self.busy = True
            self.network.submit("ask", self.prompt.get("1.0", "end").strip())
            self.status.set("正在提交问题…")
            self._render()
        return "break"

    def _model_status(self):
        if self.offer and self.model:
            try:
                self.offer.check(self.model)
            except ValueError as error:
                self.status.set(str(error))
                return
            self.status.set("模型摘要一致。核对分配和显存后，请双方分别确认共享。")
        elif self.offer:
            self.status.set("请按约定的 SHA-256 选择本机文件，再确认共享。")
        elif self.model:
            ip = self.bind_ip.get()
            if (
                not self.lan.get()
                and not self.helpers.get().strip()
                and (not ip or scope(ip) != "wan")
            ):
                self.status.set(
                    "模型已校验。异地创建请先填助连码，或让伙伴创建邀请。同一网络请点「同一局域网」。"
                )
            elif self.lan.get() and not ip:
                self.status.set("模型已校验。请先连接局域网，再创建邀请。")
            else:
                self.status.set("模型已校验，已按显存预选层数。核对后即可创建邀请。")

    def _set_output(self, value):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("end", value)
        self.output.configure(state="disabled")

    def _handle(self, kind, value):
        if kind == "model":
            self.model, gpu = value
            m = self.model
            self.digest.set(m.digest)
            self.local.set(
                f"{m.name[:36]}   ·   {m.quantization}   ·   {m.layers} 层   ·   {size(m.size_bytes)}"
            )
            self.capacity = m.capacity(gpu.free_bytes) if gpu else 0
            self.cut_box.configure(to=m.layers - 1)
            if not self.offer:
                self.source.set(_source(m.digest))
                self.cut.set(str(min(18, m.layers - 1, max(1, self.capacity))))
            self._model_status()
            if m.context < 2048 or not self.capacity:
                self.status.set("本机不满足 2048 上下文或 Vulkan 显存要求，无法共享。")
        elif kind == "port":
            extra = (
                "，推荐端口被占用，已自动切换"
                if (value != _PORT and self.port.get().strip() in ("", str(_PORT)))
                else ""
            )
            self.network_hint.set(f"已使用 UDP {value}{extra}。无需把端口发给伙伴。")
        elif kind == "invite":
            self.invite.set(value)
            if self.role == "assist":
                self.join_tip.set("助连码已生成，请复制给创建者。")
                self.route.set("正在提供 CC 助连")
                self.status.set("助连已开启。复制助连码交给创建者，达到时限或点击停止即关闭。")
            else:
                self.join_tip.set("邀请已生成，请复制并私发给伙伴。")
                self.route.set("A   ·   等待伙伴")
                self.status.set("邀请已生成，请复制并私发给伙伴。10 分钟内限用一次。")
        elif kind == "linked":
            route, fingerprint, device = value
            self.join_tip.set("连接已建立，请在右侧核对配对指纹。")
            self.route.set(("A   ·   " if self.role == "head" else "B   ·   ") + route)
            self.fingerprint.set(fingerprint)
            self.peer_id.set(f"伙伴设备  …{device}")
            self.invite.set("")
            self.status.set("已连接，请通过可信渠道核对并输入伙伴显示的 20 位配对指纹。")
        elif kind == "confirmed":
            self.code.set("")
            self.status.set("已确认，等待伙伴核对指纹…")
        elif kind == "offer":
            self.offer = value
            self.expected.set(value.digest)
            self.source.set(_source(value.digest))
            self.cut.set(str(value.cut))
            self._model_status()
        elif kind == "loading":
            self.status.set("正在复核两端授权并加载分层引擎，试算成功后方可提问…")
        elif kind == "ready":
            self.ready = True
            self.join_tip.set("已完成组队，双方可以轮流提问。")
            self.status.set("双端试算通过。上下文 2048，每次最多生成 256 个 Token。")
        elif kind == "busy":
            self.busy = True
            self.status.set("双机正在推理，请等待当前回答完成。")
        elif kind == "idle":
            self.busy = False
            self.status.set("当前任务结束，可以继续提问。")
        elif kind == "answer":
            self._set_output(value or "模型未返回文字。")
            self.status.set("回答已返回。")
        elif kind == "quota":
            self._quota_answer = value
        elif kind == "rejected":
            action, message = value
            if action == "confirm":
                self.confirming = False
            elif action == "share":
                self.sharing = False
            else:
                self.busy = False
            self.status.set(message)

    def _end(self, activity, message):
        if activity is self.inspection:
            self.inspection = None
            if not self.model:
                self.local.set("未选择可用的 GGUF")
        elif activity is self.network:
            self.network = self.role = self.offer = None
            self.join_tip.set("粘贴伙伴的邀请，或直接从剪贴板加入。")
            self._network_hint()
            self.route.set(_OFFLINE)
            for var in (self.invite, self.code, self.fingerprint, self.peer_id, self.expected):
                var.set("")
            self.prompt.delete("1.0", "end")
            keep = not message and not self.stopping and self._quota_answer is not None
            self._set_output((self._quota_answer or "模型未返回文字。") if keep else "")
            self._quota_answer = None
            self.source.set(_source(self.model.digest) if self.model else "尚未选择模型")
            self.confirming = self.sharing = self.busy = self.ready = False
            self.status.set(
                "已达到提问次数上限，显卡已释放。最后一条回答保留至下次连接或关闭窗口。"
                if keep
                else "本次连接或助连已结束，重新连接需要新邀请。"
            )
        if message:
            self.status.set(message)
        if not self.network and not self.inspection:
            if self.stopping:
                self.status.set("已停止，连接和本机资源已释放。")
            self.stopping = False

    def _drain(self):
        changed = False
        while True:
            try:
                activity, kind, value = self.events.get_nowait()
            except Empty:
                break
            changed = True
            if kind == "end":
                self._end(activity, value)
            elif not self.stopping and activity in (self.network, self.inspection):
                self._handle(kind, value)
        if self.closing and not self.network and not self.inspection:
            self.window.destroy()
            return
        if changed:
            self._render()
        self.timer = self.window.after(40, self._drain)

    def stop(self):
        self.stopping = True
        self.status.set("正在撤销授权并释放资源…")
        for activity in (self.network, self.inspection):
            if activity:
                activity.stop()
        self._render()

    def close(self):
        if self.closing:
            return
        self.closing = True
        if not self.network and not self.inspection:
            self.window.destroy()
        else:
            self.stop()

    def _destroyed(self, event):
        if event.widget is self.window:
            self.window.after_cancel(self.timer)
            self.window.master._cc_paired = None
            for activity in (self.network, self.inspection):
                if activity:
                    activity.stop()
