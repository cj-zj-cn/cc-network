"""Opt-in Windows pairing. Only the Tk thread touches widgets or the clipboard."""

from __future__ import annotations

import asyncio
import socket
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
from .peer_routes import choose_host
from .peer_wire import bind_address, scope

_SAMPLE = "f80eeedb22b52cfaca9e33551d07322e32ebb8a3fc4176c56c047034e6d9cd1a"
_ROUTES = {"direct": "直连", "punch": "UDP 打洞直连", "relay": "CC 加密中继"}
_OFFLINE = "未连接   ·   不监听、不共享"


def _source(digest):
    if digest == _SAMPLE:
        return "参考样本为 Qwen 官方 Qwen2.5-14B-Instruct-GGUF Q4_K_M，b13304 合并"
    return "来源未核实，请向伙伴确认公开版本，自行准备可信的单文件 GGUF"


def _message(error):
    # Don’t expose OS errors, raw native diagnostics or arbitrary peer data.
    if isinstance(error, TimeoutError):
        return "连接、邀请或任务超时。请重建邀请，无法直连时可使用在线 CC 助连节点。"
    if isinstance(error, ConnectionError):
        return "连接或分层进程已中断，未完成的任务已取消。请核对网络和两端显存。"
    if type(error) in (ValueError, PermissionError) and len(error.args) == 1:
        text = str(error)
        if len(text) <= 96 and not text.isascii() and not any(c in text for c in "/\\\n"):
            return text
    return "无法完成操作，请检查本机地址、GGUF、Vulkan 显存和完整的分层运行库。"


class _Activity:
    """One cancellable operation. Keep Tk alive until asyncio.run has joined all work."""

    def __init__(self, events, action, *args):
        self.events = events
        self.loop = self.main = self.session = None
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
            bind, max_pairs=pairs, max_bytes=mib << 20, max_seconds=minutes * 60
        )
        try:
            self.emit("invite", helper.address)
            await asyncio.sleep(minutes * 60)
        finally:
            await helper.close()

    async def connect(self, side, address, helpers, lan, relay, model, cut):
        async with AsyncExitStack() as resources:
            if side == "head":
                owner = await choose_host(address, helpers, allow_relay=relay)
                resources.push_async_callback(owner.close)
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
            try:
                if kind == "confirm":
                    self.session.confirm(value)
                    self.emit("confirmed")
                elif kind == "share":
                    self.session.share(value)
                elif kind == "ask":
                    self.emit("answer", await self.session.ask(value))
            except (RuntimeError, ValueError, OSError) as error:
                message = _message(error)
                if type(error) is RuntimeError:
                    message = "本组已有任务，请等待完成后重试。"
                self.emit("rejected", (kind, message))

        with suppress(RuntimeError):
            self.loop.call_soon_threadsafe(lambda: asyncio.create_task(perform()))


def _addresses():
    found = ["127.0.0.1", "::1"]
    with suppress(OSError):
        for *_, address in socket.getaddrinfo(socket.gethostname(), 0, type=socket.SOCK_DGRAM):
            ip = address[0]
            with suppress(ValueError):
                if scope(ip) != "loopback" and ip not in found:
                    found.append(ip)
    return found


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
            win, "创建者先选择模型，加入者可先粘贴邀请。仅与信任的伙伴组队。"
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
        self.bind_ip = tk.StringVar(parent, "127.0.0.1")
        self.helpers = tk.StringVar(parent)
        self.invite = tk.StringVar(parent)
        self.lan = tk.BooleanVar(parent)
        self.relay = tk.BooleanVar(parent, True)
        label(parent, "01   组队", INK, 17, True).pack(fill="x")
        label(parent, "本机 IP，端口可选   ·   IPv6 用 [地址]:端口", MUTED, 13).pack(
            fill="x", pady=(9, 3)
        )
        self.address = ttk.Combobox(parent, textvariable=self.bind_ip, font=(FONT, -14))
        self.address.configure(postcommand=lambda: self.address.configure(values=_addresses()))
        self.address.pack(fill="x", ipady=1)
        label(parent, "127.0.0.1 仅供自测。0.0.0.0 仅配合公网助连码。", MUTED, 13).pack(
            fill="x", pady=(3, 7)
        )
        label(parent, "创建时可填 1–4 个助连码，用空格分隔", MUTED, 13).pack(fill="x")
        self.helper_entry = ttk.Entry(parent, textvariable=self.helpers, font=(FONT, -14))
        self.helper_entry.pack(fill="x", ipady=1, pady=3)
        row = panel(parent)
        row.pack(fill="x")
        self.network_inputs = [self.address, self.helper_entry]
        for name, variable in [("允许局域网 / 本机", self.lan), ("允许加密中继", self.relay)]:
            check = tk.Checkbutton(
                row, text=name, variable=variable, bg="white", fg=INK, activebackground="white"
            )
            check.pack(side="left", padx=(0, 8))
            self.network_inputs.append(check)
        self.host_btn = button(parent, "A   创建一次性邀请", self._host, True)
        self.host_btn.pack(fill="x", pady=5)
        label(parent, "私发邀请，10 分钟内限用一次", MUTED, 13).pack(fill="x")
        row = panel(parent)
        row.pack(fill="x", pady=4)
        self.copy_btn = button(row, "复制", self._copy)
        self.copy_btn.pack(side="right", padx=(6, 0))
        self.invite_entry = ttk.Entry(
            row, textvariable=self.invite, show="●", width=1, font=(FONT, -14)
        )
        self.invite_entry.pack(fill="x", expand=True, ipady=1, pady=2)
        self.join_btn = button(parent, "B   粘贴邀请后加入", self._join)
        self.join_btn.pack(fill="x")
        area = panel(parent, PAPER, padx=10, pady=6)
        area.pack(fill="x", pady=(10, 0))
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
        for widget in self.network_inputs:
            enable(widget, idle)
        self.invite_entry.configure(state="normal" if idle else "readonly")
        enable(self.join_btn, idle)
        enable(self.assist_btn, idle)
        enable(self.copy_btn, active and self.role in ("head", "assist") and self.invite.get())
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
        value = self.bind_ip.get().strip()
        ip, _ = bind_address(value, wildcard=bool(helpers))
        if ip not in ("0.0.0.0", "::") and scope(ip) != "wan" and not self.lan.get():
            raise ValueError("使用本机或私网地址前，请勾选「允许局域网 / 本机」。")
        return value

    def _host(self):
        helpers = self.helpers.get().strip()
        try:
            address = self._bind(helpers)
        except ValueError as error:
            self.status.set(str(error))
            return
        self.invite.set("")
        self._start("head", address, helpers, self.model, self._cut())

    def _join(self):
        invitation = self.invite.get().strip()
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
            self.status.set(str(error))
            return
        try:
            values = [int(v.get()) for v in (self.limit_pairs, self.limit_mib, self.limit_minutes)]
            if not all(1 <= value <= maximum for value, maximum in zip(values, (128, 65536, 1440))):
                raise ValueError
        except ValueError:
            self.status.set("助连限额为 1–128 组、每组 1–65536 MiB、1–1440 分钟。")
            return
        self.invite.set("")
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
            self.status.set("本地文件已校验。请设置层数并创建邀请，或粘贴邀请加入。")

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
        elif kind == "invite":
            self.invite.set(value)
            if self.role == "assist":
                self.route.set("正在提供 CC 助连")
                self.status.set("助连已开启。复制助连码交给创建者，达到时限或点击停止即关闭。")
            else:
                self.route.set("A   ·   等待伙伴")
                self.status.set("邀请已生成，请复制并私发给伙伴。10 分钟内限用一次。")
        elif kind == "linked":
            route, fingerprint, device = value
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
                if keep else "本次连接或助连已结束，重新连接需要新邀请。"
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
