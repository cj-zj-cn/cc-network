"""Lightweight Tk drawing primitives for the native model directory."""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import font

FONT = "Microsoft YaHei UI"
LATIN = "Segoe UI"
PAPER = "#f2f5f8"
WHITE = "#ffffff"
INK = "#152e3b"
NAVY = "#102634"
TEAL = "#007769"
MINT = "#62e5c4"
PALE = "#e4f6f1"
LINE = "#dfe7ed"
MUTED = "#607687"


def box(parent, color=WHITE, **kwargs):
    return tk.Frame(parent, bg=color, bd=0, highlightthickness=0, **kwargs)


def label(parent, text, size=14, color=INK, bold=False, **kwargs):
    source = {"textvariable": text} if isinstance(text, tk.Variable) else {"text": text}
    return tk.Label(
        parent,
        **source,
        fg=color,
        bg=parent["bg"],
        font=(FONT, -size, "bold" if bold else "normal"),
        anchor="w",
        justify="left",
        bd=0,
        padx=0,
        pady=0,
        **kwargs,
    )


def action(parent, title, fn, kind="light", **kwargs):
    bg, fg, hover = {
        "teal": (TEAL, WHITE, "#005c52"),
        "light": ("#e9f1f4", INK, "#dbe6eb"),
        "plain": (parent["bg"], TEAL, "#e5f4f0"),
        "dark": ("#233f4e", WHITE, "#325464"),
    }[kind]
    opts = dict(font=(FONT, -14, "bold"), padx=14, pady=7)
    opts.update(kwargs)
    b = tk.Button(
        parent,
        text=title,
        command=fn,
        relief="flat",
        bd=0,
        highlightthickness=0,
        cursor="hand2",
        bg=bg,
        fg=fg,
        activebackground=hover,
        activeforeground=fg,
        disabledforeground="#93abae",
        **opts,
    )
    b.bind("<Enter>", lambda _: b.configure(bg=hover) if str(b["state"]) == "normal" else None)
    b.bind("<Leave>", lambda _: b.configure(bg=bg))
    return b


def canvas(parent, **kwargs):
    return tk.Canvas(parent, bg=parent["bg"], bd=0, highlightthickness=0, **kwargs)


def trim(widget, value, face, width):
    face = font.Font(widget, font=face)
    if face.measure(value) <= width:
        return value
    left, right = 0, len(value)
    while left < right:
        middle = (left + right + 1) // 2
        if face.measure(value[:middle] + "…") <= width:
            left = middle
        else:
            right = middle - 1
    return value[:left] + "…"


def layers(c, x, y, colors, radius=17):
    """Draw the three stacked planes of the CC mark."""
    for i, tone in enumerate(colors):
        base = y + (1 - i) * radius * 0.43
        c.create_polygon(
            x - radius,
            base,
            x,
            base + radius * 0.5,
            x + radius,
            base,
            x,
            base - radius * 0.5,
            fill=tone,
            outline=c["bg"],
            width=1,
        )


TONES = {
    "14B": ("#0b645a", "#27ae92", "#71dfbe"),
    "3B": ("#2446a8", "#4979d9", "#a0c8ff"),
    "7B": ("#5e45a4", "#866ad1", "#cebaff"),
    "32B": ("#a04d12", "#db803c", "#ffc291"),
    "72B": ("#185874", "#3394ab", "#84ddea"),
    "": ("#3c5261", "#718a99", "#aec7d7"),
}


def artwork(c, item):
    """Decorative network mesh, independent of any live node count."""
    c.delete("all")
    w = c.winfo_width()
    previous = []
    for j in range(6):
        line = []
        for i in range(19):
            x = w - 115 + 8 * i
            y = 7 + j * 14 + 11 * math.sin(i / 3 + j / 2)
            line.extend((x, y))
            if j:
                c.create_line(x, y, previous[i * 2], previous[i * 2 + 1], fill="#26505b")
            if (i + j) % 3 == 0:
                c.create_oval(x - 1.6, y - 1.6, x + 1.6, y + 1.6, fill="#53948e", outline="")
        c.create_line(*line, fill="#31656a")
        previous = line
    c.create_text(18, 19, text="所选模型", anchor="w", fill="#94cfc4", font=(FONT, -12))
    title = "Qwen2.5  " + item.scale if item.scale else item.title
    face = (LATIN, -23, "bold")
    c.create_text(17, 48, text=trim(c, title, face, w - 58), anchor="w", fill=WHITE, font=face)
    info = item.model.quantization if item.model else ("Q4_K_M" if item.automatic else "GGUF")
    detail = [info]
    if item.size:
        detail.append(f"{item.size / (1 << 30):.2f} GiB")
    if item.model or item.automatic:
        detail.append(f"{item.model.layers if item.model else 48} 层")
    c.create_text(
        18, 77, text="    /    ".join(detail), anchor="w", fill=MINT, font=(FONT, -13, "bold")
    )


class ModelList(tk.Frame):
    """One keyboard-focusable, scrollable model table."""

    HEADER = 36
    HEIGHT = 75

    def __init__(self, parent, select, use):
        super().__init__(parent, bg=WHITE, bd=0, highlightthickness=1, highlightbackground=LINE)
        self.select, self.use = select, use
        self.heading = canvas(self, height=self.HEADER, width=1)
        self.heading.pack(fill="x")
        self.view = c = canvas(self, width=1, height=1, takefocus=1)
        c.pack(fill="both", expand=True)
        self.rows = []
        self.active = None
        self.offset = 0
        self.hover = None
        self.empty_text = "暂无匹配的模型"
        self.scroll = tk.Scrollbar(self, command=self.scroll_to, width=13)
        c.bind("<Configure>", lambda _: self.paint())
        c.bind("<Button-1>", self._click)
        c.bind("<Double-Button-1>", lambda event: self._click(event, True))
        c.bind("<Motion>", self._motion)
        c.bind("<Leave>", lambda _: self._highlight(None))
        c.bind("<MouseWheel>", lambda event: self._scroll(-1 if event.delta > 0 else 1))
        c.bind("<Up>", lambda _: self._step(-1))
        c.bind("<Down>", lambda _: self._step(1))
        c.bind("<Return>", lambda _: self.use() if self.rows else None)

    def _motion(self, event):
        idx = self.offset + event.y // self.HEIGHT
        self._highlight(idx if 0 <= idx < len(self.rows) else None)

    def _highlight(self, idx):
        if self.hover != idx:
            self.hover = idx
            self.view.configure(cursor="hand2" if idx is not None else "")
            self.paint()

    def _click(self, event, launch=False):
        self.view.focus_set()
        idx = self.offset + event.y // self.HEIGHT
        if 0 <= idx < len(self.rows):
            self.select(self.rows[idx])
            if launch:
                self.use()

    def _step(self, step):
        if not self.rows:
            return
        index = self.rows.index(self.active) if self.active in self.rows else 0
        self.select(self.rows[max(0, min(len(self.rows) - 1, index + step))])

    def _scroll(self, step):
        self.offset += step
        self.paint()

    def scroll_to(self, op, value, units=None):
        if op == "moveto":
            self.offset = round(float(value) * len(self.rows))
            self.paint()
        else:
            self._scroll(int(value) * (self._count() if units == "pages" else 1))

    def _count(self):
        return max(1, self.view.winfo_height() // self.HEIGHT)

    def update_rows(self, rows, active, empty_text):
        if rows != self.rows:
            self.offset = 0
        self.rows = rows
        self.active = active
        self.empty_text = empty_text
        if active in rows:
            idx = rows.index(active)
            self.offset = min(idx, max(self.offset, idx + 1 - self._count()))
        self.paint()

    def paint(self):
        c = self.view
        if c.winfo_width() < 2:
            return
        count = self._count()
        total = len(self.rows)
        w = c.winfo_width()
        self.offset = max(0, min(self.offset, total - count))
        if total > count:
            self.scroll.place(relx=1, y=self.HEADER, anchor="ne", relheight=1, height=-self.HEADER)
            self.scroll.set(self.offset / total, (self.offset + count) / total)
            w -= 14
        else:
            self.scroll.place_forget()
        h = self.heading
        h.delete("all")
        h.configure(bg="#f9fbfc")
        right = w - 68
        network_x = w - 178
        h.create_text(
            20,
            18,
            text=f"模型名称    /    {total}",
            anchor="w",
            font=(FONT, -13, "bold"),
            fill=MUTED,
        )
        for x, text in [(network_x, "在线节点"), (right, "本机状态")]:
            h.create_text(x, 18, text=text, font=(FONT, -13, "bold"), fill=MUTED)
        c.delete("all")
        if not self.rows:
            c.create_text(w // 2, 75, text=self.empty_text, font=(FONT, -15), fill=MUTED)
        for i, entry in enumerate(self.rows[self.offset : self.offset + count + 1]):
            top = i * self.HEIGHT
            selected = entry is self.active
            fill = (
                "#e9f8f4" if selected else ("#f4f8fa" if i + self.offset == self.hover else WHITE)
            )
            c.create_rectangle(0, top, w, top + self.HEIGHT, fill=fill, outline="")
            c.create_line(0, top, w, top, fill=LINE)
            if selected:
                c.create_rectangle(0, top, 4, top + self.HEIGHT, fill=TEAL, outline="")
            layers(c, 37, top + 37, TONES[entry.scale], 20)
            title = (LATIN, -17, "bold")
            limit = network_x - 112
            c.create_text(
                73,
                top + 25,
                anchor="w",
                text=trim(c, entry.title, title, limit),
                font=title,
                fill=INK,
            )
            detail = entry.filename
            if entry.model and not entry.automatic:
                detail = f"{entry.model.quantization}   ·   {entry.size / (1 << 30):.2f} GiB   ·   {entry.model.layers} 层"
            elif not entry.automatic:
                detail = "GGUF   ·   Qwen 官方模型库"
            c.create_text(
                73,
                top + 50,
                anchor="w",
                text=trim(c, detail, (FONT, -12), limit),
                font=(FONT, -12),
                fill=MUTED,
            )
            c.create_text(network_x, top + 37, text="—", font=(FONT, -14), fill=MUTED)
            text, color = (
                ("已校验", TEAL)
                if entry.model
                else ("可下载", "#375fa3")
                if entry.automatic
                else ("未加载", MUTED)
            )
            c.create_oval(right - 33, top + 34, right - 27, top + 40, fill=color, outline="")
            c.create_text(right + 6, top + 37, text=text, fill=color, font=(FONT, -13, "bold"))
