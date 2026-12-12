"""Qwen Tokens: a small always-on-top token meter for a local llama.cpp server.

    ● 48.8 tok/s · 1.2K tok · 687 ppts | 39.4K / 131.1K [=====     ]

  tok/s       output tokens per second (live while generating, last value when idle)
  tok         output tokens generated for the current prompt (resets on each new prompt)
  ppts        prompt tokens processed per second
  used / ctx  context used by the latest request, out of the server's n_ctx

Drag to move. Double-click to toggle compact. Right-click (bar or tray icon) for settings.
Usage: qwen_tokens [--url http://127.0.0.1:8080]
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
import urllib.request
from tkinter import simpledialog

APP_NAME = "Qwen Tokens"
APP_ID = "QwenTokens"
VERSION = "1.0.0"
DEFAULT_URL = "http://127.0.0.1:8080"
POLL_S = 0.5
IDLE_RESET_S = 20  # "each turn" mode: a new request after this much idle starts a new count
BAR_W, BAR_H = 60, 8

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


# --------------------------------------------------------------------------- config

DEFAULTS = {
    "server_url": DEFAULT_URL,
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
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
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


# --------------------------------------------------------------------------- polling

def fmt_k(n: float) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else f"{int(n)}"


class Poller:
    """Polls llama-server's /slots and derives live rates from what changed."""

    def __init__(self, url: str):
        self.url = url
        self.prev: dict[int, tuple] = {}  # slot -> (task, decoded, prompt_done, t_decoded, t_prompt)
        self.out_rate = 0.0
        self.pp_rate = 0.0
        self.used = 0
        self.ctx = 0
        self.busy = False
        self.up = False
        self.error = ""
        self.reset_mode = "request"
        self.total = 0  # output tokens for the current prompt
        self._base = 0  # finished requests' output in this turn ("turn" mode)
        self._cur_task = None
        self._cur_decoded = 0
        self._last_busy = 0.0
        self.lock = threading.Lock()

    def set_url(self, url: str) -> None:
        with self.lock:
            self.url = url
            self.prev.clear()
            self.out_rate = self.pp_rate = 0.0
            self.used = self.ctx = 0
            self.total = self._base = self._cur_decoded = 0
            self._cur_task = None

    def poll_once(self) -> None:
        try:
            with urllib.request.urlopen(f"{self.url}/slots", timeout=2) as r:
                slots = json.loads(r.read())
            if not isinstance(slots, list):
                raise ValueError("unexpected /slots response")
        except Exception as e:  # noqa: BLE001 - any failure means "offline"
            with self.lock:
                self.up, self.busy, self.error = False, False, str(e)
            return

        now = time.monotonic()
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

    def run(self) -> None:
        while True:
            self.poll_once()
            time.sleep(POLL_S)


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
            Item("Compact", do(lambda: self.m.toggle_compact(flip=True)), checked=lambda _i: bool(cfg["compact"])),
            Item("Always on top", do(self.m.flip_topmost), checked=lambda _i: bool(cfg["topmost"])),
            Item("Start with Windows", do(self.m.flip_startup), checked=lambda _i: startup_enabled(),
                 visible=sys.platform == "win32"),
            Item("Server URL…", do(self.m.ask_url)),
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

    def refresh(self) -> None:
        if self.icon:
            self.icon.update_menu()

    def stop(self) -> None:
        if self.icon:
            self.icon.stop()


# --------------------------------------------------------------------------- window

class Meter:
    def __init__(self, cfg: dict, poller: Poller):
        self.cfg = cfg
        self.p = poller
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", bool(cfg["topmost"]))
        self.root.attributes("-alpha", float(cfg["opacity"]))

        frame = tk.Frame(self.root, bg=BG, padx=10, pady=5)
        frame.pack()
        self.dot = tk.Label(frame, text="●", bg=BG, fg=DIM, font=FONT_DIM)
        self.speed = tk.Label(frame, text="-- tok/s", bg=BG, fg=DIM, font=FONT)
        self.total_lbl = tk.Label(frame, text="· 0 tok", bg=BG, fg=DIM, font=FONT_DIM)
        self.pp = tk.Label(frame, text="· -- ppts", bg=BG, fg=DIM, font=FONT_DIM)
        self.sep = tk.Label(frame, text="|", bg=BG, fg=SEP, font=FONT_DIM)
        self.ctx = tk.Label(frame, text="-- / --", bg=BG, fg=DIM, font=FONT_DIM)
        self.bar = tk.Canvas(frame, width=BAR_W, height=BAR_H, bg=BG, highlightthickness=0)
        for w in (self.dot, self.speed, self.total_lbl, self.pp, self.sep, self.ctx):
            w.pack(side="left", padx=(0, 6))
        self.bar.pack(side="left", padx=(2, 0))

        self.topmost_var = tk.BooleanVar(value=bool(cfg["topmost"]))
        self.compact_var = tk.BooleanVar(value=bool(cfg["compact"]))
        self.startup_var = tk.BooleanVar(value=startup_enabled())
        self.opacity_var = tk.DoubleVar(value=float(cfg["opacity"]))
        self.reset_var = tk.StringVar(value=cfg["total_reset"])
        self.p.reset_mode = cfg["total_reset"]
        self.menu = self.build_menu()
        self.commands: queue.Queue = queue.Queue()
        self.tray = Tray(self)

        for w in (self.root, frame, self.dot, self.speed, self.total_lbl, self.pp, self.sep, self.ctx, self.bar):
            w.bind("<ButtonPress-1>", self.start_drag)
            w.bind("<B1-Motion>", self.drag)
            w.bind("<ButtonRelease-1>", lambda _e: self.save())
            w.bind("<Double-Button-1>", lambda _e: self.toggle_compact(flip=True))
            w.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))

        self.apply_compact()
        self.place()
        if not cfg["visible"] and self.tray.ok:
            self.root.withdraw()
        self.tick()

    # menu -----------------------------------------------------------------
    def build_menu(self) -> tk.Menu:
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Server URL…", command=self.ask_url)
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

    def ask_url(self) -> None:
        url = simpledialog.askstring(
            APP_NAME, "llama-server URL:", initialvalue=self.cfg["server_url"], parent=self.root
        )
        if url and url.strip():
            url = url.strip().rstrip("/")
            if "://" not in url:
                url = "http://" + url
            self.cfg["server_url"] = url
            self.p.set_url(url)
            self.save()

    def toggle_compact(self, flip: bool = False) -> None:
        if flip:
            self.compact_var.set(not self.compact_var.get())
        self.cfg["compact"] = self.compact_var.get()
        self.apply_compact()
        self.save()

    def apply_compact(self) -> None:
        if self.cfg["compact"]:
            self.pp.pack_forget()
        elif not self.pp.winfo_ismapped():
            self.pp.pack(side="left", padx=(0, 6), after=self.total_lbl)

    def toggle_topmost(self) -> None:
        self.cfg["topmost"] = self.topmost_var.get()
        self.root.attributes("-topmost", self.cfg["topmost"])
        self.save()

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
        with self.p.lock:
            self.p.reset_mode = self.cfg["total_reset"]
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
        self.tray.stop()
        self.root.destroy()

    # position -------------------------------------------------------------
    def place(self) -> None:
        self.root.update_idletasks()
        x, y = self.cfg.get("x"), self.cfg.get("y")
        vx, vy = self.root.winfo_vrootx(), self.root.winfo_vrooty()
        vw = self.root.winfo_vrootwidth() or self.root.winfo_screenwidth()
        vh = self.root.winfo_vrootheight() or self.root.winfo_screenheight()
        on_screen = isinstance(x, int) and isinstance(y, int) and vx - 50 <= x < vx + vw - 20 and vy <= y < vy + vh - 10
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
        while True:  # commands from the tray thread
            try:
                self.commands.get_nowait()()
            except queue.Empty:
                break
        with self.p.lock:
            up, busy, total = self.p.up, self.p.busy, self.p.total
            out_rate, pp_rate, used, ctx = self.p.out_rate, self.p.pp_rate, self.p.used, self.p.ctx
        self.bar.delete("all")
        if not up:
            self.dot.config(fg=RED)
            self.speed.config(text="llama-server offline", fg=DIM)
            self.total_lbl.config(text="")
            self.pp.config(text="")
            self.ctx.config(text="")
            self.tray.set_status(f"{APP_NAME}: llama-server offline", False)
        else:
            live = FG if busy else DIM
            self.dot.config(fg=GREEN if busy else DIM)
            self.speed.config(text=f"{out_rate:.1f} tok/s" if out_rate else "-- tok/s", fg=live)
            self.total_lbl.config(text=f"· {fmt_k(total)} tok", fg=live)
            self.pp.config(text=f"· {pp_rate:.0f} ppts" if pp_rate else "· -- ppts")
            self.tray.set_status(
                f"{APP_NAME}: {out_rate:.1f} tok/s · {fmt_k(total)} tok\n"
                f"{fmt_k(used)} / {fmt_k(ctx)} context" + (" · working" if busy else ""),
                busy,
            )
            self.ctx.config(text=f"{fmt_k(used)} / {fmt_k(ctx)}" if ctx else "-- / --", fg=live)
            frac = min(1.0, used / ctx) if ctx else 0.0
            color = GREEN if frac < 0.6 else YELLOW if frac < 0.85 else RED
            self.bar.create_rectangle(0, 0, BAR_W, BAR_H, fill=BAR_BG, outline="")
            if frac > 0:
                self.bar.create_rectangle(0, 0, max(2, int(BAR_W * frac)), BAR_H, fill=color, outline="")
        self.root.after(250, self.tick)


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--url", help=f"llama-server base URL (default {DEFAULT_URL}; saved for next time)")
    args = ap.parse_args()

    if not single_instance():
        return

    cfg = load_config()
    if args.url:
        cfg["server_url"] = args.url.strip().rstrip("/")
    poller = Poller(cfg["server_url"])
    threading.Thread(target=poller.run, daemon=True).start()
    Meter(cfg, poller).root.mainloop()


if __name__ == "__main__":
    main()
