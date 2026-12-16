"""Windows model lobby. Session runs on one asyncio loop. All Tk work stays on main."""

from __future__ import annotations

import asyncio
from pathlib import Path
from queue import Empty, SimpleQueue
from secrets import token_hex
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from . import desktop_settings as settings
from . import peer_addresses
from .engine import Model
from .session import Answer, Entry, Route, Session

INK, TEAL, PALE, PAPER, MUTED = "#152c36", "#006c60", "#dfeceb", "#f2f6f7", "#47646d"
FONT = "Microsoft YaHei UI"
RISK = (
    "底层 RPC 有安全风险，仅限相互信任的隔离私网。成员可能接触问题、回答和权重，请勿提交敏感内容。"
)
INCOMPLETE = "回答不完整，未确认结算。请检查连接或缩短问题后手动重试。"
AREAS = {
    "不使用位置": None,
    "香港 · 深圳": (22, 114),
    "广州": (23, 113),
    "上海": (31, 121),
    "北京": (40, 116),
    "成都": (31, 104),
    "台北": (25, 122),
    "东京": (36, 140),
    "新加坡": (1, 104),
    "伦敦": (51, 0),
    "纽约": (41, -74),
    "洛杉矶": (34, -118),
}


def summary(entry: Entry, *, pledged=0):
    ready, busy, loading = len(entry.ready), len(entry.busy), len(entry.loading)
    gap = len(entry.missing)
    projected = max(0, gap - entry.capacity)
    wait = " · 需发起人" if entry.hosts <= ready + loading else f" · 加入后约缺 {projected} 层"
    estimate = f"本机预计 {entry.capacity} 层"
    if pledged:
        estimate = f"本机预计上限 {entry.capacity} 层"
        wait = f" · 已登记 {pledged} 层"
    return (
        f"就绪 {ready}  /  空闲 {ready - busy}  /  调配中 {loading}    ·    "
        f"下组还缺 {gap} 层    ·    {estimate}{wait}"
    )


def route_text(route: Route):
    first, parts = 1, []
    for device, count in zip(route.devices, route.counts):
        parts.append(f"{device[:8]} {first}–{first + count - 1}")
        first += count
    return "   →   ".join(parts)


def selection_text(data):
    path, estimate = data["path"], data["estimate"]
    route = Route(None, path["devices"], path["counts"])
    reasons = {
        "only": "仅此组空闲",
        "speed": "预计耗时最短",
        "proximity": "耗时相近，优先就近",
        "unlocated": "耗时相近，位置未知按默认区域选取",
        "rotation": "耗时与区域优先级相近，轮换选组",
    }
    reason = reasons.get(data.get("reason"), "已选择空闲组")
    eta = f"预计 {data['seconds']:.2f} 秒    ·    " if "seconds" in data else ""
    return (
        f"订单 {data['order'][:8]}    ·    {reason}\n"
        f"{eta}往返约 {estimate['rtt_ms']:.0f} ms    ·    {route_text(route)}\n\n"
    )


def answer_status(answer: Answer):
    if not answer.complete:
        return INCOMPLETE
    return (
        f"完成    输入 {answer.prompt_tokens}  /  输出 {answer.completion_tokens} Token"
        f"    首字 {answer.ttft_s:.2f} 秒    {answer.rate:.1f} Token/秒"
    )


def size(value):
    return f"{value / (1 << 30):.1f} GiB"


def share_estimate(item: Entry | Model, limit: int):
    if isinstance(item, Model):
        layer_bytes = max(item.layer_bytes)
        gap = f"仅计本机，还缺 {item.layers - limit} 层"
    else:
        layer_bytes = item.layer_bytes
        gap = f"加入后预计还缺 {max(0, len(item.missing) - limit)} 层"
    memory = item.overhead_bytes + limit * layer_bytes
    return f"本机预计显存 {size(memory)}    ·    {gap}"


def panel(parent, color="white", **options):
    return tk.Frame(parent, bg=color, **options)


def label(parent, text, color=INK, pixels=14, bold=False, **options):
    values = {"textvariable": text} if isinstance(text, tk.Variable) else {"text": text}
    return tk.Label(
        parent,
        **values,
        bg=parent["bg"],
        fg=color,
        anchor="w",
        justify="left",
        font=(FONT, -pixels, "bold" if bold else "normal"),
        **options,
    )


def button(parent, title, command, primary=False):
    return tk.Button(
        parent,
        text=title,
        command=command,
        bg=TEAL if primary else PALE,
        fg="white" if primary else INK,
        relief="flat",
        bd=0,
        padx=12,
        pady=2,
        highlightthickness=1,
        cursor="hand2",
        activebackground="#b4ded6",
        disabledforeground="#98b7b5" if primary else "#677e82",
    )


def enable(widget, enabled):
    widget.configure(state="normal" if enabled else "disabled")


def pair(parent, left, right, top=6):
    bar = panel(parent, parent["bg"])
    bar.pack(fill="x", pady=(top, 0))
    bar.columnconfigure((0, 1), weight=1, uniform="half")
    result = []
    for i, spec in enumerate((left, right)):
        item = button(bar, *spec)
        item.grid(row=0, column=i, sticky="ew", padx=(0, 4) if not i else (4, 0))
        result.append(item)
    return result


class Dialog(simpledialog.Dialog):
    action = "确定"

    def buttonbox(self):
        bar = panel(self, self["bg"])
        bar.pack(pady=10)
        self.confirm = button(bar, self.action, self.ok, True)
        self.confirm.pack(side="left", padx=5)
        button(bar, "取消", self.cancel).pack(side="left", padx=5)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)


class ShareDialog(Dialog):
    action = "确认共享"

    def __init__(self, parent, item, capacity):
        self.item, self.capacity = item, capacity
        super().__init__(parent, "发起组队" if isinstance(item, Model) else "贡献算力")

    def body(self, parent):
        key = self.item if isinstance(self.item, Model) else self.item.key
        content = panel(parent, padx=16, pady=14)
        content.pack()
        label(content, self.item.name, INK, 16, True, wraplength=445).pack(fill="x")
        label(
            content,
            f"{key.quantization}   ·   上下文 {key.context}   ·   "
            f"{size(self.item.size_bytes)}   ·   共 {key.layers} 层",
            MUTED,
        ).pack(fill="x")
        row = panel(content)
        row.pack(fill="x", pady=(16, 8))
        label(row, f"本机最多承担的层数（1–{self.capacity}）").pack(side="left")
        self.limit = tk.StringVar(self, str(self.capacity))
        spin = ttk.Spinbox(row, from_=1, to=self.capacity, width=7, textvariable=self.limit)
        spin.pack(side="right")
        self.preview = tk.StringVar(self, share_estimate(self.item, self.capacity))
        label(content, self.preview, TEAL, 14, True).pack(fill="x")
        label(content, "按最大单层和固定开销估算。实际显存和带宽占用可能更高。", MUTED, 13).pack(
            fill="x", pady=(4, 12)
        )
        label(content, RISK.replace("。成员", "。\n成员"), "#865323", 13, wraplength=450).pack(
            fill="x"
        )
        self.limit.trace_add("write", self.update_preview)
        spin.selection_range(0, "end")
        return spin

    def chosen_limit(self):
        value = self.limit.get()
        if len(value) <= 3 and value.isdecimal() and 1 <= int(value) <= self.capacity:
            return int(value)

    def update_preview(self, *_):
        limit = self.chosen_limit()
        enable(self.confirm, limit is not None)
        self.preview.set(
            share_estimate(self.item, limit)
            if limit
            else f"请输入 1 到 {self.capacity} 之间的整数。"
        )

    def validate(self):
        return self.chosen_limit() is not None

    def apply(self):
        self.result = self.chosen_limit()


class Choice(Dialog):
    def __init__(self, parent, title, hint, choices):
        self.hint, self.choices = hint, choices
        super().__init__(parent, title)

    def body(self, parent):
        tk.Label(parent, text=self.hint, justify="left", wraplength=440).pack(padx=12, pady=10)
        self.box = ttk.Combobox(parent, values=self.choices, width=46, state="readonly")
        self.box.current(0)
        self.box.pack(padx=12, pady=8)
        return self.box

    def apply(self):
        self.result = self.box.get().strip()


class CreateDialog(Choice):
    action = "创建小组"

    def __init__(self, parent, addresses):
        preferred = peer_addresses.pick_address(addresses, "lan", 4)
        if preferred:
            self.targets = {f"自动选择（推荐）  ·  本机 IP  {preferred}": preferred}
            for ip in addresses:
                if ip != preferred and peer_addresses.pick_address([ip], "lan", 4):
                    self.targets[f"其他局域网地址  ·  {ip}"] = ip
        else:
            self.targets = {"未找到局域网地址，请连接可信私网后重新创建": None}
        self.targets["仅本机自测（其他电脑无法加入）"] = "127.0.0.1"
        hint = (
            "仅用于可信局域网。公网组队请用主窗口顶部的「原生双机推理」。\n\n"
            "确认后启动加密监听，端口由系统自动分配。创建后点击「复制邀请」，私下发给伙伴。\n\n"
            + RISK
        )
        super().__init__(parent, "创建私有小组", hint, list(self.targets))

    def buttonbox(self):
        super().buttonbox()
        self.box.bind("<<ComboboxSelected>>", self.update_action)
        self.update_action()

    def update_action(self, event=None):
        ip = self.targets.get(self.box.get())
        self.confirm.configure(text="本机自测" if ip == "127.0.0.1" else self.action)
        enable(self.confirm, ip is not None)

    def validate(self):
        return self.targets.get(self.box.get()) is not None

    def apply(self):
        self.result = self.targets[self.box.get()]


async def connect(session, action, value):
    if action == "create":
        await session.create(value)
    elif action == "join":
        await session.join(value)
    else:
        await session.resume()


async def snapshot(session):
    entries = await session.lobby()
    return (
        entries,
        session.key,
        session.route,
        session.capacity,
        session.gpu,
        session.earned,
        session.credit,
    )


async def invitation(session):
    return session.invite()


async def members(session):
    room = session.room
    return {
        f"{'在线' if i in room.roster else '离线'}  {i}": i for i in room.members if i != session.id
    }


async def locate(session, area):
    value = (
        await asyncio.to_thread(settings.windows_location)
        if area == "Windows 定位"
        else AREAS[area]
    )
    if session.key:
        await session.withdraw()
    session.set_region(value)
    return area if value else None


def run_loop(loop):
    asyncio.set_event_loop(loop)
    try:
        loop.run_forever()
    finally:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


class Lobby:
    """One active group. Saved groups never reconnect without a click."""

    def __init__(self, root):
        self.root = root
        self.directory = settings.profile_dir()
        self.events = SimpleQueue()
        self.session = self.thread = self.chat = self.key = self.route = self.gpu = None
        self.connected = self.busy = self.closing = self.polling = False
        self.entries = {}
        self.detail_windows = set()
        self.stopping = None
        root.title("CC Network · 模型大厅")
        root.geometry("1050x664")
        root.minsize(970, 640)
        root.configure(bg=PAPER)
        root.option_add("*Font", (FONT, -14))
        root.option_add("*TCombobox*Listbox.font", (FONT, -14))
        root.protocol("WM_DELETE_WINDOW", self.close)
        head = panel(root, INK, padx=22, pady=11)
        head.pack(fill="x")
        label(head, "CC Network", "white", 22, True).pack(side="left")
        label(head, "模型大厅   /   私有小组", "#a6e2d8", 15).pack(side="left", padx=26)
        button(head, "本机推理与账本", self.local).pack(side="right")
        self.paired_btn = button(head, "原生双机推理", self.paired, True)
        self.paired_btn.pack(side="right", padx=10)
        self.status = tk.StringVar(root, "尚未连接   ·   不自动监听、定位或共享显卡")
        label(root, self.status, TEAL, 14, True, width=1).pack(
            side="bottom", fill="x", padx=20, pady=9
        )
        body = panel(root, PAPER)
        body.pack(fill="both", expand=True, padx=18, pady=(16, 0))
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        self.sidebar = panel(body, width=290)
        self.sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 14))
        self.sidebar.pack_propagate(False)
        self.main = panel(body, padx=18, pady=14)
        self.main.grid(row=0, column=1, sticky="nsew")
        self._sidebar()
        self._welcome()
        self._workspace()
        self._offline()
        root.after(50, self._drain)
        root.after(1500, self._poll)

    def paired(self):
        from .paired_ui import open_paired

        open_paired(self.root)

    def local(self):
        from mycellm.cc_windows import Window

        win = tk.Toplevel(self.root)
        Window(win).load()

    def _sidebar(self):
        self.start = start = panel(self.sidebar, padx=16, pady=18)
        label(start, "我的小组", INK, 18, True).pack(fill="x")
        label(start, "第一次使用", MUTED).pack(fill="x", pady=(24, 8))
        self.join_btn = button(start, "使用邀请加入", self.join_dialog, True)
        self.join_btn.pack(fill="x")
        self.create_btn = button(start, "创建私有小组", self.create_dialog)
        self.create_btn.pack(fill="x", pady=9)
        label(start, "已保存的小组", MUTED).pack(fill="x", pady=(28, 8))
        self.groups = ttk.Combobox(start, state="readonly", font=(FONT, -13))
        self.groups.pack(fill="x", ipady=3)
        self.resume_btn, self.forget_btn = pair(
            start, ("重新连接", self.resume), ("退出小组", self.forget)
        )
        label(
            start,
            "重连自建小组会恢复原地址监听。\n每次连接都要重新确认共享。",
            MUTED,
            13,
            wraplength=255,
        ).pack(fill="x", pady=12)
        self.online = side = panel(self.sidebar, padx=15, pady=9)
        self.group = tk.StringVar(self.root)
        label(side, self.group, INK, 14, True).pack(fill="x")
        self.invite_btn, self.members_btn = pair(
            side, ("复制邀请", self.invite), ("管理成员", self.manage)
        )
        pair(side, ("断开连接", self.disconnect), ("退出小组", self.forget))
        self.location = button(side, "位置  ·  未启用", self.region_dialog)
        self.location.pack(fill="x", pady=(6, 7))
        label(side, "我的算力", INK, 16, True).pack(fill="x")
        self.hardware = tk.StringVar(self.root)
        label(side, self.hardware, MUTED, 13, wraplength=252, height=2).pack(fill="x", pady=3)
        self.ollama, self.browse = pair(
            side, ("选 Ollama", self.choose_ollama), ("选 GGUF", self.choose_file), top=2
        )
        self.share = button(side, "为所选模型贡献算力", self.contribute, True)
        self.share.pack(fill="x", pady=(8, 0))
        self.check, self.lend = pair(
            side, ("可用性检查", self.challenge), ("让出空闲组", self.release)
        )
        self.stop = button(side, "停止共享", self.withdraw)
        self.stop.pack(fill="x", pady=(6, 2))
        self.assignment = tk.StringVar(self.root)
        label(side, self.assignment, TEAL, 13, wraplength=250, height=2).pack(fill="x")
        self.totals = tk.StringVar(self.root)
        label(side, self.totals, MUTED, 13).pack(fill="x", pady=2)

    def _welcome(self):
        self.welcome = area = panel(self.main, padx=15, pady=9)
        label(area, "与信任的伙伴一起运行模型", INK, 24, True).pack(fill="x", pady=(6, 4))
        label(area, "私有小组仅限可信局域网。公网组队请点顶部的「原生双机推理」。", MUTED).pack(
            fill="x"
        )
        for num, title, hint in [
            ("01", "加入或创建小组", "从左侧粘贴一次性邀请，或创建小组后复制邀请发给伙伴。"),
            (
                "02",
                "选择模型",
                "查看组内模型，或用已有的 GGUF 发起组队。每组至少两台电脑。",
            ),
            (
                "03",
                "提问或贡献算力",
                "没有显卡也可以提问。已有小组满员后，新设备仍能为下一组补层。",
            ),
        ]:
            row = panel(area, PAPER, padx=14, pady=11)
            row.pack(fill="x", pady=(18, 0))
            label(row, num, TEAL, 20, True).pack(side="left", padx=(0, 19))
            label(row, title, INK, 16, True).pack(fill="x")
            label(row, hint, MUTED, 14, wraplength=485).pack(fill="x", pady=(3, 0))
        label(area, RISK.replace("。成员", "。\n成员"), "#865323", 14).pack(fill="x", pady=20)

    def _workspace(self):
        self.workspace = area = panel(self.main)
        top = panel(area)
        top.pack(fill="x")
        label(top, "小组模型", INK, 18, True).pack(side="left")
        self.details = button(top, "查看各组", self.show_details)
        self.details.pack(side="right")
        button(top, "检测显卡", self.probe).pack(side="right", padx=8)
        columns = ("模型", "总层", "就绪", "空闲", "调配中", "下组缺层")
        style = ttk.Style(area)
        style.configure("Lobby.Treeview", rowheight=27, font=(FONT, -14))
        style.configure("Lobby.Treeview.Heading", font=(FONT, -13, "bold"))
        style.map(
            "Lobby.Treeview", background=[("selected", TEAL)], foreground=[("selected", "white")]
        )
        table = panel(area)
        table.pack(fill="x", pady=(8, 6))
        self.table = tree = ttk.Treeview(
            table,
            columns=columns,
            show="headings",
            height=3,
            selectmode="browse",
            style="Lobby.Treeview",
        )
        scroll = ttk.Scrollbar(table, command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(fill="x", expand=True)
        for i, col in enumerate(columns):
            tree.heading(col, text=col)
            tree.column(
                col,
                width=(210, 58, 58, 58, 70, 83)[i],
                anchor="w" if not i else "center",
                stretch=not i,
            )
        tree.bind("<<TreeviewSelect>>", lambda _: self.render())
        self.summary = tk.StringVar(self.root)
        label(area, self.summary, TEAL, 14, True, width=1).pack(fill="x")
        self.metadata = tk.StringVar(self.root)
        label(area, self.metadata, MUTED, 13, width=1).pack(fill="x", pady=(2, 8))
        self.output = ScrolledText(
            area,
            height=4,
            width=1,
            font=(FONT, -15),
            bg=PAPER,
            fg=INK,
            wrap="word",
            state="disabled",
            bd=0,
            padx=12,
            pady=9,
        )
        self.output.pack(fill="both", expand=True)
        self.progress = tk.StringVar(self.root)
        label(area, self.progress, TEAL, 13, width=1).pack(fill="x", pady=5)
        self.prompt = tk.Text(
            area,
            height=2,
            width=1,
            font=(FONT, -15),
            wrap="word",
            bd=0,
            highlightthickness=1,
            highlightcolor=TEAL,
            highlightbackground=PALE,
            padx=8,
            pady=6,
        )
        self.prompt.pack(fill="x")
        self.prompt.bind("<Control-Return>", self.send)
        footer = panel(area)
        footer.pack(fill="x", pady=(8, 0))
        self.ask = button(footer, "发送   Ctrl + Enter", self.send, True)
        self.ask.pack(side="right")
        self.cancel = button(footer, "取消", self.abort)
        self.cancel.pack(side="right", padx=8)
        label(footer, "单次问答   ·   内容交给小组处理，请勿输入敏感信息", MUTED, 13).pack(
            side="left"
        )

    def _offline(self):
        for win in tuple(self.detail_windows):
            win.destroy()
        self.capacity = 0
        self.connected = self.polling = False
        self.session = self.key = self.route = self.gpu = self.chat = None
        self.online.pack_forget()
        self.workspace.pack_forget()
        self.start.pack(fill="both", expand=True)
        self.welcome.pack(fill="both", expand=True)
        self._profiles()
        self._table([])
        self.prompt.delete("1.0", "end")
        self.write("", clear=True)
        self.progress.set("请选择空闲组数大于零的模型。")
        self.location.configure(text="位置  ·  未启用")
        self.assignment.set("未共享   ·   仅浏览和提问")
        self.totals.set("本组试算   ·   不收付真实 CC")

    def _profiles(self):
        self.profiles = settings.saved_groups(self.directory)
        self.groups.configure(values=list(self.profiles.values()))
        if self.session and self.session.profile in self.profiles:
            self.groups.set(self.profiles[self.session.profile])
        elif self.profiles:
            self.groups.current(0)
        else:
            self.groups.set("暂无保存记录")
        self.render()

    def _table(self, entries):
        selected = self.table.selection()
        if list(self.entries.values()) == entries:
            return
        self.entries = {
            f"{e.key.digest}-{e.key.context}-{e.key.quantization}-{e.key.layers}": e
            for e in entries
        }
        self.table.delete(*self.table.get_children())
        for item, e in self.entries.items():
            self.table.insert(
                "",
                "end",
                iid=item,
                values=(
                    e.name,
                    e.key.layers,
                    len(e.ready),
                    len(e.ready) - len(e.busy),
                    len(e.loading),
                    len(e.missing),
                ),
            )
        if self.entries:
            self.table.selection_set(
                selected[0]
                if selected and selected[0] in self.entries
                else next(iter(self.entries))
            )

    def selected(self):
        selection = self.table.selection()
        return self.entries.get(selection[0]) if selection else None

    def render(self):
        available = not self.busy and not self.closing
        enable(self.create_btn, available)
        enable(self.join_btn, available)
        enable(self.resume_btn, available and self.profiles)
        enable(self.forget_btn, available and self.profiles)
        entry = self.selected()
        can_pledge = available and self.connected and not self.key
        enable(self.share, can_pledge and entry and entry.capacity)
        enable(self.ollama, can_pledge)
        enable(self.browse, can_pledge)
        enable(self.stop, available and self.key)
        enable(self.lend, available and self.route)
        enable(self.check, available and self.key and not self.route)
        enable(self.details, entry)
        enable(
            self.ask, available and not self.chat and entry and len(entry.ready) > len(entry.busy)
        )
        enable(self.cancel, self.chat)
        if entry:
            self.summary.set(summary(entry, pledged=self.capacity if self.key == entry.key else 0))
            self.metadata.set(
                f"{entry.key.quantization}   ·   上下文 {entry.key.context}   ·   "
                f"{size(entry.size_bytes)}   ·   {entry.hosts} 位发起人   ·   "
                f"{entry.candidates} 台登记   ·   {entry.key.digest[:10]}"
            )
        else:
            self.summary.set("暂无模型   ·   选择左侧的 Ollama 或 GGUF 文件发起组队")
            self.metadata.set("每组至少两台电脑。若朋友已有模型，请等待对方发起。")
        self.hardware.set(
            f"{self.gpu.name[:26]}\n检测时空闲 {size(self.gpu.free_bytes)} / {size(self.gpu.total_bytes)}"
            if self.gpu
            else "未检测到可用显卡或运行库\n仍可提问 · 请检查 runtime 和驱动"
        )

    def write(self, text, clear=False):
        self.output.configure(state="normal")
        if clear:
            self.output.delete("1.0", "end")
        self.output.insert("end", text)
        self.output.see("end")
        self.output.configure(state="disabled")

    def _submit(self, job, done, error, *, background=False):
        if self.closing or (self.busy and not background):
            job.close()
            return
        if not background:
            self.busy = True
            self.render()
        if not self.thread:
            self.loop = asyncio.new_event_loop()
            self.thread = Thread(target=run_loop, args=(self.loop,), daemon=True)
            self.thread.start()
        queue, owner = self.events, self.session
        future = asyncio.run_coroutine_threadsafe(job, self.loop)
        future.add_done_callback(lambda f: queue.put((owner, "done", (f, done, error, background))))
        return future

    def _drain(self):
        if self.closing:
            if (self.thread and self.thread.is_alive()) or getattr(self.root, "_cc_paired", None):
                self.root.after(50, self._drain)
            else:
                self.root.destroy()
            return
        for _ in range(256):
            try:
                owner, kind, data = self.events.get_nowait()
            except Empty:
                break
            if owner is not self.session:
                continue
            if kind == "done":
                future, done, error, background = data
                if not background:
                    self.busy = False
                if future.cancelled() or future.exception():
                    error()
                else:
                    done(future.result())
            elif kind == "text":
                self.write(data["text"])
            elif kind == "selected":
                self.write(selection_text(data))
            elif kind == "error":
                self.status.set(data["message"])
            elif kind == "disconnected" and self.connected:
                self.disconnect(lost=True)
            self.render()
        self.root.after(45, self._drain)

    def _action(self, job, done, error, message="正在处理…"):
        if self.busy or self.closing:
            job.close()
            return
        self.status.set(message)
        self._submit(job, done, lambda: self.status.set(error))

    def _poll(self):
        self.refresh()
        if not self.closing:
            self.root.after(1500, self._poll)

    def refresh(self):
        if self.connected and not self.polling:
            self.polling = True
            self._submit(snapshot(self.session), self._update, self._stale, background=True)

    def _stale(self):
        self.polling = False
        self._table([])
        self.status.set("无法核实当前组队信息，请检查连接。")

    def _update(self, state):
        self.polling = False
        entries, self.key, self.route, self.capacity, self.gpu, earned, credit = state
        self._table(entries)
        self.totals.set(f"个人试算  ·  订单 {earned}    可用性 {credit}\n仅限本组，不收付真实 CC")
        if self.key:
            entry = next((e for e in entries if e.key == self.key), None)
            text = (
                f"{entry.name[:10] if entry else self.key.digest[:8]}   ·   登记 {self.capacity} 层"
            )
            if self.route:
                i = self.route.devices.index(self.identity)
                start = sum(self.route.counts[:i])
                state = "调配中"
                if entry and self.route in entry.ready:
                    state = "工作中" if self.route in entry.busy else "就绪"
                text += f"\n{state}   ·   本机第 {start + 1}–{start + self.route.counts[i]} 层"
            else:
                text += "\n等待分配   ·   暂未加载"
            self.assignment.set(text)
        else:
            self.assignment.set("未共享   ·   仅浏览和提问")

    def _select_group(self, profile):
        queue = self.events
        session = self.session = Session(profile, settings.runtime_dir())
        session.emit = lambda kind, data: queue.put((session, kind, data))

    def _open(self, action, value=None, profile=None):
        if self.busy or self.session or self.closing:
            return
        self._select_group(profile or self.directory / token_hex(12))
        errors = {
            "join": "加入失败，请检查网络、邀请是否有效或已使用。",
            "create": "创建失败，请检查局域网连接，再点「创建私有小组」重新检测。",
            "resume": "重连失败，请检查原地址、创建者是否在线或成员资格是否有效。",
        }
        self.status.set("正在建立加密连接…")
        self._submit(
            connect(self.session, action, value),
            self._connected,
            lambda: self._offline_message(errors[action]),
        )

    def _offline_message(self, message):
        self.stopping = None
        self._offline()
        self.status.set(message)

    def _connected(self, _):
        if not self.session.connected:
            self.disconnect(lost=True)
            return
        self.connected = True
        self.identity = self.session.id
        self._profiles()
        self.group.set(f"{self.groups.get().split('  ·')[0]}\n本机编号  {self.identity[:8]}")
        self.welcome.pack_forget()
        self.start.pack_forget()
        self.online.pack(fill="both", expand=True)
        self.workspace.pack(fill="both", expand=True)
        host = self.session.room is not None
        enable(self.invite_btn, host)
        enable(self.members_btn, host)
        self.write(
            "已连接私有小组。选择模型后，在下方输入问题。\n"
            "模型加载并通过分层核验后才能接单。中断的回答不会自动重试。",
            True,
        )
        self.refresh()
        self.probe()

    def create_dialog(self):
        self._action(
            asyncio.to_thread(peer_addresses.local_addresses),
            self._confirm_create,
            "未能检测到本机地址，请检查局域网连接后重试。",
            "正在检测本机局域网地址…",
        )

    def _confirm_create(self, addresses):
        ip = CreateDialog(self.root, addresses).result
        if ip:
            self.create(ip)
        else:
            self.status.set("已取消创建小组。")

    def create(self, ip):
        self._open("create", ip)

    def join_dialog(self):
        code = simpledialog.askstring(
            "加入小组",
            RISK + "\n\n粘贴创建者私下发来的邀请（有效期 10 分钟）",
            show="●",
            parent=self.root,
        )
        if code:
            self._open("join", code)

    def resume(self):
        if target := self.selected_profile():
            self._open("resume", profile=target)

    def disconnect(self, *, forget=False, lost=False):
        if not self.session or self.closing:
            return
        previous, self.session = self.session, None
        self.stopping = previous
        self.busy = self.connected = False
        self.abort()
        self._offline()
        self.status.set("正在停止本机服务…")
        message = "已退出小组。" if forget else "已断开连接，可重新连接。"
        if lost:
            message = "连接中断，未完成的回答不完整。请检查成员资格或重新连接。"
        self._submit(
            previous.forget() if forget else previous.stop(),
            lambda _: self._offline_message(message),
            lambda: self._offline_message("停止失败，请关闭窗口并检查成员记录。"),
        )

    def selected_profile(self):
        index = self.groups.current()
        if 0 <= index < len(self.profiles):
            return list(self.profiles)[index]

    def forget(self):
        owner, target = self.session, self.selected_profile()
        if self.busy or self.closing or not target or (owner and owner.profile != target):
            return
        if not messagebox.askyesno(
            "退出小组",
            f"退出 {self.profiles[target]} 并删除本机重连凭据？\n"
            "创建者退出后小组将无法恢复。离线退出仅删除本机凭据，请联系创建者撤销成员资格。",
            parent=self.root,
        ):
            return
        # Tk processes disconnects and selection changes during modal confirmation.
        if (
            self.busy
            or self.closing
            or self.session is not owner
            or self.selected_profile() != target
            or (owner and not owner.connected)
        ):
            return
        if owner is None:
            self._select_group(target)
        self.disconnect(forget=True)

    def close(self):
        if self.closing:
            return
        self.abort()
        paired = getattr(self.root, "_cc_paired", None)
        if paired:
            paired.close()
        if not self.thread:
            if getattr(self.root, "_cc_paired", None):
                self.closing = True
            else:
                self.root.destroy()
            return
        owner = self.session or self.stopping
        if owner:
            job = asyncio.run_coroutine_threadsafe(owner.stop(), self.loop)
            job.add_done_callback(lambda _: self.loop.call_soon_threadsafe(self.loop.stop))
        else:
            self.loop.call_soon_threadsafe(self.loop.stop)
        self.closing = True
        self.status.set("正在关闭连接和本机引擎…")

    def invite(self):
        def copy(code):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(code)
                self.status.set("已复制邀请，仅限 10 分钟内使用一次。请私下发送，注意剪贴板历史。")
            except tk.TclError:
                self.status.set("无法访问剪贴板，请重新复制邀请。")

        self._action(invitation(self.session), copy, "邀请失败，请确认仍在主持小组。")

    def manage(self):
        owner = self.session

        def choose(options):
            self.status.set("只有创建者能撤销成员。")
            if not options:
                self.status.set("暂无其他成员。")
                return
            item = Choice(
                self.root,
                "撤销成员资格",
                "核对完整设备编号，确定后立即断开并禁止重连。",
                list(options),
            ).result
            if item and self.session is owner:
                self._action(
                    owner.revoke(options[item]),
                    lambda _: self.status.set("已撤销成员资格。"),
                    "撤销失败，请核对成员身份。",
                )

        self._action(members(owner), choose, "暂时无法读取成员。")

    def region_dialog(self):
        if self.busy:
            self.status.set("请等待当前操作结束，再更改或清除位置。")
            return
        owner = self.session
        area = Choice(
            self.root,
            "近似位置",
            "可跳过定位，仅按网络表现选路。选择 Windows 定位才会请求系统授权。"
            "小组仅接收按整度取整的区域。位置只在本次连接有效。",
            [*AREAS, "Windows 定位"],
        ).result
        if not area or self.session is not owner:
            return

        if self.key and not messagebox.askyesno(
            "更新位置",
            "为移除已登记的位置，更新将停止共享，可能中断正在进行的回答。继续吗？",
            parent=self.root,
        ):
            return

        def changed(value):
            self.refresh()
            self.location.configure(text=f"位置  ·  {value or '未启用'}")
            if value:
                self.status.set("已启用近似区域。位置相近时仍会比较实测表现。")
            else:
                self.status.set(
                    "定位不可用，可手动选区域。当前仅按网络表现选路。"
                    if area == "Windows 定位"
                    else "已清除位置。"
                )

        self._action(locate(owner, area), changed, "位置更新未成功，请检查连接。")

    def probe(self):
        if self.connected:
            self._action(
                self.session.probe(),
                lambda _: self._notice("已连接   ·   " + RISK),
                "检测失败，仍可浏览或提问。",
                "正在检测 Vulkan 显卡…",
            )

    def _notice(self, message):
        self.status.set(message)
        self.refresh()

    def choose_ollama(self):
        from mycellm.cc_windows import discover

        owner = self.session

        def found(names):
            if not names:
                self.status.set("没有已安装的本地模型，请改选单文件 GGUF。")
                return
            name = Choice(
                self.root, "选择本地模型", "仅读取本机 Ollama 中的 GGUF，不会下载模型。", names
            ).result
            if name and self.session is owner:
                self.inspect(name)
            elif self.session is owner:
                self.status.set("已取消。")

        self._action(discover(), found, "请先启动 Ollama，或选择单文件 GGUF。")

    def choose_file(self):
        owner = self.session
        path = filedialog.askopenfilename(
            title="选择本机单文件 GGUF",
            parent=self.root,
            filetypes=[("GGUF", "*.gguf"), ("所有文件", "*")],
        )
        if path and self.session is owner:
            self.inspect(Path(path))

    def inspect(self, source):
        self._action(
            settings.inspect_source(self.session, source),
            self._publish,
            "读取失败，请选择本地、完整、支持的单文件 GGUF v3。",
            "正在核对模型、计算摘要并估算层数，大文件可能需要几分钟…",
        )

    def _publish(self, result):
        self._confirm(*result)

    def contribute(self):
        entry = self.selected()
        if entry:
            self._confirm(entry, entry.capacity)

    def _confirm(self, item, capacity):
        if not capacity:
            self.status.set("暂无可用容量，仍可浏览和提问。")
            key = item if isinstance(item, Model) else item.key
            messagebox.showinfo(
                "暂无可用容量",
                f"{item.name}\n{key.quantization}   ·   上下文 {key.context}   ·   "
                f"{size(item.size_bytes)}   ·   共 {key.layers} 层\n请检查运行库、显卡或剩余显存。",
                parent=self.root,
            )
            return
        self.status.set("已检查模型，请确认共享。")
        owner = self.session
        limit = ShareDialog(self.root, item, capacity).result
        if not limit or self.session is not owner or not owner.connected:
            self.status.set("已取消共享。")
            return
        if isinstance(item, Model):
            job = owner.publish(item, limit)
        else:
            job = owner.contribute(item.key, limit)
        self._action(
            job,
            lambda _: self._notice("已登记，等待凑齐、加载和验证。"),
            "共享失败，请检查文件、模型是否在线、显卡占用和剩余显存。",
            "正在核验文件和显存，登记算力…",
        )

    def withdraw(self):
        self._action(
            self.session.withdraw(),
            lambda _: self._notice("已停止共享。"),
            "停止共享未获确认，请检查连接。",
        )

    def challenge(self):
        self._action(
            self.session.check(),
            lambda ok: self._notice("可用性检查通过。" if ok else "可用性检查未通过。"),
            "仅等待分配的设备可参与，请检查共享状态。",
        )

    def release(self):
        self._action(
            self.session.lend(),
            lambda _: self._notice("已申请让出，本机仍参与组队。"),
            "仅已验证且空闲的组可让出。",
        )

    def show_details(self):
        e = self.selected()
        if not e:
            return
        win = tk.Toplevel(self.root)
        self.detail_windows.add(win)
        win.bind(
            "<Destroy>",
            lambda event: self.detail_windows.discard(win) if event.widget is win else None,
        )
        win.title("各组快照  ·  层数从 1 开始")
        text = ScrolledText(
            win, width=76, height=18, padx=18, pady=18, bd=0, font=(FONT, -14), wrap="word"
        )
        text.pack(fill="both", expand=True)
        text.insert(
            "end",
            f"{e.name}\n{e.key.digest}\n\n{summary(e, pledged=self.capacity if self.key == e.key else 0)}\n\n",
        )
        for path in (*e.ready, *e.loading):
            state = "调配中" if path in e.loading else "工作中" if path in e.busy else "空闲"
            text.insert("end", f"{state}   ·   {route_text(path)}\n")
        text.insert("end", "\n下组缺少的层\n" + "、".join(str(i + 1) for i in e.missing))
        text.insert(
            "end",
            "\n\n各层空闲候选数（同一设备可重复出现）\n"
            + "    ".join(f"第 {i + 1} 层  {n}" for i, n in enumerate(e.availability)),
        )
        text.configure(state="disabled")

    def send(self, event=None):
        entry = self.selected()
        if self.chat or self.busy or not entry or len(entry.ready) == len(entry.busy):
            return "break"
        prompt = self.prompt.get("1.0", "end").strip()
        if not prompt or len(prompt.encode()) > 8192:
            self.progress.set("请输入问题，最多 8192 字节。")
            return "break"
        self.write(f"{entry.name}   ·   ", clear=True)
        self.progress.set("正在选路和生成，请等待完成确认…")
        self.chat = self._submit(
            self.session.chat(entry.key, prompt),
            self._answer,
            lambda: self._answer(None),
            background=True,
        )
        self.render()
        return "break"

    def _answer(self, answer):
        self.chat = None
        self.progress.set(answer_status(answer) if answer else INCOMPLETE)
        if answer and answer.complete:
            shares = "    ".join(
                f"{device[:8]}  {units}" for device, units in answer.shares.items()
            )
            self.write("\n\n本单试算   ·   " + shares)
        self.refresh()

    def abort(self):
        if self.chat:
            self.chat.cancel()
