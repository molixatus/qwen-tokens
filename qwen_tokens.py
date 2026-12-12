"""Qwen Tokens: a small always-on-top token meter for local llama.cpp servers.

    ● 48.8 tok/s · 1.2K tok · 687 ppts | 39.4K / 131.1K [=====     ]

  tok/s       output tokens per second (live while generating, last value when idle)
  tok         output tokens generated for the current prompt (resets on each new prompt)
  ppts        prompt tokens processed per second
  used / ctx  context used by the latest request, out of the server's n_ctx

Watches one or more llama-servers (one row each) and can find them by itself.
Drag to move. Double-click to toggle compact. Right-click (bar or tray icon) for settings.
Usage: qwen_tokens [--url http://127.0.0.1:8080 [--url ...]]
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from concurrent.futures import ThreadPoolExecutor

APP_NAME = "Qwen Tokens"
APP_ID = "QwenTokens"
VERSION = "1.1.0"
DEFAULT_URL = "http://127.0.0.1:8080"
POLL_S = 0.5
NAME_RETRY_S = 10
IDLE_RESET_S = 20  # "each turn" mode: a new request after this much idle starts a new count
BAR_W, BAR_H = 60, 8
# probed when the listening ports can't be listed (non-Windows)
COMMON_PORTS = [*range(8000, 8100), *range(5000, 5011), 1234, 3000, 7860, 9000, 9090, 10000, 11434]

CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_ID)
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

BG = "#111214"
FG = "#e6e6e6"
DIM = "#8b8d93"
SEP = "#3a3c42"
BAR_BG = "#2a2c31"
GREEN = "#3ddc97"
YELLOW = "#f0b429"
RED = "#ef5350"
FONT = ("Segoe UI Semibold", 10)
FONT_DIM = ("Segoe UI", 10)
FONT_SMALL = ("Segoe UI", 9)


# --------------------------------------------------------------------------- config

DEFAULTS = {
    "servers": [DEFAULT_URL],
    "auto_find": True,  # at startup, add any llama-servers found running
    "x": None,
    "y": None,
    "compact": False,
    "opacity": 0.95,
    "topmost": True,
    "visible": True,
    "total_reset": "request",  # "request": every request to the server; "turn": after IDLE_RESET_S idle
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            stored = json.load(f)
        if "servers" not in stored and stored.get("server_url"):  # 1.0 config
            stored["servers"] = [stored["server_url"]]
        stored.pop("server_url", None)
        cfg.update(stored)
    except (OSError, ValueError):
        pass
    cfg["servers"] = [u for u in (normalize_url(s) for s in cfg.get("servers") or []) if u] or [DEFAULT_URL]
    return cfg


def save_config(cfg: dict) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- windows bits

def single_instance() -> bool:
    """True if this is the only running copy (Windows named mutex)."""
    if sys.platform != "win32":
        return True
    import ctypes

    ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\{APP_ID}SingleInstance")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def launch_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.exists(pyw) else sys.executable
    return f'"{exe}" "{os.path.abspath(__file__)}"'


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_ID)
            return True
    except OSError:
        return False


def set_startup(enabled: bool) -> None:
    if sys.platform != "win32":
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, APP_ID, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(k, APP_ID)
            except OSError:
                pass


# --------------------------------------------------------------------------- servers

def fmt_k(n: float) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else f"{int(n)}"


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    for suffix in ("/slots", "/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url


def port_of(url: str) -> str:
    m = re.search(r":(\d+)$", url)
    return f":{m.group(1)}" if m else url.split("://")[-1]


def fetch_json(url: str, timeout: float):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def model_name(url: str, timeout: float = 2) -> str:
    """Short model name from /v1/models: the alias if set, else the .gguf file name."""
    try:
        data = fetch_json(f"{url}/v1/models", timeout)
    except Exception:  # noqa: BLE001
        return ""
    name = ""
    if isinstance(data, dict):
        if data.get("data"):
            name = data["data"][0].get("id", "")
        elif data.get("models"):
            name = data["models"][0].get("name") or data["models"][0].get("model", "")
    name = re.split(r"[\\/]", name)[-1]
    name = re.sub(r"\.gguf$", "", name, flags=re.I)
    name = re.sub(r"-\d{5}-of-\d{5}$", "", name)
    return name[:28]


def is_llama_slots(data) -> bool:
    return isinstance(data, list) and bool(data) and isinstance(data[0], dict) and "n_ctx" in data[0]


def listening_ports() -> list[int]:
    """Local TCP ports in LISTENING state (Windows: netstat). Empty if they can't be listed."""
    if sys.platform != "win32":
        return []
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:  # noqa: BLE001
        return []
    ports = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "TCP" and parts[3] == "LISTENING":
            addr, _, port = parts[1].rpartition(":")
            if addr in ("127.0.0.1", "0.0.0.0", "[::]", "[::1]") and port.isdigit():
                ports.add(int(port))
    return sorted(ports)


def find_servers() -> list[dict]:
    """Finds llama-servers on this machine: [{url, name, slots, ctx}], sorted by port."""
    ports = listening_ports() or COMMON_PORTS

    def probe(port: int):
        url = f"http://127.0.0.1:{port}"
        try:
            data = fetch_json(f"{url}/slots", 0.8)
        except Exception:  # noqa: BLE001
            return None
        if not is_llama_slots(data):
            return None
        return {"url": url, "name": model_name(url, 1.5), "slots": len(data), "ctx": data[0].get("n_ctx", 0)}

    with ThreadPoolExecutor(max_workers=32) as pool:
        found = [r for r in pool.map(probe, ports) if r]
    return sorted(found, key=lambda r: int(port_of(r["url"])[1:]))


def check_server(url: str) -> str:
    """One-line verdict on whether url is a llama-server with /slots."""
    try:
        data = fetch_json(f"{url}/slots", 3)
    except Exception as e:  # noqa: BLE001
        return f"✗ Not reachable: {e}"
    if not is_llama_slots(data):
        return "✗ Reached it, but /slots didn't answer like llama-server"
    name = model_name(url)
    return f"✓ {name or 'llama-server'}: {len(data)} slot(s), context {fmt_k(data[0].get('n_ctx', 0))}"


class Poller:
    """Polls one llama-server's /slots and derives live rates from what changed."""

    def __init__(self, url: str, reset_mode: str = "request"):
        self.url = url
        self.name = ""
        self._name_at = 0.0
        self.prev: dict[int, tuple] = {}  # slot -> (task, decoded, prompt_done, t_decoded, t_prompt)
        self.out_rate = 0.0
        self.pp_rate = 0.0
        self.used = 0
        self.ctx = 0
        self.busy = False
        self.up = False
        self.error = ""
        self._fails = 0
        self.reset_mode = reset_mode
        self.total = 0  # output tokens for the current prompt
        self._base = 0  # finished requests' output in this turn ("turn" mode)
        self._cur_task = None
        self._cur_decoded = 0
        self._last_busy = 0.0
        self.lock = threading.Lock()
        self._stop = threading.Event()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "url": self.url, "name": self.name, "up": self.up, "busy": self.busy, "total": self.total,
                "out_rate": self.out_rate, "pp_rate": self.pp_rate, "used": self.used, "ctx": self.ctx,
            }

    def poll_once(self) -> None:
        try:
            slots = fetch_json(f"{self.url}/slots", 4)
            if not isinstance(slots, list):
                raise ValueError("unexpected /slots response")
        except Exception as e:  # noqa: BLE001
            # a busy server can be slow to answer: only call it offline after a few misses in a row
            self._fails += 1
            if self._fails >= 3 or not self.up:
                with self.lock:
                    self.up, self.busy, self.error = False, False, str(e)
            return
        self._fails = 0

        now = time.monotonic()
        if not self.name and now - self._name_at > NAME_RETRY_S:
            self._name_at = now
            self.name = model_name(self.url)

        busy_any = False
        best = None  # (n_ctx, used, task, decoded) of the slot to report
        for s in slots:
            sid = s.get("id", 0)
            task = s.get("id_task", -1)
            decoded = ((s.get("next_token") or [{}])[0] or {}).get("n_decoded", 0) or 0
            p_total = s.get("n_prompt_tokens", 0) or 0
            p_done = s.get("n_prompt_tokens_processed", 0) or 0
            processing = bool(s.get("is_processing"))

            prev = self.prev.get(sid)
            if prev and prev[0] == task and processing:
                t_dec, t_pp = prev[3], prev[4]
                with self.lock:
                    if decoded > prev[1]:
                        self.out_rate = (decoded - prev[1]) / max(now - t_dec, 1e-3)
                        t_dec = now
                    if p_done > prev[2]:
                        # prompt progress arrives in batch-sized jumps: time it between jumps
                        self.pp_rate = (p_done - prev[2]) / max(now - t_pp, 1e-3)
                        t_pp = now
                self.prev[sid] = (task, max(decoded, prev[1]), max(p_done, prev[2]), t_dec, t_pp)
            else:
                self.prev[sid] = (task, decoded, p_done, now, now)

            used = p_total + decoded
            entry = (s.get("n_ctx", 0), used, task, decoded)
            if processing:
                if not busy_any or used > best[1]:
                    best = entry
                busy_any = True
            elif not busy_any and (best is None or used > best[1]):
                best = entry

        with self.lock:
            self.up, self.busy, self.error = True, busy_any, ""
            if best:
                self.ctx = best[0]
                if best[1] > 0:
                    self.used = best[1]
            if busy_any and best:
                self._count(best[2], best[3], now)
                self._last_busy = now

    def _count(self, task, decoded: int, now: float) -> None:
        """Running output total for the current prompt (caller holds the lock)."""
        if task != self._cur_task:
            new_turn = self.reset_mode == "request" or now - self._last_busy > IDLE_RESET_S
            self._base = 0 if new_turn else self._base + self._cur_decoded
            self._cur_task, self._cur_decoded = task, 0
        self._cur_decoded = max(self._cur_decoded, decoded)
        self.total = self._base + self._cur_decoded

    def start(self) -> "Poller":
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(POLL_S)


# --------------------------------------------------------------------------- icon + tray

def draw_icon(size: int = 256, active: bool = True):
    """The app icon: dark rounded square, rising bars, a context bar. Needs Pillow."""
    from PIL import Image, ImageDraw

    S = 256
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((8, 8, S - 8, S - 8), radius=48, fill=BG)
    accent = GREEN if active else "#6b6e75"
    for i, h in enumerate((70, 110, 150)):
        x0 = 52 + i * 56
        d.rounded_rectangle((x0, 190 - h, x0 + 40, 190), radius=8, fill=accent if i < 2 else FG)
    d.rounded_rectangle((52, 206, S - 52, 220), radius=7, fill=BAR_BG)
    d.rounded_rectangle((52, 206, 150, 220), radius=7, fill=accent)
    return img if size == S else img.resize((size, size), Image.LANCZOS)


class Tray:
    """Windows tray icon (pystray). Its menu runs on another thread, so actions are queued to Tk."""

    def __init__(self, meter: "Meter"):
        self.m = meter
        self.icon = None
        self.ok = False
        self._title = ""
        self._active = None
        try:
            import pystray
            from pystray import Menu, MenuItem as Item
        except ImportError:
            return  # runs without a tray icon (pip install pystray pillow)

        def do(fn):
            return lambda _icon=None, _item=None: self.m.commands.put(fn)

        cfg = self.m.cfg
        menu = Menu(
            Item("Show bar", do(lambda: self.m.set_visible(not cfg["visible"])),
                 checked=lambda _i: bool(cfg["visible"]), default=True),
            Item("Servers…", do(self.m.open_servers)),
            Item("Find servers now", do(lambda: self.m.auto_find(report=True))),
            Menu.SEPARATOR,
            Item("Compact", do(lambda: self.m.toggle_compact(flip=True)), checked=lambda _i: bool(cfg["compact"])),
            Item("Always on top", do(self.m.flip_topmost), checked=lambda _i: bool(cfg["topmost"])),
            Item("Start with Windows", do(self.m.flip_startup), checked=lambda _i: startup_enabled(),
                 visible=sys.platform == "win32"),
            Menu.SEPARATOR,
            Item("Quit", do(self.m.quit)),
        )
        self._images = {True: draw_icon(64, True), False: draw_icon(64, False)}
        self.icon = pystray.Icon(APP_ID, self._images[False], APP_NAME, menu)
        self.icon.run_detached()
        self.ok = True

    def set_status(self, title: str, active: bool) -> None:
        if not self.icon:
            return
        if title != self._title:
            self._title = title
            self.icon.title = title[:127]  # Windows tooltip limit
        if active != self._active:
            self._active = active
            self.icon.icon = self._images[active]

    def notify(self, text: str) -> None:
        if self.icon:
            try:
                self.icon.notify(text, APP_NAME)
            except Exception:  # noqa: BLE001 - notifications are best-effort
                pass

    def refresh(self) -> None:
        if self.icon:
            self.icon.update_menu()

    def stop(self) -> None:
        if self.icon:
            self.icon.stop()


# --------------------------------------------------------------------------- servers dialog

def styled_button(parent, text, cmd, primary=False):
    return tk.Button(
        parent, text=text, command=cmd, font=FONT_DIM, relief="flat", padx=12, pady=3,
        bg=GREEN if primary else BAR_BG, fg=BG if primary else FG,
        activebackground=SEP, activeforeground=FG, cursor="hand2",
    )


class ServersDialog:
    """Centered, in-front window to manage the watched servers. Doesn't block the bar."""

    def __init__(self, meter: "Meter"):
        self.m = meter
        self.urls: list[str] = list(meter.cfg["servers"])
        self.labels: dict[str, str] = {}  # url -> status text shown in the list
        self.win = w = tk.Toplevel(meter.root)
        w.title(f"{APP_NAME}: servers")
        w.configure(bg=BG, padx=16, pady=14)
        w.resizable(False, False)
        w.attributes("-topmost", True)
        try:
            from PIL import ImageTk

            self._icon = ImageTk.PhotoImage(draw_icon(32))
            w.iconphoto(False, self._icon)
        except Exception:  # noqa: BLE001 - Pillow is optional
            pass

        tk.Label(w, text="llama-servers to watch", bg=BG, fg=FG, font=FONT).grid(row=0, column=0, columnspan=4, sticky="w")
        self.listbox = tk.Listbox(
            w, height=5, width=56, font=FONT_DIM, bg=BAR_BG, fg=FG, selectbackground=SEP, selectforeground=FG,
            relief="flat", highlightthickness=1, highlightcolor=GREEN, highlightbackground=SEP, activestyle="none",
        )
        self.listbox.grid(row=1, column=0, columnspan=4, sticky="we", pady=(6, 6))

        row2 = tk.Frame(w, bg=BG)
        row2.grid(row=2, column=0, columnspan=4, sticky="we")
        styled_button(row2, "Auto-find", self.auto_find, primary=True).pack(side="left")
        styled_button(row2, "Test", self.test).pack(side="left", padx=(6, 0))
        styled_button(row2, "Remove", self.remove).pack(side="left", padx=(6, 0))

        tk.Label(w, text="Add a server by URL", bg=BG, fg=DIM, font=FONT_SMALL).grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(12, 0))
        self.var = tk.StringVar()
        self.entry = tk.Entry(
            w, textvariable=self.var, font=FONT_DIM, bg=BAR_BG, fg=FG, insertbackground=FG, relief="flat",
            highlightthickness=1, highlightcolor=GREEN, highlightbackground=SEP,
        )
        self.entry.grid(row=4, column=0, columnspan=3, sticky="we", pady=(4, 0), ipady=4)
        styled_button(w, "Add", self.add).grid(row=4, column=3, sticky="e", padx=(6, 0), pady=(4, 0))
        self.entry.bind("<Return>", lambda _e: self.add())

        self.status = tk.Label(w, text="", bg=BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left", wraplength=420)
        self.status.grid(row=5, column=0, columnspan=4, sticky="we", pady=(10, 10))

        self.auto_var = tk.BooleanVar(value=bool(meter.cfg["auto_find"]))
        tk.Checkbutton(
            w, text="Find servers automatically at startup", variable=self.auto_var, bg=BG, fg=DIM,
            selectcolor=BAR_BG, activebackground=BG, activeforeground=FG, font=FONT_SMALL,
        ).grid(row=6, column=0, columnspan=2, sticky="w")
        styled_button(w, "Cancel", w.destroy).grid(row=6, column=2, sticky="e", padx=(6, 0))
        styled_button(w, "Save", self.save, primary=True).grid(row=6, column=3, sticky="e", padx=(6, 0))
        w.grid_columnconfigure(0, weight=1)
        w.bind("<Escape>", lambda _e: w.destroy())

        for p in meter.pollers.values():  # show what we already know
            s = p.snapshot()
            self.labels[s["url"]] = (f"{s['name'] or 'llama-server'} · ctx {fmt_k(s['ctx'])}" if s["up"] else "offline")
        self.render()

        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"+{(sw - w.winfo_reqwidth()) // 2}+{(sh - w.winfo_reqheight()) // 3}")
        w.deiconify()
        w.lift()
        w.focus_force()
        self.entry.focus_set()

    def alive(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def render(self) -> None:
        self.listbox.delete(0, "end")
        for u in self.urls:
            extra = self.labels.get(u, "")
            self.listbox.insert("end", f"{u}   {extra}" if extra else u)
        if not self.urls:
            self.listbox.insert("end", "(none: use Auto-find or add one below)")

    def say(self, text: str) -> None:
        if self.alive():
            color = GREEN if text.startswith("✓") else RED if text.startswith("✗") else DIM
            self.status.config(text=text, fg=color)

    def selected(self) -> str | None:
        sel = self.listbox.curselection()
        return self.urls[sel[0]] if sel and sel[0] < len(self.urls) else None

    def add(self) -> None:
        url = normalize_url(self.var.get())
        if not url:
            self.say("✗ Type a URL, e.g. http://127.0.0.1:8080")
            return
        if url not in self.urls:
            self.urls.append(url)
        self.var.set("")
        self.render()
        self.test(url)

    def remove(self) -> None:
        url = self.selected()
        if url:
            self.urls.remove(url)
            self.render()
            self.say(f"Removed {url}")
        else:
            self.say("Select a server in the list first.")

    def test(self, url: str | None = None) -> None:
        url = url or self.selected()
        if not url:
            self.say("Select a server in the list first.")
            return
        self.say(f"Checking {url}…")

        def work():
            verdict = check_server(url)

            def done():
                if not self.alive():
                    return
                self.labels[url] = verdict[2:] if verdict.startswith("✓") else "offline"
                self.render()
                self.say(f"{verdict}  ({url})")

            self.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def auto_find(self) -> None:
        self.say("Looking for llama-servers on this computer…")

        def work():
            found = find_servers()

            def done():
                if not self.alive():
                    return
                if not found:
                    self.say("✗ No llama-server found. Is it running, with /slots enabled?")
                    return
                new = 0
                for r in found:
                    self.labels[r["url"]] = f"{r['name'] or 'llama-server'} · ctx {fmt_k(r['ctx'])}"
                    if r["url"] not in self.urls:
                        self.urls.append(r["url"])
                        new += 1
                found_urls = {r["url"] for r in found}
                for u in self.urls:  # mark the ones that didn't answer
                    if u not in found_urls and u.startswith("http://127.0.0.1"):
                        self.labels.setdefault(u, "offline")
                self.render()
                names = ", ".join(f"{port_of(r['url'])} {r['name']}".strip() for r in found)
                self.say(f"✓ Found {len(found)}: {names}. {new} added. Remove any you don't want, then Save.")

            self.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def save(self) -> None:
        if not self.urls:
            self.say("✗ Keep at least one server.")
            return
        self.m.cfg["auto_find"] = self.auto_var.get()
        self.m.set_servers(self.urls)
        self.win.destroy()


# --------------------------------------------------------------------------- bar rows

class Row:
    """One server's line on the bar."""

    def __init__(self, meter: "Meter", url: str):
        self.url = url
        f = meter.rows  # all rows share one grid, so their columns line up
        self.dot = tk.Label(f, text="●", bg=BG, fg=DIM, font=FONT_DIM)
        self.name = tk.Label(f, text="", bg=BG, fg=DIM, font=FONT_SMALL, width=0)
        self.speed = tk.Label(f, text="-- tok/s", bg=BG, fg=DIM, font=FONT)
        self.total = tk.Label(f, text="· 0 tok", bg=BG, fg=DIM, font=FONT_DIM)
        self.pp = tk.Label(f, text="· -- ppts", bg=BG, fg=DIM, font=FONT_DIM)
        self.sep = tk.Label(f, text="|", bg=BG, fg=SEP, font=FONT_DIM)
        self.ctx = tk.Label(f, text="-- / --", bg=BG, fg=DIM, font=FONT_DIM)
        self.bar = tk.Canvas(f, width=BAR_W, height=BAR_H, bg=BG, highlightthickness=0)
        self.widgets = [self.dot, self.name, self.speed, self.total, self.pp, self.sep, self.ctx, self.bar]

    def layout(self, row: int, show_name: bool, compact: bool) -> None:
        for w in self.widgets:
            w.grid_forget()
        cells = [(self.dot, "w"), (self.name, "w") if show_name else None, (self.speed, "e"), (self.total, "w"),
                 None if compact else (self.pp, "w"), (self.sep, "w"), (self.ctx, "e"), (self.bar, "w")]
        col = 0
        for cell in cells:
            if cell:
                w, sticky = cell
                w.grid(row=row, column=col, sticky=sticky, padx=(0, 6) if w is not self.bar else (2, 0), pady=1)
            col += 1

    def destroy(self) -> None:
        for w in self.widgets:
            w.destroy()

    def update(self, s: dict) -> None:
        self.name.config(text=f"{s['name'] or 'llama'} {port_of(s['url'])}")
        self.bar.delete("all")
        if not s["up"]:
            self.dot.config(fg=RED)
            self.speed.config(text="offline", fg=DIM)
            for w in (self.total, self.pp, self.ctx):
                w.config(text="")
            return
        live = FG if s["busy"] else DIM
        self.dot.config(fg=GREEN if s["busy"] else DIM)
        self.speed.config(text=f"{s['out_rate']:.1f} tok/s" if s["out_rate"] else "-- tok/s", fg=live)
        self.total.config(text=f"· {fmt_k(s['total'])} tok", fg=live)
        self.pp.config(text=f"· {s['pp_rate']:.0f} ppts" if s["pp_rate"] else "· -- ppts")
        self.ctx.config(text=f"{fmt_k(s['used'])} / {fmt_k(s['ctx'])}" if s["ctx"] else "-- / --", fg=live)
        frac = min(1.0, s["used"] / s["ctx"]) if s["ctx"] else 0.0
        color = GREEN if frac < 0.6 else YELLOW if frac < 0.85 else RED
        self.bar.create_rectangle(0, 0, BAR_W, BAR_H, fill=BAR_BG, outline="")
        if frac > 0:
            self.bar.create_rectangle(0, 0, max(2, int(BAR_W * frac)), BAR_H, fill=color, outline="")


# --------------------------------------------------------------------------- window

class Meter:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.commands: queue.Queue = queue.Queue()
        self.pollers: dict[str, Poller] = {}
        self.row_widgets: dict[str, Row] = {}
        self._dialog: ServersDialog | None = None

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", bool(cfg["topmost"]))
        self.root.attributes("-alpha", float(cfg["opacity"]))
        self.rows = tk.Frame(self.root, bg=BG, padx=10, pady=5)
        self.rows.pack()

        self.topmost_var = tk.BooleanVar(value=bool(cfg["topmost"]))
        self.compact_var = tk.BooleanVar(value=bool(cfg["compact"]))
        self.startup_var = tk.BooleanVar(value=startup_enabled())
        self.opacity_var = tk.DoubleVar(value=float(cfg["opacity"]))
        self.reset_var = tk.StringVar(value=cfg["total_reset"])
        self.menu = self.build_menu()
        self.bind_bar(self.root)
        self.bind_bar(self.rows)
        self.tray = Tray(self)

        self.set_servers(cfg["servers"], save=False)
        self.place()
        if not cfg["visible"] and self.tray.ok:
            self.root.withdraw()
        if cfg["auto_find"]:
            self.auto_find(report=False)
        self.tick()

    # servers ---------------------------------------------------------------
    def set_servers(self, urls: list[str], save: bool = True) -> None:
        urls = list(dict.fromkeys(u for u in (normalize_url(x) for x in urls) if u)) or [DEFAULT_URL]
        for url in list(self.pollers):
            if url not in urls:
                self.pollers.pop(url).stop()
                self.row_widgets.pop(url).destroy()
        for url in urls:
            if url not in self.pollers:
                self.pollers[url] = Poller(url, self.cfg["total_reset"]).start()
                row = Row(self, url)
                for w in row.widgets:
                    self.bind_bar(w)
                self.row_widgets[url] = row
        self.cfg["servers"] = urls
        self.relayout()
        if save:
            self.save()

    def auto_find(self, report: bool) -> None:
        """Adds running llama-servers that aren't watched yet (in the background)."""

        def work():
            found = find_servers()

            def done():
                new = [r["url"] for r in found if r["url"] not in self.pollers]
                if new:
                    # a default server that isn't running is dropped once a real one is found
                    keep = [u for u in self.cfg["servers"]
                            if not (u == DEFAULT_URL and not self.pollers[u].snapshot()["up"] and u not in
                                    {r["url"] for r in found})]
                    self.set_servers(keep + new)
                if report:
                    if found:
                        names = ", ".join(f"{port_of(r['url'])} {r['name']}".strip() for r in found)
                        self.tray.notify(f"Found {len(found)} server(s): {names}" + ("" if new else " (already watched)"))
                    else:
                        self.tray.notify("No llama-server found on this computer.")

            self.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def open_servers(self) -> None:
        if self._dialog is not None and self._dialog.alive():
            self._dialog.win.lift()
            self._dialog.win.focus_force()
            return
        self._dialog = ServersDialog(self)

    # layout ----------------------------------------------------------------
    def relayout(self) -> None:
        many = len(self.cfg["servers"]) > 1
        for i, url in enumerate(self.cfg["servers"]):  # config order
            if url in self.row_widgets:
                self.row_widgets[url].layout(i, show_name=many, compact=bool(self.cfg["compact"]))

    def bind_bar(self, w) -> None:
        w.bind("<ButtonPress-1>", self.start_drag)
        w.bind("<B1-Motion>", self.drag)
        w.bind("<ButtonRelease-1>", lambda _e: self.save())
        w.bind("<Double-Button-1>", lambda _e: self.toggle_compact(flip=True))
        w.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))

    # menu -----------------------------------------------------------------
    def build_menu(self) -> tk.Menu:
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Servers…", command=self.open_servers)
        m.add_command(label="Find servers now", command=lambda: self.auto_find(report=True))
        m.add_separator()
        m.add_checkbutton(label="Compact", variable=self.compact_var, command=self.toggle_compact)
        m.add_checkbutton(label="Always on top", variable=self.topmost_var, command=self.toggle_topmost)
        if sys.platform == "win32":
            m.add_checkbutton(label="Start with Windows", variable=self.startup_var, command=self.toggle_startup)
        op = tk.Menu(m, tearoff=0)
        for v in (1.0, 0.95, 0.85, 0.75, 0.6):
            op.add_radiobutton(label=f"{int(v * 100)}%", value=v, variable=self.opacity_var, command=self.set_opacity)
        m.add_cascade(label="Opacity", menu=op)
        rs = tk.Menu(m, tearoff=0)
        rs.add_radiobutton(label="Every request", value="request", variable=self.reset_var, command=self.set_reset)
        rs.add_radiobutton(
            label=f"Every turn (after {IDLE_RESET_S}s idle)", value="turn", variable=self.reset_var, command=self.set_reset
        )
        m.add_cascade(label="Reset token total", menu=rs)
        m.add_command(label="Hide bar (keep in tray)", command=lambda: self.set_visible(False))
        m.add_separator()
        m.add_command(label=f"{APP_NAME} {VERSION}", state="disabled")
        m.add_command(label="Quit", command=self.quit)
        return m

    def toggle_compact(self, flip: bool = False) -> None:
        if flip:
            self.compact_var.set(not self.compact_var.get())
        self.cfg["compact"] = self.compact_var.get()
        self.relayout()
        self.save()
        self.tray.refresh()

    def toggle_topmost(self) -> None:
        self.cfg["topmost"] = self.topmost_var.get()
        self.root.attributes("-topmost", self.cfg["topmost"])
        self.save()
        self.tray.refresh()

    def flip_topmost(self) -> None:
        self.topmost_var.set(not self.topmost_var.get())
        self.toggle_topmost()

    def flip_startup(self) -> None:
        self.startup_var.set(not startup_enabled())
        self.toggle_startup()

    def toggle_startup(self) -> None:
        try:
            set_startup(self.startup_var.get())
        except OSError:
            pass
        self.startup_var.set(startup_enabled())
        self.tray.refresh()

    def set_opacity(self) -> None:
        self.cfg["opacity"] = self.opacity_var.get()
        self.root.attributes("-alpha", self.cfg["opacity"])
        self.save()

    def set_reset(self) -> None:
        self.cfg["total_reset"] = self.reset_var.get()
        for p in self.pollers.values():
            with p.lock:
                p.reset_mode = self.cfg["total_reset"]
        self.save()

    def set_visible(self, visible: bool) -> None:
        if not visible and not self.tray.ok:
            return  # no tray icon to bring it back from
        self.cfg["visible"] = visible
        if visible:
            self.root.deiconify()
            self.root.overrideredirect(True)
            self.root.attributes("-topmost", bool(self.cfg["topmost"]))
            self.root.lift()
        else:
            self.root.withdraw()
        self.save()
        self.tray.refresh()

    def quit(self) -> None:
        self.save()
        for p in self.pollers.values():
            p.stop()
        self.tray.stop()
        self.root.destroy()

    # position -------------------------------------------------------------
    def desktop_bounds(self) -> tuple[int, int, int, int]:
        """(x, y, width, height) of the whole desktop across all monitors, in Tk's coordinates."""
        if sys.platform == "win32":
            import ctypes

            gsm = ctypes.windll.user32.GetSystemMetrics  # SM_X/Y/CX/CYVIRTUALSCREEN
            w, h = gsm(78), gsm(79)
            if w and h:
                return gsm(76), gsm(77), w, h
        return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def place(self) -> None:
        self.root.update_idletasks()
        x, y = self.cfg.get("x"), self.cfg.get("y")
        dx, dy, dw, dh = self.desktop_bounds()
        on_screen = isinstance(x, int) and isinstance(y, int) and dx - 50 <= x < dx + dw - 20 and dy <= y < dy + dh - 10
        if not on_screen:
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            x, y = (sw - self.root.winfo_reqwidth()) // 2, sh - 140
        self.root.geometry(f"+{x}+{y}")

    def save(self) -> None:
        if self.root.winfo_viewable():
            self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        save_config(self.cfg)

    def start_drag(self, e) -> None:
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def drag(self, e) -> None:
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    # drawing --------------------------------------------------------------
    def tick(self) -> None:
        while True:  # work handed over from the tray and background threads
            try:
                self.commands.get_nowait()()
            except queue.Empty:
                break
        lines, any_busy = [], False
        for url in self.cfg["servers"]:
            p, row = self.pollers.get(url), self.row_widgets.get(url)
            if not p or not row:
                continue
            s = p.snapshot()
            row.update(s)
            any_busy |= s["busy"]
            label = s["name"] or port_of(url)
            if s["up"]:
                lines.append(f"{label}: {s['out_rate']:.1f} tok/s · {fmt_k(s['total'])} tok · "
                             f"{fmt_k(s['used'])}/{fmt_k(s['ctx'])}")
            else:
                lines.append(f"{label}: offline")
        self.tray.set_status("\n".join(lines) or APP_NAME, any_busy)
        self.root.after(250, self.tick)


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--url", action="append", help=f"llama-server base URL; repeat for several (default {DEFAULT_URL})")
    args = ap.parse_args()

    if not single_instance():
        return

    cfg = load_config()
    if args.url:
        cfg["servers"] = [normalize_url(u) for u in args.url]
    Meter(cfg).root.mainloop()


if __name__ == "__main__":
    main()
