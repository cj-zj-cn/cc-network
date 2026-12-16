"""Public model participation and optional volunteer discovery in the Windows hall."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from time import monotonic
import tkinter as tk

from . import (
    desktop_settings,
    hall_local,
    pool_bootstrap,
    pool_discovery,
    pool_exchange,
    pool_node,
    pool_upnp,
    runtime,
)
from .hall_widgets import FONT, INK, MINT, MUTED, PALE, PAPER, TEAL, action, box, label
from .paired import Paired
from .paired_ui import _Activity, _ROUTES
from .peer_addresses import local_addresses, pick_address


_RENEW_INTERVAL = 240


@asynccontextmanager
async def _discover(job, helper):
    def report(kind, message):
        job.emit(kind, (message, len(discovery.snapshot())))

    async def supervise():
        delay = 1
        while True:
            try:
                await discovery.run()
            except Exception:
                # run() clears its snapshot and drains probes on exit. Reuse the
                # same reader so matching can resume without disturbing a link.
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from None
            job.emit("discovery", ("CC 节点发现暂时中断，将自动重试。", 0))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)

    discovery = pool_bootstrap.Discovery(helper, report)
    task = asyncio.create_task(supervise())
    try:
        yield discovery
    finally:
        task.cancel()
        await asyncio.wait([task])
        if not task.cancelled():
            task.result()


async def _contribute(job, model, percent, relay, seed, auto, discovery):
    try:
        await _share(job, model, percent, relay, seed, auto, discovery)
    except pool_upnp.MappingError as exc:
        raise ValueError(str(exc)) from None


async def _share(job, model, percent, relay, seed, auto, discovery):
    gpu = await runtime.probe(desktop_settings.runtime_dir())
    capacity = hall_local.capacity(model, gpu.free_bytes, percent) if gpu else 0
    if not capacity or gpu.device != "Vulkan0":
        raise ValueError("显存预算不足一层，或未检测到 Vulkan 显卡。请调整后重试。")

    async with AsyncExitStack() as resources:
        helper = lease = None
        if auto and not seed:
            job.emit("checking")
            try:
                helper, lease = await resources.enter_async_context(
                    _service(SharePanel.start_node, True, relay, sharing=True)
                )
            except pool_upnp.CleanupError:
                raise
            except ValueError as exc:
                if job.stopping.is_set() or asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from None
                job.emit("outbound", str(exc))
            else:
                seed = helper.local_seed
                job.emit("automatic", (helper, lease is not None))
        if job.stopping.is_set():
            return
        # A standalone service owns its socket and discovery on a separate loop.
        # Matching only reads snapshots and uses the immutable local seed.
        if discovery is None:
            discovery = await resources.enter_async_context(_discover(job, helper))
        job.emit("capacity", capacity)
        activity = _match(job, model, percent, relay, discovery, seed, capacity)
        await _supervise(lease, activity, job, resources)


async def _match(job, model, percent, relay, discovery, seed, capacity):
    link, side = await pool_discovery.find_live(
        discovery, seed, model.digest, model.layers, capacity, relay
    )
    try:
        job.session = Paired.pool(link, side, job.emit, model, percent)
        route = f"{_ROUTES[link.route]}   ·   握手往返 {link.rtt_ms:.0f} ms"
        job.emit("linked", (side, route))
        await job.session.run()
    except TimeoutError:
        raise ValueError("推理任务或共享会话已超时，请重新加入。") from None
    finally:
        await link.close()


async def _volunteer(job, start, upnp, relay):
    started = False
    try:
        async with (
            _service(start, upnp, relay) as (helper, lease),
            _discover(job, helper) as discovery,
        ):
            started = True
            job.emit("online", (helper, lease is not None, discovery))
            while True:
                await asyncio.sleep(_RENEW_INTERVAL)
                if lease:
                    await lease.renew()
    except pool_upnp.MappingError as exc:
        message = str(exc)
        if not started and not isinstance(exc, pool_upnp.CleanupError):
            message = f"{message} 仍可点「开始共享」主动连接其他节点。"
        raise ValueError(message) from None


async def _supervise(lease, activity, job, resources):
    if lease is None:
        return await activity
    task = asyncio.create_task(activity)
    try:
        while True:
            done, _ = await asyncio.wait([task], timeout=_RENEW_INTERVAL)
            if done:
                return await task
            try:
                await lease.renew()
            except pool_upnp.MappingError as exc:
                if asyncio.current_task().cancelling():
                    raise asyncio.CancelledError from None
                if job.session is None:
                    # Retire pending registrations before discovery and the lease.
                    # The outer stack propagates any more serious cleanup warning.
                    raise
                # An existing direct link or another relay can outlive our listener.
                message = str(exc)
                try:
                    await resources.aclose()
                except pool_upnp.CleanupError as cleanup:
                    if asyncio.current_task().cancelling():
                        raise
                    message = str(cleanup)
                job.emit("offline", message)
                return await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
async def _service(start, upnp, relay, *, sharing=False):
    async with AsyncExitStack() as sockets:
        helper = None

        async def prepare(lan_ip, public_ip):
            nonlocal helper
            try:
                helper = await pool_node.serve(lan_ip, public_ip, allow_relay=relay)
            except ValueError:
                raise ValueError("本机无法启动发现服务，请检查节点身份。") from None
            sockets.push_async_callback(helper.close)

        # Keep the bound socket until verification and removal have finished.
        addresses = local_addresses()
        use_router = upnp and not pick_address(addresses, "wan", 4)
        ipv6 = pick_address(addresses, "wan", 6)
        if use_router and sharing and not relay:
            if not ipv6:
                raise ValueError("通过路由器提供发现服务并共享算力需要允许中继。")
            use_router = False
        if use_router:
            # Shared-space IPv4 is deliberately absent from the peer list.
            # Only fall back during setup, after the failed lease is gone.
            try:
                lease = await sockets.enter_async_context(pool_upnp.mapping(prepare=prepare))
            except pool_upnp.CleanupError:
                raise
            except pool_upnp.MappingError:
                if not ipv6 or asyncio.current_task().cancelling():
                    raise
                await sockets.aclose()
            else:
                yield helper, lease
                return
        try:
            helper = await start(allow_relay=relay)
        except OSError:
            raise ValueError("发现服务未能绑定本机地址和 UDP 47681，请确认端口可用。") from None
        sockets.push_async_callback(helper.close)
        yield helper, None


def _service_mode(helper, mapped):
    if mapped:
        return "UPnP 临时映射已验证"
    if ":" in helper.local_seed[0][0]:
        return "已绑定公网 IPv6，对端也需要 IPv6"
    return "已绑定公网网卡"


def _check(parent, text, variable):
    control = tk.Checkbutton(
        parent,
        text=text,
        variable=variable,
        bg=parent["bg"],
        fg=INK,
        activebackground=parent["bg"],
        font=(FONT, -13),
        bd=0,
    )
    control.pack(anchor="w", pady=3)
    return control


class SharePanel:
    def __init__(self, hall):
        self.hall = hall
        self.job = self.model = self.last_answer = None
        self.node = self.helper = self.seed = None
        self.discovery = self.last_discovery = None
        self.waiting = self.busy = self.ready = False
        self.loaded = 0
        self.page = area = box(hall.content, padx=20, pady=15)
        self.title = tk.StringVar(area)
        self.progress = tk.StringVar(area)
        self.detail = tk.StringVar(area)
        self.relay = tk.BooleanVar(area, True)
        self.upnp = hall.public_node
        self.node_message = tk.StringVar(area)
        self.volunteer_status = tk.StringVar(
            area, "未单独启动    ·    点击「开始共享」可自动提供发现服务"
        )
        label(area, self.title, 20, INK, True, width=1).pack(fill="x", pady=(0, 10))
        banner = box(area, PALE, padx=13, pady=10)
        banner.pack(fill="x")
        label(banner, self.progress, 15, TEAL, True, wraplength=510).pack(fill="x")
        label(banner, self.detail, 13, INK, wraplength=510).pack(fill="x", pady=(4, 0))
        self.body = box(area)
        self.body.pack(fill="both", expand=True, pady=(12, 0))
        self._settings()
        self._waiting()
        self._chat()
        self.send_btn.configure(state="disabled")

    def _settings(self):
        self.settings = area = box(self.body)
        label(area, "加入同一模型的公共算力池", 16, INK, True).pack(anchor="w")
        label(
            area,
            "大家使用同一个客户端。开始共享后自动寻找 CC 节点，按模型摘要和显存匹配伙伴，优先直连。",
            13,
            MUTED,
            wraplength=520,
        ).pack(fill="x", pady=(5, 2))
        self.allow_relay = _check(
            area, "允许使用加密中继，提供发现服务时也为其他节点中继", self.relay
        )
        label(
            area,
            "共享会公开网络地址、设备公钥标识和模型匹配信息。计算伙伴可能接触推理内容，请勿输入敏感数据。",
            13,
            INK,
            wraplength=520,
        ).pack(fill="x", pady=(2, 8))
        volunteer = box(area, PAPER, padx=12, pady=9)
        volunteer.pack(fill="x")
        label(volunteer, "单独运行发现节点    ·    无需加载模型", 14, INK, True).pack(anchor="w")
        label(volunteer, self.volunteer_status, 12, TEAL, wraplength=490).pack(
            fill="x", pady=(3, 0)
        )
        label(
            volunteer,
            "为各模型提供匹配。中继最多 8 对，每对限 256 MiB。志愿者可复制公网 IP、UDP 47681 和公钥摘要，手动交给维护者审核。客户端不会自动提交。",
            12,
            MUTED,
            wraplength=490,
        ).pack(fill="x", pady=(3, 0))
        self.map_btn = _check(
            volunteer, "允许 UPnP 临时映射（与右侧同步，仅限有权限的路由器）", self.upnp
        )
        row = box(volunteer, PAPER)
        row.pack(fill="x", pady=(4, 0))
        self.node_btn = action(row, "启动发现节点", self.toggle_node, pady=5)
        self.node_btn.pack(side="left")
        self.copy_btn = action(row, "复制公开种子条目", self.copy_seed, pady=5)

    @staticmethod
    async def start_node(*, allow_relay):
        addresses = local_addresses()
        ip = pick_address(addresses, "wan", 4) or pick_address(addresses, "wan")
        if not ip:
            raise ValueError(
                "本机没有可直接使用的公网地址。若公网 IPv4 在自家路由器上，可选择 UPnP。"
            )
        return await pool_node.serve(ip, allow_relay=allow_relay)

    def toggle_node(self):
        if self.node:
            self.node_btn.configure(state="disabled")
            self.hall.node_stop.configure(state="disabled", text="正在停止发现服务…")
            self.copy_btn.pack_forget()
            self.volunteer_status.set("正在停止发现服务…")
            if self.waiting:
                self.stop()
            self.node.stop()
            return
        if self.job or self.hall.stopping.is_set():
            return
        self.volunteer_status.set("正在检查公网连接…")
        self.map_btn.configure(state="disabled")
        self.hall.public_btn.configure(state="disabled")
        self.allow_relay.configure(state="disabled")
        self.node_btn.configure(text="停止发现节点")
        self.hall.node_stop.configure(state="normal", text="正在启动发现服务  ·  取消")
        self.hall.node_stop.pack(side="right", padx=8)
        self.node = _Activity(
            self.hall.events, _volunteer, self.start_node, self.upnp.get(), self.relay.get()
        )

    def handle_node(self, kind, value):
        if kind == "online" and not self.node.stopping.is_set():
            self.helper, mapped, self.discovery = value
            self.seed = self.helper.local_seed
            self.hall.node_stop.configure(text="发现节点运行中  ·  停止")
            self.mode = _service_mode(self.helper, mapped)
            self.volunteer_status.set(f"{self.mode}    ·    外网可达性待验证")
            if pool_exchange.valid_seed(self.helper.seed):
                self.copy_btn.pack(side="left", padx=8)
        elif kind == "discovery" and not self.node.stopping.is_set():
            self.last_discovery = value
            message, count = value
            note = f"已验证 {count} 个 CC 节点" if count else message
            self.volunteer_status.set(f"{self.mode} · 外网可达性待验证\n{note}")
            if self.waiting:
                self.handle(kind, value)
        elif kind == "end":
            if self.waiting:
                self.stop()
            self.node = self.helper = self.seed = None
            self.discovery = self.last_discovery = None
            self.hall.node_stop.pack_forget()
            self.node_btn.configure(state="normal", text="启动发现节点")
            self._network_controls(bool(self.job))
            self.copy_btn.pack_forget()
            self.volunteer_status.set(value or "发现服务已停止")
            if self.job:
                self.node_message.set(value or "本机发现服务已停止。")
            if value:
                self.hall.status.set(value)

    def _network_controls(self, locked):
        for control in (self.map_btn, self.hall.public_btn, self.allow_relay):
            control.configure(state="disabled" if locked else "normal")

    def copy_seed(self):
        if not self.node or self.node.stopping.is_set() or not self.helper:
            return
        seed = self.helper.seed
        if not pool_exchange.valid_seed(seed):
            return
        (ip, port), pin = seed
        entry = json.dumps({"ip": ip, "port": port, "sha256": pin.hex()})
        try:
            self.hall.root.clipboard_clear()
            self.hall.root.clipboard_append(entry)
        except tk.TclError:
            self.hall.status.set("无法写入剪贴板，请稍后重试。")
        else:
            self.hall.status.set("已复制公网 IP、UDP 端口和公钥摘要。仅在愿意公开时交给维护者。")

    def _waiting(self):
        self.pending = area = box(self.body)
        label(area, self.node_message, 13, TEAL, wraplength=510).pack(fill="x", pady=(0, 14))
        for title, detail in (
            ("寻找 CC 节点", "先验证已知地址。没有可用节点时，自动读取 GitHub 公开清单。"),
            ("匹配同一模型", "本次等待最长 10 分钟。双方各承担至少一层，合计需覆盖全部层。"),
            ("联合试算", "核对模型文件和可用显存，加载分配的层。试算通过后就能提问。"),
        ):
            label(area, title, 15, INK, True).pack(fill="x")
            label(area, detail, 13, MUTED, wraplength=510).pack(fill="x", pady=(4, 16))

    def _chat(self):
        self.chat = area = box(self.body)
        label(area, self.node_message, 12, TEAL, wraplength=510).pack(fill="x", pady=(0, 6))
        label(
            area, "双方轮流提问    ·    单轮上下文 2048    ·    最多生成 256 个词元", 13, MUTED
        ).pack(anchor="w")
        row = box(area)
        row.pack(side="bottom", fill="x", pady=(10, 0))
        self.send_btn = action(row, "发送", self.ask, "teal")
        self.send_btn.pack(side="right")
        self.prompt = tk.Entry(row, width=1, bg=PAPER, fg=INK, relief="flat", insertbackground=TEAL)
        self.prompt.configure(font=(FONT, -15))
        self.prompt.pack(fill="both", side="left", expand=True, padx=(0, 10))
        self.prompt.bind("<Return>", lambda _: self.ask())
        self.answer = tk.Text(
            area,
            height=1,
            width=1,
            bg=PAPER,
            fg=INK,
            font=(FONT, -15),
            wrap="char",
            relief="flat",
            padx=12,
            pady=10,
            state="disabled",
        )
        self.answer.pack(expand=True, fill="both", pady=(8, 0))

    def _display(self, page):
        for part in self.body.winfo_children():
            part.pack_forget()
        page.pack(fill="both", expand=True)

    def show(self):
        self._display(self.settings)
        self.title.set(f"共享推理    ·    {self.hall.selected.title}")
        self.progress.set("选好模型和显存比例后，点右侧「开始共享」")
        self.detail.set("使用同一份 GGUF 的设备可共同参与。每条推理路径当前使用两台显卡。")
        self.hall.status.set("加入后会自动匹配并按预算加载模型层，停止共享即可退出。")

    def toggle(self):
        if self.job:
            self.stop()
            return
        app = self.hall
        if app.stopping.is_set():
            return
        if self.seed and pool_discovery.local_seed(self.seed) and not self.relay.get():
            app.status.set(
                "通过路由器映射的电脑同时贡献算力时需允许中继，请先停止发现服务并重新选择。"
            )
            return
        if (
            app.chat_job
            or app.importing
            or app.downloading
            or (self.node and (not self.seed or self.node.stopping.is_set()))
        ):
            app.status.set("请先完成当前任务，再开始共享。")
            return
        if not app.selected.model:
            if "scan" in app.running:
                app.status.set("正在校验本机模型，请稍后再开始共享。")
            elif app.selected.automatic:
                app.navigate("downloads")
                app.status.set("请先下载或加载本机模型，校验通过后再开始共享。")
            else:
                app.status.set("请先在本机模型中加载完整的 Qwen2 GGUF。")
            return
        if not app.layer_count():
            app.status.set("当前显存预算不足以承担一层，请重新检测显卡或调整比例。")
            return
        app.save_budget()
        if app.page != "share":
            app.navigate("share")
        self.model = app.selected.model
        self._lock(True)
        self._write("")
        self.waiting = True
        self._display(self.pending)
        self.node_message.set("正在使用已启动的发现服务" if self.seed else "主动连接公共节点")
        self.prompt.configure(state="disabled")
        self.send_btn.configure(state="disabled")
        self.progress.set("正在查找公共发现节点…")
        self.detail.set("正在复核显存和模型预算。")
        app.network.set("正在加入")
        app.status.set("匹配和试算完成后才能提问。可随时停止共享。")
        self.job = _Activity(
            app.events,
            _contribute,
            self.model,
            app.percent.get(),
            self.relay.get(),
            self.seed,
            self.upnp.get(),
            self.discovery,
        )

    def _lock(self, active):
        app = self.hall
        self._network_controls(active or bool(self.node))
        state = "disabled" if active else "normal"
        for control in (
            app.slider,
            app.reset_btn,
            app.use_button,
            app.source_button,
            *(tab[0] for tab in app.tabs.values()),
        ):
            control.configure(state=state)
        app.save_btn.configure(state="normal", text="停止共享" if active else "开始共享")
        app.share_hint.configure(
            text="停止会中断当前推理并释放显存。"
            if active
            else "公开地址，计算伙伴可能接触推理内容。"
        )

    def stop(self):
        self.hall.save_btn.configure(state="disabled")
        self.hall.status.set("正在关闭连接并释放资源…")
        self.progress.set("正在停止…")
        self.waiting = self.ready = False
        self.send_btn.configure(state="disabled")
        self.job.stop()

    def ask(self):
        question = self.prompt.get().strip()
        if self.ready and question and self.send_btn["state"] == "normal":
            self.send_btn.configure(state="disabled")
            self.started = monotonic()
            self._write(question + "\n\n")
            self.prompt.delete(0, "end")
            self.job.submit("ask", question)

    def _write(self, text, append=False):
        self.answer.configure(state="normal")
        if not append:
            self.answer.delete("1.0", "end")
        self.answer.insert("end", text)
        self.answer.configure(state="disabled")

    def handle(self, kind, value):
        app = self.hall
        if kind == "end":
            self._finish(value)
            return
        if self.job.stopping.is_set():
            return
        if kind == "checking":
            self.progress.set("正在检查公网网卡和路由器…")
            self.node_message.set("仅为 CC 发现服务申请临时端口，随共享一起停止。")
        elif kind == "automatic":
            self.helper, mapped = value
            self.seed = self.helper.local_seed
            mode = _service_mode(self.helper, mapped)
            self.node_message.set(f"{mode} · 外网可达性待验证 · 随共享停止")
        elif kind == "outbound":
            self.node_message.set(f"{value} 已切换为主动寻找 CC 节点。")
        elif kind == "offline":
            self.helper = self.seed = None
            self.node_message.set(f"{value} 本机发现服务已停止。")
        elif kind == "capacity":
            self.detail.set(
                f"预计本机最多承担 {value} / {self.model.layers} 层    ·    还需至少 {max(1, self.model.layers - value)} 层"
            )
            self.handle("discovery", self.last_discovery or ("正在寻找 CC 节点…", 0))
        elif kind == "discovery" and self.waiting:
            message, count = value
            self.progress.set(message)
            app.network.set("匹配中" if count else "发现中")
        elif kind == "linked":
            self.waiting = False
            self.side, self.route = value
            self.progress.set("已匹配，正在协商分层…")
            self.detail.set(self.route)
            app.network.set("联合试算")
        elif kind == "offer":
            self.plan = f"本机 {value.count(self.side == 'head')} 层，伙伴 {value.count(self.side != 'head')} 层"
            self.detail.set(f"{self.route}    ·    {self.plan}")
            self.job.submit("share", self.model)
        elif kind == "loading":
            self.progress.set("正在复核文件、加载模型并联合试算…")
        elif kind == "loaded":
            self.loaded = value
            self.progress.set(f"已在本机显卡加载 {value} 层，等待联合试算…")
        elif kind == "ready":
            self.ready = True
            self.progress.set(f"联合试算通过    ·    共 {self.model.layers} 层")
            self._display(self.chat)
            self.prompt.configure(state="normal")
            self.prompt.focus_set()
            self.send_btn.configure(state="normal")
            app.dot.itemconfigure("network", fill=MINT)
            app.network.set("共享中")
            app.status.set("两端均可提问。计算伙伴可能接触推理内容，请勿输入敏感信息。")
        elif kind in ("busy", "idle"):
            self.busy = kind == "busy"
            self.send_btn.configure(state="disabled" if self.busy else "normal")
            self.progress.set("双方正在共同推理…" if self.busy else "共享中    ·    可以继续提问")
        elif kind == "answer":
            self._write(value or "模型未返回文字。", append=True)
            app.status.set(f"共同推理完成，用时 {monotonic() - self.started:.2f} 秒。")
        elif kind == "quota":
            self.last_answer = value
        elif kind == "rejected":
            command, message = value
            if command == "ask" and not self.busy:
                self.send_btn.configure(state="normal")
            elif command == "share":
                self.stop()
            app.status.set(message)

    def _finish(self, error):
        app = self.hall
        stopped = self.job.stopping.is_set()
        self.job = self.model = None
        if not self.node:
            self.helper = self.seed = None
        self.node_message.set("")
        self.waiting = self.ready = self.busy = False
        self.loaded = 0
        self.prompt.configure(state="normal")
        self.prompt.delete(0, "end")
        self.send_btn.configure(state="disabled")
        self._write("")
        self._lock(False)
        self.show()
        app.dot.itemconfigure("network", fill="#f2be73")
        app.network.set("未共享")
        self.progress.set("已停止" if stopped or not error else "连接未完成或已中断")
        message = error or ("连接已关闭，资源已释放。" if stopped else "已达到时限或次数上限。")
        self.detail.set(message)
        app.status.set(message)
        if not stopped and not error and self.last_answer is not None:
            self._write(self.last_answer or "模型未返回文字。")
            self._display(self.chat)
            self.progress.set("本次共享已结束，已保留最后一条回答")
            self.detail.set("点击顶部「共享推理」可返回连接设置。")
        self.last_answer = None
