"""CC Network desktop pilot. Model browser and Windows diagnostics."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import tempfile
import threading
import time

import httpx

from mycellm.accounting.cc_ledger import CCLedger, SUPPLY, UNIT, PoolQuote, Quote
from mycellm.inference.base import InferenceRequest
from mycellm.inference.local_models import is_cloud_model
from mycellm.inference.openai_compat import OpenAICompatibleBackend

OLLAMA = "http://127.0.0.1:11434"


async def discover() -> list[str]:
    """Read installed models only. Exclude known Ollama cloud references."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=4) as client:
            response = await client.get(f"{OLLAMA}/api/tags")
            response.raise_for_status()
            items = response.json()["models"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("请先启动 Ollama，然后点击「刷新模型」。") from exc
    return sorted({
        row["name"] for row in items if isinstance(row, dict)
        and isinstance(row.get("name"), str) and row["name"].strip()
        and not is_cloud_model(row["name"], row)
    })


async def ask(model: str, prompt: str, emit) -> tuple[int, int]:
    if not prompt.strip():
        raise ValueError("请先输入问题。")
    if model not in await discover():
        raise ValueError("本机找不到此模型，请刷新模型列表。")
    backend = OpenAICompatibleBackend()
    await backend.load_model("", name=model, api_base=f"{OLLAMA}/v1", api_model=model,
                             timeout=180, trust_env=False)
    request = InferenceRequest(model=model, messages=[{"role": "user", "content": prompt}],
                               max_tokens=1024, temperature=0.2)
    inputs = outputs = 0
    received = False
    try:
        async for chunk in backend.generate_stream(request):
            if chunk.text:
                emit(chunk.text)
                received = True
            if chunk.prompt_tokens is not None:
                inputs = chunk.prompt_tokens
            if chunk.completion_tokens is not None:
                outputs = chunk.completion_tokens
        if not received:
            raise RuntimeError("模型没有返回文字。请确认它支持聊天，或换一个模型。")
        return inputs, outputs
    finally:
        await backend.unload_model(model)


def check_ledger() -> tuple[int, int, int]:
    """Exercise a real SQLite transaction, including a duplicate after reopen."""
    with tempfile.TemporaryDirectory(prefix="cc-check-") as folder:
        path = Path(folder) / "check.sqlite"
        ledger = CCLedger(path)
        ledger.initialize({"buyer": UNIT, "reserve": SUPPLY - UNIT})
        quote = Quote("buyer", "provider", "demo", 1000, 500, 2, 8, int(time.time()) + 120)
        ledger.reserve("demo", quote)
        bill = ledger.settle("demo", 250)
        ledger = CCLedger(path)
        if (ledger.settle("demo", 250) != bill or ledger.total() != SUPPLY
                or ledger.balance("buyer") != UNIT - bill.paid
                or ledger.balance("provider") != bill.paid
                or (bill.held, bill.paid, bill.refund) != (6_000_000_000, 4_000_000_000, 2_000_000_000)):
            raise RuntimeError("账本自检未通过。")
        return bill.held, bill.paid, bill.refund


def check_pool_ledger() -> dict:
    """Run the local test-CC lifecycle in a disposable ledger."""
    with tempfile.TemporaryDirectory(prefix="cc-pool-check-") as folder:
        path = Path(folder) / "pool.sqlite"
        ledger = CCLedger(path)
        ledger.initialize({"buyer": UNIT, "reserve": SUPPLY - UNIT})
        quote = PoolQuote("buyer", "demo-pool", 6, 1000, 500, 2, 8, 120)
        hold = ledger.reserve("order", quote, now=10)
        layers = {"first": 1, "middle": 2, "last": 3}
        ledger.begin_attempt("order", "first-route", quote.model_digest, layers, now=11)
        ledger = CCLedger(path)
        ledger.begin_attempt("order", "new-route", quote.model_digest, layers, previous="first-route", now=12)
        try:
            ledger.settle_pool("order", "first-route", 1000, 125, now=13)
        except ValueError:
            pass
        else:
            raise RuntimeError("旧路径的回执未被拒绝。")
        bill = ledger.settle_pool("order", "new-route", 1000, 125, now=13)
        duplicate = CCLedger(path).settle_pool("order", "new-route", 1000, 125, now=14)
        ledger.reserve("failed", quote, now=15)
        ledger.begin_attempt("failed", "failed-route", quote.model_digest, layers, now=16)
        failed = ledger.refund_pool("failed", "failed-route")
        payouts = ledger.payouts("order")
        expected = {"first": 500_000_000, "middle": 1_000_000_000, "last": 1_500_000_000}
        if (hold.held != 6_000_000_000 or bill != duplicate or payouts != expected
                or failed.refund != hold.held or failed.state != "refunded"
                or ledger.balance("buyer") != UNIT - bill.paid or ledger.total() != SUPPLY
                or any(ledger.balance(device) != amount for device, amount in expected.items())):
            raise RuntimeError("公共算力池测试账本自检未通过。")
        return {
            "held": bill.held, "paid": bill.paid, "refund": bill.refund,
            "payouts": payouts, "failed_refund": failed.refund,
        }


class Window:
    """Only the main thread touches Tk. Workers deliver text through a queue."""

    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        self.root = root
        self.events = SimpleQueue()
        self.busy = False
        root.title("CC Network · 本机推理")
        root.minsize(610, 490)
        root.geometry("780x610")
        bg, ink, teal = "#f3f6f7", "#152c36", "#006c60"
        regular = ("Microsoft YaHei UI", 10)
        root.configure(bg=bg)
        root.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(3, weight=1)
        root.option_add("*Font", regular)
        root.option_add("*TCombobox*Listbox.font", regular)

        def button(parent, title, command, primary=False):
            return tk.Button(parent, text=title, command=command, fg="white" if primary else ink,
                             bg=teal if primary else "#dfe9eb", relief="flat", bd=0,
                             padx=16, pady=7, cursor="hand2")

        head = tk.Frame(root, bg=ink, padx=24, pady=18)
        head.grid(row=0, column=0, sticky="ew")
        tk.Label(head, text="CC Network", font=("Segoe UI", 17, "bold"),
                 fg="white", bg=ink).pack(side="left")
        tk.Label(head, text="本机推理    /    未接入公网", fg="#a6e2d8", bg=ink).pack(side="right")
        bar = tk.Frame(root, bg=bg)
        bar.grid(row=1, column=0, padx=24, pady=(18, 8), sticky="ew")
        tk.Label(bar, text="Ollama 模型", fg=ink, bg=bg).pack(side="left")
        self.model = ttk.Combobox(bar, state="readonly", font=regular)
        self.model.pack(side="left", fill="x", expand=True, padx=12)
        self.refresh = button(bar, "刷新模型", self.load)
        self.refresh.pack(side="right")
        self.status = tk.StringVar(value="正在检查本机模型…")
        tk.Label(root, textvariable=self.status, bg=bg, fg=teal, anchor="w").grid(
            row=2, column=0, padx=24, pady=(0, 10), sticky="ew")
        self.output = ScrolledText(root, height=8, wrap="word", bg="white", fg=ink, bd=0,
                                   font=("Microsoft YaHei UI", 11), padx=14, pady=14, spacing3=4)
        self.output.grid(row=3, column=0, sticky="nsew", padx=24)
        self.write("选择已安装的模型，输入问题即可开始。每次提问相互独立。", clear=True)
        self.prompt = tk.Text(root, height=4, wrap="word", font=("Microsoft YaHei UI", 11),
                              bg="white", fg=ink, padx=12, pady=9, bd=0, highlightthickness=1,
                              highlightbackground="#c4d5d9", highlightcolor=teal, undo=True)
        self.prompt.grid(row=4, column=0, sticky="ew", padx=24, pady=14)
        self.prompt.bind("<Control-Return>", self.submit)
        footer = tk.Frame(root, bg=bg)
        footer.grid(row=5, column=0, sticky="ew", padx=24, pady=(0, 20))
        button(footer, "账本自检", self.check).pack(side="left")
        tk.Label(footer, text="仅测试，不扣费", bg=bg, fg="#576f76").pack(side="left", padx=10)
        self.send = button(footer, "发送   Ctrl + Enter", self.submit, True)
        self.send.pack(side="right")
        self.prompt.focus_set()
        self.root.after(50, self.drain)

    def write(self, text, clear=False):
        self.output.configure(state="normal")
        if clear:
            self.output.delete("1.0", "end")
        self.output.insert("end", text)
        self.output.see("end")
        self.output.configure(state="disabled")

    def check(self):
        from tkinter import messagebox
        try:
            check_ledger()
            check_pool_ledger()
        except Exception as exc:
            messagebox.showerror("自检未通过", str(exc))
            return
        messagebox.showinfo("测试 CC 账本自检通过",
                            "公共池预留 0.006 测试 CC，向三个节点分账 0.003，退回 0.003。\n"
                            "失败订单全额退款，旧路径回执被拒绝，新路径重复提交不重复分账。\n\n"
                            "临时账本已清除。")

    def launch(self, kind, job):
        self.busy = True
        self.send.configure(state="disabled")
        self.refresh.configure(state="disabled")
        self.model.configure(state="disabled")

        def run():
            try:
                self.events.put((kind, asyncio.run(job)))
            except (RuntimeError, ValueError) as exc:
                self.events.put(("error", str(exc)))
            except Exception:
                self.events.put(("error", "请求失败，请检查 Ollama 和显存占用后重试。"))

        threading.Thread(target=run, daemon=True).start()

    def load(self):
        self.status.set("正在检查本机模型…")
        self.launch("models", discover())

    def submit(self, event=None):
        if self.busy or not self.model.get():
            return "break"
        text = self.prompt.get("1.0", "end").strip()
        if not text:
            self.status.set("请先输入问题。")
            return "break"
        self.write("", clear=True)
        self.status.set("正在生成回答，首次加载模型可能需要几分钟…")
        self.launch("usage", ask(self.model.get(), text, lambda s: self.events.put(("text", s))))
        return "break"

    def drain(self):
        while not self.events.empty():
            try:
                kind, data = self.events.get_nowait()
            except Empty:
                break
            if kind == "text":
                self.write(data)
                continue
            if kind == "models":
                self.model.configure(values=data)
                self.model.set(self.model.get() if self.model.get() in data else (data[0] if data else ""))
                self.status.set("模型已就绪" if data else "未发现本机模型，请先在 Ollama 下载聊天模型。")
            elif kind == "usage":
                self.status.set(f"回答完成    ·    输入 {data[0]} Token    ·    输出 {data[1]} Token")
            else:
                self.status.set(data)
            self.busy = False
            self.model.configure(state="readonly")
            self.send.configure(state="normal" if self.model.get() else "disabled")
            self.refresh.configure(state="normal")
        self.root.after(45, self.drain)


def main():
    import tkinter as tk

    parser = argparse.ArgumentParser()
    parser.add_argument("--check", type=Path, help="Write a new local diagnostics JSON file and exit")
    parser.add_argument("--model", help="Optional installed model for a real arithmetic check")
    diagnostics = parser.add_mutually_exclusive_group()
    diagnostics.add_argument("--paired-test", action="store_true", help="Open paired diagnostics")
    diagnostics.add_argument("--legacy-lobby", action="store_true", help="Open the legacy test lobby")
    args = parser.parse_args()
    from mycellm.cluster.hall_ui import Hall

    root = tk.Tk()
    if args.check:
        from mycellm.cluster.desktop import Lobby
        from mycellm.cluster.paired_ui import open_paired

        root.withdraw()
        hall = Hall(root, start=False)
        legacy = tk.Toplevel(root)
        legacy.withdraw()
        Lobby(legacy)
        local = tk.Toplevel(root)
        local.withdraw()
        Window(local)
        paired = open_paired(root)
        paired.window.withdraw()
        root.update_idletasks()
        paired.close()
        hall.close()
        result = {
            "ledger": check_ledger(), "pool_ledger": check_pool_ledger(),
            "window": "ok", "lobby": "ok", "paired": "ok", "hall": "ok",
        }
        if args.model:
            parts = []
            result["usage"] = asyncio.run(ask(args.model, "Return only the number 17 + 25.", parts.append))
            result["answer"] = "".join(parts)
        with args.check.open("x", encoding="utf-8") as report:
            json.dump(result, report, ensure_ascii=False)
        return
    if args.paired_test:
        from mycellm.cluster.paired_ui import open_paired

        root.withdraw()
        paired = open_paired(root)

        def exit_after_cleanup(event):
            if event.widget is paired.window:
                root.after_idle(root.destroy)

        paired.window.bind("<Destroy>", exit_after_cleanup, add="+")
    elif args.legacy_lobby:
        from mycellm.cluster.desktop import Lobby

        Lobby(root)
    else:
        Hall(root)
    root.mainloop()


if __name__ == "__main__":
    main()
