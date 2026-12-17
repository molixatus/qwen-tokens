"""Qwen Tokens: a small always-on-top token meter (and launcher) for local llama.cpp servers.

    ● Qwen4-35B-A3B :8080   48.8 tok/s · 1.2K tok · 687 ppts | 39.4K / 131.1K [=====     ]  ■

  tok/s       output tokens per second (live while generating, last value when idle)
  tok         output tokens generated for the current prompt (resets on each new prompt)
  ppts        prompt tokens processed per second
  used / ctx  context used by the latest request, out of the server's n_ctx
  ▶ / ■       start / stop the server (launchers start it; stop works on any local server)

Finds running llama-servers by itself and shows one row per server.
Drag to move. Double-click to toggle compact. Right-click (bar or tray icon) for settings.
Usage: qwen_tokens [--url http://127.0.0.1:8080 [--url ...]]
"""

from __future__ import annotations

import argparse
import faulthandler
import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from engines import Catalog, Engine, LlamaServer, Option, StrataEngine, engine_for, strata_engine_exe

APP_NAME = "Qwen Tokens"
APP_ID = "QwenTokens"
VERSION = "1.10.0"
POLL_S = 0.5
NAME_RETRY_S = 10
FIND_EVERY_S = 30  # background auto-find interval
FORGET_AFTER_S = 30  # an auto-found server that stays offline this long is dropped
START_TIMEOUT_S = 600  # how long a launcher waits for /health
CHAT_REUSE = 0.9  # a request that reuses less than this share of the last prompt from cache is a new chat
# (the next step of the same chat reuses all of it; a new chat shares at most the system prompt)
BAR_W, BAR_H = 60, 8
# probed when the listening ports can't be listed (non-Windows)
COMMON_PORTS = [*range(8000, 8100), *range(5000, 5011), 1234, 3000, 7860, 9000, 9090, 10000, 11434]

CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_ID)
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
LOG_DIR = os.path.join(CONFIG_DIR, "logs")
Engine.cache_dir = os.path.join(CONFIG_DIR, "engine-options")  # each engine's settings, read once per version
APP_LOG = os.path.join(LOG_DIR, "qwentokens.log")
log = logging.getLogger(APP_ID)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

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
# the widest each number column of the bar usually gets (grid column: text, font): that room is kept while a row
# is serving, so numbers that gain or lose a digit don't resize the columns and shake the bar
COLUMN_ROOM = {2: ("888.8 tok/s", "main"), 5: ("· 888.8K tok", "dim"), 6: ("· 8888 ppts", "dim"),
               8: ("888.8K / 888K", "dim")}
# the bar's own fonts, which zoom with it (Meter.fonts): name -> the FONT* it starts from
BAR_FONTS = {"main": FONT, "dim": FONT_DIM, "small": FONT_SMALL}
SCALE_MIN, SCALE_MAX = 0.7, 2.5  # how far the bar zooms (drag its right edge, or Ctrl + mouse wheel)
EDGE_PX = 8  # the strip at the bar's right edge that resizes instead of moving it


# --------------------------------------------------------------------------- config

DEFAULTS = {
    "servers": [],  # pinned servers (always shown); running ones are also found automatically
    "launchers": [],  # [{name, command, cwd}]
    "auto_find": True,
    "x": None,
    "y": None,
    "compact": False,
    "scale": 1.0,  # the bar's zoom (1.0 = 100%)
    "opacity": 0.95,
    "topmost": True,
    "visible": True,
    "total_resets": "chat",  # "chat": when a new chat starts; "request": every request; "manual": only on demand
    "short_names": {},  # model name -> shorter name, for servers no launcher started (launchers keep "short")
}


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            stored = json.load(f)
        stored.pop("total_reset", None)  # 1.0-1.2 defaulted to per-request counts, which reset at every agent step
        if "servers" not in stored and stored.get("server_url"):  # 1.0 config
            stored["servers"] = [stored["server_url"]]
        stored.pop("server_url", None)
        cfg.update(stored)
    except (OSError, ValueError):
        pass
    cfg["servers"] = list(dict.fromkeys(u for u in (normalize_url(s) for s in cfg.get("servers") or []) if u))
    if cfg.get("total_resets") not in ("chat", "request", "manual"):
        cfg["total_resets"] = "chat"
    try:
        cfg["scale"] = min(SCALE_MAX, max(SCALE_MIN, float(cfg.get("scale") or 1.0)))
    except (TypeError, ValueError):
        cfg["scale"] = 1.0
    cfg["launchers"] = [lch for lch in cfg.get("launchers") or [] if isinstance(lch, dict) and lch.get("command")]
    names = cfg.get("short_names")
    cfg["short_names"] = {str(k): str(v) for k, v in names.items() if v} if isinstance(names, dict) else {}
    if cfg.get("find_strata", True):
        cfg["launchers"] = with_strata(cfg["launchers"])
    for lch in cfg["launchers"]:  # 1.7: short names were kept by name, so launchers of one model shared them
        if lch.get("name") in cfg["short_names"]:
            lch["short"] = lch.get("short") or cfg["short_names"].pop(lch["name"])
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


def run_quiet(args: list[str], timeout: float = 10) -> str:
    """Runs a console command with no window and returns its output ('' on failure)."""
    try:
        return subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW,
        ).stdout
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- servers

def fmt_k(n: float) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else f"{int(n)}"


def fmt_ctx(n: int) -> str:
    """A context size the way models and Strata name it: 131072 is 128K."""
    return f"{n // 1024}K" if n >= 8192 and n % 1024 == 0 else fmt_k(n)


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "http://" + url
    for suffix in ("/slots", "/v1", "/health"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url.replace("://localhost:", "://127.0.0.1:")


def port_of(url: str) -> str:
    m = re.search(r":(\d+)$", url)
    return f":{m.group(1)}" if m else url.split("://")[-1]


def is_local(url: str) -> bool:
    return bool(re.match(r"https?://(127\.0\.0\.1|localhost|\[::1\])(:|$)", url))


def fetch_json(url: str, timeout: float):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def post_json(url: str, body: dict, timeout: float) -> tuple[int, dict]:
    """POSTs JSON; returns (HTTP status, parsed reply) and doesn't raise on HTTP errors."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def server_kind(url: str) -> str:
    """'strata' for a Strata server (its own /metrics and load/unload), else 'llama' (llama.cpp)."""
    try:
        h = fetch_json(f"{url}/health", 2)
    except Exception:  # noqa: BLE001
        return ""
    return "strata" if isinstance(h, dict) and h.get("service") == "strata" else "llama"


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
    return short_model(name)


def short_model(name: str) -> str:
    name = re.split(r"[\\/]", (name or "").strip('"'))[-1]
    name = re.sub(r"\.gguf$", "", name, flags=re.I)
    name = re.sub(r"-\d{5}-of-\d{5}$", "", name)
    return name[:28]


def is_llama_slots(data) -> bool:
    return isinstance(data, list) and bool(data) and isinstance(data[0], dict) and "n_ctx" in data[0]


def listening() -> dict[int, int]:
    """Local TCP ports in LISTENING state -> owning PID (Windows: netstat). Empty if unavailable."""
    if sys.platform != "win32":
        return {}
    ports: dict[int, int] = {}
    for line in run_quiet(["netstat", "-ano", "-p", "TCP"], 5).splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "TCP" and parts[3] == "LISTENING":
            addr, _, port = parts[1].rpartition(":")
            if addr in ("127.0.0.1", "0.0.0.0", "[::]", "[::1]") and port.isdigit() and parts[4].isdigit():
                ports[int(port)] = int(parts[4])
    return ports


def pid_for(url: str) -> int | None:
    m = re.search(r":(\d+)$", url)
    return listening().get(int(m.group(1))) if m and is_local(url) else None


def process_command_line(pid: int) -> str:
    if sys.platform != "win32":
        return ""
    out = run_quiet(["powershell", "-NoProfile", "-Command",
                     f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"], 15)
    return out.strip()


def kill_tree(pid: int) -> bool:
    if sys.platform == "win32":
        return "SUCCESS" in run_quiet(["taskkill", "/PID", str(int(pid)), "/T", "/F"], 15).upper()
    try:
        os.kill(pid, 9)
        return True
    except OSError:
        return False


def find_servers() -> list[dict]:
    """Finds llama-servers on this machine: [{url, name, slots, ctx}], sorted by port."""
    ports = sorted(listening()) or COMMON_PORTS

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


def health_ok(url: str) -> bool:
    try:
        return fetch_json(f"{url}/health", 2).get("status") == "ok"
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- launchers

PS_VAR = re.compile(r"(?<![\w`])\$(\w+)")
PS_ASSIGN = re.compile(r"""^\s*\$(\w+)\s*=\s*(?:"([^"$`]*)"|'([^']*)'|([^\s;#()$"']+))\s*(?:;|#.*)?$""")


def is_script(text: str) -> bool:
    """A launcher written as a PowerShell script (it uses $variables) rather than one command line."""
    return bool(PS_VAR.search(text or ""))


def expand_ps(text: str) -> str:
    """A script's text with its simple variables ($Path = "C:\\x") filled in, to read its port, files and program.
    Variables set by code (like a CPU count) stay as they are."""
    if not is_script(text):
        return text
    values = {}
    for line in text.splitlines():
        m = PS_ASSIGN.match(line)
        if m:
            value = next(v for v in m.groups()[1:] if v is not None)
            values[m.group(1).lower()] = f'"{value}"' if " " in value or "\\" in value else value
    return PS_VAR.sub(lambda m: values.get(m.group(1).lower(), m.group(0)), text)


def script_program(text: str) -> str:
    """The program a launcher script runs with & (after filling in variables), or ""."""
    m = re.search(r'(?:^|[\s;}])&\s*("[^"]+"|\S+)', expand_ps(text))
    return m.group(1).strip('"') if m else ""


def ps_syntax_errors(text: str) -> list[str]:
    """PowerShell's own syntax check of a script (without running it): its error messages."""
    check = ("$e = $null; [void][System.Management.Automation.Language.Parser]::ParseInput("
             "[Console]::In.ReadToEnd(), [ref]$null, [ref]$e); "
             "$e | ForEach-Object { 'line ' + $_.Extent.StartLineNumber + ': ' + $_.Message }")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", check], input=text,
                             capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []  # no PowerShell to ask: let it run and show its own error
    return [ln for ln in out.stdout.splitlines() if ln.strip()]


def launcher_url(command: str) -> str:
    """The URL a llama-server command line will listen on (--host/--port, defaults 127.0.0.1:8080)."""
    command = expand_ps(command)
    port = re.search(r"(?:--port|-port)[\s=]+(\d+)", command)
    host = re.search(r"--host[\s=]+\"?([^\s\"]+)", command)
    h = host.group(1) if host else "127.0.0.1"
    if h in ("0.0.0.0", "localhost", "::", "[::]"):
        h = "127.0.0.1"
    return f"http://{h}:{port.group(1) if port else 8080}"


def launcher_name(command: str) -> str:
    command = expand_ps(command)
    alias = re.search(r"(?:--alias|-a)[\s=]+\"?([^\s\"]+)", command)
    model = re.search(r"(?:-m|--model)[\s=]+(\"[^\"]+\.gguf\"|\S+\.gguf)", command, re.I)
    return short_model(alias.group(1) if alias else model.group(1) if model else "") or "llama-server"


def missing_files(command: str, cwd: str | None) -> list[str]:
    """Model files (-m/--model, --mmproj, -md/--model-draft) in a llama-server command line that don't exist."""
    command = expand_ps(command)
    out = []
    for m in re.finditer(r"(?:^|\s)(?:-m|--model|--mmproj|-md|--model-draft|--config)[\s=]+(\"[^\"]+\"|\S+)", command):
        path = m.group(1).strip('"')
        if m.group(0).strip().startswith(("-m", "--model")) and not path.lower().endswith(".gguf"):
            continue  # "python -m module", not a model file
        if not os.path.isabs(path):
            path = os.path.join(cwd or os.getcwd(), path)
        if not os.path.exists(path):
            out.append(path)
    return out


def failure_reason(log_file: str) -> str:
    """A short reason a llama-server quit while loading, from the end of its log."""
    try:
        with open(log_file, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-60:]
    except OSError:
        return ""
    for line in lines:
        m = re.search(r"failed to open GGUF file '([^']+)'", line)
        if m:
            return f"file not found: {os.path.basename(m.group(1))}"
    for line in lines:
        if re.search(r"address already in use|bind.*fail|couldn't bind", line, re.I):
            return "port already in use"
    for line in lines:
        if re.search(r"mismatch between text model .* and mmproj|wrong mmproj", line, re.I):
            return "the --mmproj vision file is for a different model"
    for line in lines:
        m = re.search(r"error: (unrecognized arguments?: .*)", line)  # Python's argparse (Strata's server)
        if m:
            return m.group(1).strip()[:200]
    for line in lines:
        m = re.search(r"(?:error: )?(invalid argument|unknown argument|out of memory|unable to allocate)[^\n]*", line, re.I)
        if m:
            return m.group(0).strip()[:200]
    errors = [ln for ln in lines if re.search(r"\s(E|error)\s|error:", ln)]
    # the server's last lines only say it gave up; the first error says why
    generic = re.compile(r"exiting due to|failed to load model|cleaning up|load_model: failed", re.I)
    useful = [ln for ln in errors if not generic.search(ln)] or errors
    return re.sub(r"^[\d.]+\s+\w\s+\w*\s*", "", useful[0]).strip()[:200] if useful else ""


STRATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Strata")
STRATA_CONTROL = re.compile(r"(Strata[\\/]components[\\/]control[\\/])([^\\/\"]+)", re.I)


def strata_control_dir() -> str:
    """The folder of Strata's active control server (it changes when Strata updates), or ""."""
    base = os.path.join(STRATA_DIR, "components", "control")
    try:
        with open(os.path.join(base, "active.json"), encoding="utf-8") as f:
            folder = json.load(f).get("folder") or ""
    except (OSError, ValueError):
        return ""
    path = os.path.join(base, folder)
    return path if folder and os.path.isfile(os.path.join(path, "python", "python.exe")) else ""


def is_strata_launcher(lch: dict) -> bool:
    return bool(STRATA_CONTROL.search(lch.get("command") or ""))


def strata_launchers() -> list[dict]:
    """Launchers for the models set up in Strata (%LOCALAPPDATA%\\Strata\\launch\\*.json), the way Strata starts them."""
    control = strata_control_dir()
    folder = os.path.join(STRATA_DIR, "launch")
    if not control or not os.path.isdir(folder):
        return []
    out = []
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".json") or fn.count(".") > 1:  # skip *.choices.json / *.tune.json
            continue
        path = os.path.join(folder, fn)
        try:
            with open(path, encoding="utf-8") as f:
                prof = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(prof, dict) or not prof.get("exe"):
            continue
        port = int(prof.get("port") or 8080)
        python = os.path.join(control, "python", "python.exe")
        out.append({
            "name": f"{short_model(prof.get('model_name') or fn[:-5])} (Strata)",
            "command": f'"{python}" -m serve.server --engine strata --config "{path}" '
                       f"--host 127.0.0.1 --port {port} --parallel 2",  # two requests at once (engine --batch 2)
            "cwd": control,
        })
    return out


def with_strata(launchers: list[dict]) -> list[dict]:
    """Adds launchers for Strata's models, ahead of the others: Start prefers Strata for a port they share."""
    have = {re.sub(r"\s+", " ", lch["command"]) for lch in launchers}
    configs = {m.group(1).lower() for lch in launchers
               for m in [re.search(r'--config\s+"([^"]+)"', lch["command"])] if m and is_strata_launcher(lch)}
    new = [lch for lch in strata_launchers()
           if re.sub(r"\s+", " ", lch["command"]) not in have
           and re.search(r'--config\s+"([^"]+)"', lch["command"]).group(1).lower() not in configs]
    return sorted(new + launchers, key=lambda lch: not is_strata_launcher(lch))


def current_strata_paths(lch: dict) -> dict:
    """A Strata launcher pointed at Strata's active control folder, in case Strata updated since it was saved."""
    control = strata_control_dir()
    if not control or not is_strata_launcher(lch):
        return lch
    folder = os.path.basename(control)
    fix = lambda text: STRATA_CONTROL.sub(lambda m: m.group(1) + folder, text or "")  # noqa: E731
    return {**lch, "command": fix(lch["command"]), "cwd": fix(lch.get("cwd")) or control}


def strata_profile(lch: dict) -> str:
    """The launch profile (JSON) a Strata launcher starts, or ""."""
    m = re.search(r'--config\s+"([^"]+)"', lch.get("command") or "")
    return m.group(1) if m and is_strata_launcher(lch) else ""


def read_profile(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        prof = json.load(f)
    if not isinstance(prof, dict):
        raise ValueError("not a Strata launch profile")
    return prof


def write_profile(path: str, prof: dict) -> None:
    """Writes a Strata launch profile the way Strata does (1-space indent), keeping a copy of the old one."""
    backup = os.path.join(CONFIG_DIR, "strata-backups")
    os.makedirs(backup, exist_ok=True)
    if os.path.isfile(path):
        stem = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as f, \
                open(os.path.join(backup, f"{stem}.{time.strftime('%Y%m%d-%H%M%S')}.json"), "w", encoding="utf-8") as b:
            b.write(f.read())
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(prof, f, indent=1)
    os.replace(tmp, path)


_MODEL_KEYS: dict[str, str] = {}


def model_key(lch: dict) -> str:
    """The model name a launcher's server reports once it runs."""
    if lch["command"] not in _MODEL_KEYS:
        _MODEL_KEYS[lch["command"]] = _model_key(lch)
    return _MODEL_KEYS[lch["command"]]


def _model_key(lch: dict) -> str:
    path = strata_profile(lch)
    if path:
        try:
            return short_model(read_profile(path).get("model_name") or "")
        except (OSError, ValueError):
            return ""
    return launcher_name(lch["command"])


def format_args(args: list) -> str:
    """Strata's engine options, one option and its values per line."""
    groups: list[list[str]] = []
    for a in (str(x) for x in args):
        if a.startswith("--") or not groups:
            groups.append([a])
        else:
            groups[-1].append(a)
    quote = lambda t: f'"{t}"' if not t or re.search(r"\s", t) else t  # noqa: E731
    return "\n".join(" ".join(quote(t) for t in g) for g in groups)


def parse_args(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        line = line.strip().rstrip("`").strip()
        if line and not line.startswith("#"):
            out += [t[1:-1] if len(t) > 1 and t[0] == t[-1] == '"' else t for t in split_command(line)]
    return out


_STRATA_FLAGS: dict[str, set[str]] = {}


def strata_server_flags() -> set[str]:
    """The options Strata's server (serve.server) takes, read from its source; empty if it can't be read."""
    control = strata_control_dir()
    if control not in _STRATA_FLAGS:
        try:
            with open(os.path.join(control, "serve", "server.py"), encoding="utf-8") as f:
                _STRATA_FLAGS[control] = set(re.findall(r'add_argument\(\s*"(--[\w-]+)"', f.read()))
        except OSError:
            _STRATA_FLAGS[control] = set()
    return _STRATA_FLAGS[control]


def strata_bad_flags(command: str) -> list[str]:
    """Options in a Strata launcher's command that Strata's server doesn't take (it refuses to start on them),
    e.g. `strata launch` options such as --mtp or --context."""
    known = strata_server_flags()
    if not known:
        return []
    flags = [t.split("=")[0] for t in split_command(command) if t.startswith("--")]
    return [f for f in flags if not any(k.startswith(f) for k in known)]  # the server takes unique prefixes too


def without_flags(command: str, bad: list[str]) -> str:
    """The command with those options and their values removed."""
    out, skip = [], False
    for t in split_command(command):
        if t.startswith("--"):
            skip = t.split("=")[0] in bad
        if not skip:
            out.append(t)
    return " ".join(out)


def launcher_problem(lch: dict) -> str:
    """Why a launcher can't start as it is, briefly, or ""."""
    lch = current_strata_paths(lch)
    missing = missing_files(lch["command"], lch.get("cwd"))
    if missing:
        return f"missing {os.path.basename(missing[0])}"
    if is_strata_launcher(lch):
        if not strata_control_dir():
            return "Strata not found"
        bad = strata_bad_flags(lch["command"])
        if bad:
            return f"unknown options: {' '.join(bad)}"  # Strata's server refuses to start with them
    return ""


def can_run(lch: dict) -> bool:
    return not launcher_problem(lch)


def preferred_launcher(launchers: list[dict], url: str) -> dict | None:
    """The launcher ▶ Start uses for a server address: the one marked default, else the first listed
    (Strata comes first), skipping any whose files are missing."""
    matches = [lch for lch in launchers if launcher_url(lch["command"]) == url]
    runnable = [lch for lch in matches if can_run(lch)]
    for lch in runnable:
        if lch.get("default"):
            return lch
    return (runnable or matches or [None])[0]


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "server"


class Launchers:
    """Starts and stops servers; reports progress through the meter's command queue."""

    def __init__(self, meter: "Meter"):
        self.m = meter
        self.state: dict[str, str] = {}  # url -> "starting" | "stopping"
        self.started_at: dict[str, float] = {}
        self.procs: dict[str, subprocess.Popen] = {}
        self.failed: dict[str, str] = {}  # url -> why the last start failed (shown on the bar)
        self.active: dict[str, dict] = {}  # url -> the launcher last started there (names the row while it loads)

    def for_url(self, url: str) -> dict | None:
        lch = preferred_launcher(self.m.cfg["launchers"], url)
        return current_strata_paths(lch) if lch else None

    def busy(self, url: str) -> str:
        return self.state.get(url, "")

    def log_path(self, lch: dict) -> str:
        return os.path.join(LOG_DIR, f"{safe_name(lch.get('name') or launcher_name(lch['command']))}.log")

    def start(self, lch: dict) -> None:
        lch = current_strata_paths(lch)
        url = launcher_url(lch["command"])
        name = lch.get("name") or launcher_name(lch["command"])
        if self.state.get(url):
            return
        strata = [x for x in self.m.cfg["launchers"] if is_strata_launcher(x) and launcher_url(x["command"]) == url]
        preferred = self.for_url(url) or {}
        if strata and not is_strata_launcher(lch) and preferred.get("name") == name and not preferred.get("default"):
            # ▶ Start prefers Strata, so it only gets here when Strata's launcher can't run: say why
            why = missing_files(current_strata_paths(strata[0])["command"], strata[0].get("cwd"))
            note = (f"Strata's launcher for {port_of(url)} can't run ({'file not found: ' + why[0] if why else 'Strata not found'}); "
                    f"starting {name} with llama-server instead.")
            log.warning("%s", note)
            self.m.tray.notify(note)
        self.state[url] = "starting"
        self.started_at[url] = time.monotonic()
        self.failed.pop(url, None)
        self.active[url] = lch
        self.m.ensure_row(url)
        log_file = self.log_path(lch)
        why = launcher_problem(lch)
        if why:
            self.done(url, f"{name} can't start: {why}. Fix it in Servers & launchers.", fail=why)
            return

        def work():
            if health_ok(url):
                self.done(url, f"{name} is already running on {port_of(url)}.")
                return
            try:
                os.makedirs(LOG_DIR, exist_ok=True)
                logf = open(log_file, "w", encoding="utf-8", errors="replace")
                run = lch["command"]
                if is_script(run):  # a PowerShell script: save it and let PowerShell run it
                    path = os.path.join(CONFIG_DIR, "scripts", f"{safe_name(name)}.ps1")
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "w", encoding="utf-8-sig") as f:  # the BOM lets Windows PowerShell read UTF-8
                        f.write(run)
                    run = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                           "-File", path]
                proc = subprocess.Popen(
                    run, cwd=lch.get("cwd") or None, stdin=subprocess.DEVNULL, stdout=logf,
                    stderr=subprocess.STDOUT,
                    creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
            except Exception as e:  # noqa: BLE001
                self.done(url, f"{name} didn't start: {e}", fail=str(e)[:80])
                return
            self.procs[url] = proc
            deadline = time.monotonic() + START_TIMEOUT_S
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    time.sleep(0.3)  # let the log finish
                    why = failure_reason(log_file) or f"exit code {proc.returncode}"
                    self.done(url, f"{name} stopped while loading: {why}. Log: {log_file}", fail=why)
                    return
                if health_ok(url):
                    self.done(url, f"{name} is ready on {port_of(url)}.")
                    return
                time.sleep(2)
            self.done(url, f"{name} is still loading after {START_TIMEOUT_S // 60} minutes. Log: {log_file}")

        threading.Thread(target=work, daemon=True).start()
        self.m.tray.refresh()

    def strata(self, url: str, action: str) -> None:
        """Strata: 'unload' gives the GPU back (the server keeps running); 'load' loads the model again."""
        if self.state.get(url):
            return
        name = self.m.display_name(url)
        self.state[url] = "loading" if action == "load" else "unloading"
        self.started_at[url] = time.monotonic()

        def work():
            try:
                code, reply = post_json(f"{url}/{action}", {}, 900 if action == "load" else 30)
            except Exception as e:  # noqa: BLE001
                self.done(url, f"{name}: couldn't {action}: {e}")
                return
            status = reply.get("status") or (reply.get("error") or {}).get("message") or f"HTTP {code}"
            if action == "unload":
                msg = {"unloaded": f"{name} unloaded; its GPU memory is free. Load it again from the bar.",
                       "not loaded": f"{name} wasn't loaded.",
                       "busy": f"{name} is busy with a prompt; unload it when it finishes."}.get(
                    status, f"{name}: unload answered {status}")
            else:
                msg = f"{name} is loaded and ready." if code == 200 else f"{name} didn't load: {status}"
            self.done(url, msg)

        threading.Thread(target=work, daemon=True).start()
        self.m.tray.refresh()

    def stop(self, url: str) -> None:
        if self.state.get(url):
            return
        p = self.m.pollers.get(url)
        if p and p.snapshot()["kind"] == "strata" and not is_local(url):
            self.strata(url, "unload")  # another machine's server: give its GPU back, it can't be ended from here
            return
        lch = self.for_url(url)
        name = (lch.get("name") if lch else "") or self.m.display_name(url)
        self.state[url] = "stopping"

        def work():
            pid = pid_for(url)
            proc = self.procs.pop(url, None)
            killed = kill_tree(pid) if pid else False
            if proc and proc.poll() is None:
                killed = kill_tree(proc.pid) or killed
            self.done(url, f"{name} stopped; its RAM and VRAM are free." if killed else f"{name} wasn't running.")

        threading.Thread(target=work, daemon=True).start()
        self.m.tray.refresh()

    def restart(self, url: str, lch: dict) -> None:
        """Ends the server on a port and starts it again from a launcher, e.g. to apply changed settings."""
        if self.state.get(url):
            return
        self.state[url] = "restarting"
        self.started_at[url] = time.monotonic()
        log.info("restarting %s on %s", lch.get("name"), port_of(url))

        def work():
            pid = pid_for(url)
            if pid:
                kill_tree(pid)
            proc = self.procs.pop(url, None)
            if proc and proc.poll() is None:
                kill_tree(proc.pid)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and pid_for(url):  # wait for the port to be free
                time.sleep(0.5)

            def again():
                self.state.pop(url, None)
                self.start(lch)

            self.m.commands.put(again)

        threading.Thread(target=work, daemon=True).start()
        self.m.tray.refresh()

    def done(self, url: str, message: str, fail: str = "") -> None:
        (log.warning if fail else log.info)("%s", message)

        def finish():
            self.state.pop(url, None)
            self.started_at.pop(url, None)
            if fail:
                self.failed[url] = fail
                self.active.pop(url, None)
            self.m.tray.notify(message)
            self.m.tray.refresh()

        self.m.commands.put(finish)


# --------------------------------------------------------------------------- polling

class Poller:
    """Polls one llama-server's /slots and derives live rates from what changed."""

    def __init__(self, url: str, reset_mode: str = "chat"):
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
        self.down_since = time.monotonic()
        self.error = ""
        self._fails = 0
        self.reset_mode = reset_mode
        self._strata_base = None  # Strata: its output-token counter when the current count began
        self._strata_start = 0  # Strata: its output-token counter when the current request began
        self._pending = False  # a new request whose chat (same or new) isn't known yet
        self._prev_prompt = 0  # prompt tokens of the last request
        self._reset_now = False  # "Reset total now" was clicked
        self.total = 0  # output tokens for the current prompt
        self._base = 0  # finished requests' output in this chat
        self._cur_task = None
        self._cur_decoded = 0
        self.kind = ""  # "llama" | "strata", learned from /health
        self.loaded = True  # Strata: is the model in memory
        self._strata_prev = (False, 0, 0)  # (busy, generated, prompt_tokens)
        self.metrics: dict | None = None  # Strata: the last /metrics answer (the stats window shows it)
        self.slots: list | None = None  # llama-server: the last /slots answer
        self.lock = threading.Lock()
        self._stop = threading.Event()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "url": self.url, "name": self.name, "up": self.up, "busy": self.busy, "total": self.total,
                "out_rate": self.out_rate, "pp_rate": self.pp_rate, "used": self.used, "ctx": self.ctx,
                "down_since": self.down_since, "kind": self.kind, "loaded": self.loaded,
            }

    def details(self) -> tuple[dict | None, list | None]:
        """The last full answers from the server, for the stats window."""
        with self.lock:
            return self.metrics, self.slots

    def _offline(self, e: Exception) -> None:
        # a busy server can be slow to answer: only call it offline after a few misses in a row,
        # unless the connection was refused, which means nothing is listening any more
        self._fails += 1
        refused = isinstance(getattr(e, "reason", e), ConnectionRefusedError)
        if refused or self._fails >= 3 or not self.up:
            with self.lock:
                if self.up:
                    self.down_since = time.monotonic()
                self.up, self.busy, self.error = False, False, str(e)
                self.name, self.kind = "", ""  # another server may come up on this port
                self.metrics = self.slots = None
                self._name_at = 0.0

    def _poll_strata(self) -> None:
        """Strata: /metrics has a 'live' section with state, prompt progress, tokens generated and speed."""
        try:
            m = fetch_json(f"{self.url}/metrics", 4)
            live, eng = m.get("live") or {}, m.get("engine") or {}
        except Exception as e:  # noqa: BLE001
            self._offline(e)
            return
        self._fails = 0
        now = time.monotonic()
        state = live.get("state") or "idle"
        busy = state in ("reading", "generating")
        gen = int(live.get("generated") or 0)
        prompt = int(live.get("prompt_tokens") or 0)
        # Strata's running total of output tokens from finished requests: counting from it catches every request,
        # even short ones that start and finish between two polls
        done_out = int((m.get("totals") or {}).get("output_tokens") or 0)
        was_busy, prev_gen, prev_prompt = self._strata_prev
        new_request = busy and (not was_busy or gen < prev_gen or (prompt and prompt != prev_prompt and gen <= prev_gen))
        finished = (m.get("requests") or [{}])[0] or {}  # newest first
        if self._strata_base is None or done_out < self._strata_base:  # first look, or Strata restarted
            self._strata_base = done_out
        if new_request:
            self._strata_start, self._pending = done_out, True
            if self.reset_mode == "request":
                self._strata_base = done_out
            self._prev_prompt = int(finished.get("prompt_tokens") or self._prev_prompt or 0)
        if self._pending and (state == "generating" or not busy):
            # the request's cache reuse is known once it starts writing, or from its record once it's done
            src = live if busy else finished
            if self.reset_mode == "chat" and self._new_chat(int(src.get("reused") or 0)):
                self._strata_base = self._strata_start
            self._pending = False
        if self._reset_now:
            self._strata_base, self._reset_now = done_out, False
        self._strata_prev = (busy, gen, prompt)
        if not self.name and now - self._name_at > NAME_RETRY_S:
            self._name_at = now
            self.name = short_model(eng.get("model") or "") or model_name(self.url)
        with self.lock:
            self.metrics = m
            self.up, self.busy, self.error = True, busy, ""
            self.loaded = state != "unloaded"
            self.ctx = int(eng.get("context") or eng.get("max_context") or self.ctx or 0)
            if state == "generating" and live.get("tok_s"):
                self.out_rate = float(live["tok_s"])
            read, total = live.get("prompt_read"), live.get("prompt_total")
            if live.get("prefill_tok_s_mean"):  # Strata's own prompt-reading speed (what its Monitor shows)
                self.pp_rate = float(live["prefill_tok_s_mean"])
            self.total = max(0, done_out - self._strata_base + (gen if busy else 0))
            if busy:
                self.used = (int(total or prompt) if state == "reading" else prompt) + gen

    def poll_once(self) -> None:
        if not self.kind:
            kind = server_kind(self.url)
            if not kind:
                self._offline(ConnectionError("no answer from /health"))
                return
            with self.lock:
                self.kind = kind
        if self.kind == "strata":
            self._poll_strata()
            return
        try:
            slots = fetch_json(f"{self.url}/slots", 4)
            if not isinstance(slots, list):
                raise ValueError("unexpected /slots response")
        except Exception as e:  # noqa: BLE001
            self._offline(e)
            return
        self._fails = 0

        now = time.monotonic()
        if not self.name and now - self._name_at > NAME_RETRY_S:
            self._name_at = now
            name = model_name(self.url)
            with self.lock:
                self.name = name

        busy_any = False
        best = None  # (n_ctx, used, task, decoded, prompt, prompt read) of the slot to report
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
            entry = (s.get("n_ctx", 0), used, task, decoded, p_total, p_done)
            if processing:
                if not busy_any or used > best[1]:
                    best = entry
                busy_any = True
            elif not busy_any and (best is None or used > best[1]):
                best = entry

        with self.lock:
            self.slots = slots
            self.up, self.busy, self.error = True, busy_any, ""
            if best:
                self.ctx = best[0]
                if best[1] > 0:
                    self.used = best[1]
            if self._reset_now:
                self._base, self._cur_decoded, self._reset_now = 0, 0, False
                self.total = 0
            if best and (busy_any or best[2] == self._cur_task):  # also the last tokens of a request that just ended
                self._count(best[2], best[3], best[4], best[5])

    def _new_chat(self, reused: int) -> bool:
        """A request that doesn't reuse most of the last prompt from cache belongs to a different chat."""
        return self._prev_prompt > 0 and reused < CHAT_REUSE * self._prev_prompt

    def _count(self, task, decoded: int, prompt: int, prompt_read: int) -> None:
        """Running output total for the current chat (caller holds the lock)."""
        if task != self._cur_task:
            if self._cur_task is not None:
                self._base += self._cur_decoded
            if self.reset_mode == "request":
                self._base = 0
            self._pending = self._cur_task is not None and self.reset_mode == "chat"
            self._cur_task, self._cur_decoded = task, 0
        if self._pending and decoded > 0:  # the prompt is read: what wasn't read again came from cache
            if self._new_chat(prompt - prompt_read):
                self._base = 0
            self._pending = False
        if decoded > 0 or not self._pending:
            self._prev_prompt = prompt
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

        def items():
            out = [
                Item("Show bar", do(lambda: self.m.set_visible(not cfg["visible"])),
                     checked=lambda _i: bool(cfg["visible"]), default=True),
            ]
            for row in self.m.server_actions():  # (label, fn) per server/launcher
                out.append(Item(row[0], do(row[1]), enabled=row[2]))
            out += [
                Menu.SEPARATOR,
                Item("Servers & launchers…", do(self.m.open_servers)),
                Item("Find servers now", do(lambda: self.m.auto_find(report=True))),
                Item("Reset token total now", do(self.m.reset_totals)),
                Menu.SEPARATOR,
                Item("Compact", do(lambda: self.m.toggle_compact(flip=True)), checked=lambda _i: bool(cfg["compact"])),
                Item("Always on top", do(self.m.flip_topmost), checked=lambda _i: bool(cfg["topmost"])),
                Item("Start with Windows", do(self.m.flip_startup), checked=lambda _i: startup_enabled(),
                     visible=sys.platform == "win32"),
                Menu.SEPARATOR,
                Item("Quit", do(self.m.quit)),
            ]
            return out

        self._images = {True: draw_icon(64, True), False: draw_icon(64, False)}
        self.icon = pystray.Icon(APP_ID, self._images[False], APP_NAME, Menu(items))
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
                self.icon.notify(text[:250], APP_NAME)
            except Exception:  # noqa: BLE001 - notifications are best-effort
                pass

    def refresh(self) -> None:
        if self.icon:
            try:
                self.icon.update_menu()
            except Exception:  # noqa: BLE001
                pass

    def stop(self) -> None:
        if self.icon:
            self.icon.stop()


# --------------------------------------------------------------------------- dialogs

def styled_button(parent, text, cmd, primary=False):
    return tk.Button(
        parent, text=text, command=cmd, font=FONT_DIM, relief="flat", padx=12, pady=3,
        bg=GREEN if primary else BAR_BG, fg=BG if primary else FG,
        activebackground=SEP, activeforeground=FG, cursor="hand2",
    )


def styled_entry(parent, var):
    return tk.Entry(
        parent, textvariable=var, font=FONT_DIM, bg=BAR_BG, fg=FG, insertbackground=FG, relief="flat",
        highlightthickness=1, highlightcolor=GREEN, highlightbackground=SEP,
    )


def styled_listbox(parent, height):
    return tk.Listbox(
        parent, height=height, width=64, font=FONT_DIM, bg=BAR_BG, fg=FG, selectbackground=SEP, selectforeground=FG,
        relief="flat", highlightthickness=1, highlightcolor=GREEN, highlightbackground=SEP, activestyle="none",
        exportselection=False,
    )


def new_window(meter: "Meter", title: str) -> tk.Toplevel:
    """A centered, always-in-front window that doesn't block the bar."""
    w = tk.Toplevel(meter.root)
    w.title(f"{APP_NAME}: {title}")
    w.configure(bg=BG, padx=16, pady=14)
    w.resizable(False, False)
    w.attributes("-topmost", True)
    try:
        from PIL import ImageTk

        w._icon = ImageTk.PhotoImage(draw_icon(32))  # keep a reference on the window
        w.iconphoto(False, w._icon)
    except Exception:  # noqa: BLE001 - Pillow is optional
        pass
    return w


def show_window(w: tk.Toplevel, focus=None) -> None:
    w.update_idletasks()
    sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
    w.geometry(f"+{(sw - w.winfo_reqwidth()) // 2}+{(sh - w.winfo_reqheight()) // 3}")
    w.deiconify()
    w.lift()
    w.focus_force()
    if focus is not None:
        focus.focus_set()


def activate(w) -> int:
    """Makes a window the active one (Windows), returning its handle, or 0."""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes

        u = ctypes.windll.user32
        hwnd = u.GetAncestor(w.winfo_id(), 2)  # GA_ROOT: Tk's outer window
        if u.GetForegroundWindow() != hwnd and not u.SetForegroundWindow(hwnd):
            log.info("couldn't make the bar the active window for its menu")
        return hwnd
    except Exception:  # noqa: BLE001
        return 0


def window_alive(w) -> bool:
    try:
        return bool(w.winfo_exists())
    except tk.TclError:
        return False


CMD_TOKEN = re.compile(r'(?:[^\s"]+|"[^"]*"?)+')


def split_command(command: str) -> list[str]:
    """A Windows command line split into arguments, keeping quotes ("C:\\a b\\x.exe" stays one piece)."""
    return CMD_TOKEN.findall(command)


def is_flag(token: str) -> bool:
    return token.startswith("-") and not re.match(r"-\.?\d", token)  # "-1" is a value, not a flag


def format_command(command: str) -> str:
    """Show a command line the way it reads in PowerShell: the program, then one flag (and its values) per line."""
    tokens = split_command(command)
    if not tokens:
        return ""
    lines, cur = [], [tokens[0]]
    for tok in tokens[1:]:
        if is_flag(tok):
            lines.append(cur)
            cur = [tok]
        else:
            cur.append(tok)
    lines.append(cur)
    first = " ".join(lines[0])
    if first.startswith('"'):
        first = "& " + first  # PowerShell runs a quoted program path with &
    out = [first] + ["  " + " ".join(ln) for ln in lines[1:]]
    return " `\n".join(out)


def parse_command(text: str) -> str:
    """The single command line from the edit box: undoes the PowerShell layout (&, ` line breaks, # comments)."""
    parts = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("`"):
            line = line[:-1].rstrip()
        parts.append(line)
    command = " ".join(split_command(" ".join(parts)))
    return re.sub(r"^&\s+", "", command)


CMD_COLORS = {"program": "#7aa2f7", "flag": "#e27ae0", "string": "#9ece6a", "var": "#7aa2f7", "comment": "#6b7280",
              "tick": "#6b7280"}


def name_fields(w, lch: dict) -> tuple[tk.StringVar, tk.StringVar]:
    """The Name and Short name boxes at the top of a launcher window (grid rows 0-1)."""
    f = tk.Frame(w, bg=BG)
    f.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 8))
    f.columnconfigure(0, weight=1)
    tk.Label(f, text="Name", bg=BG, fg=DIM, font=FONT_SMALL).grid(row=0, column=0, sticky="w")
    tk.Label(f, text="Short name on the bar (optional)", bg=BG, fg=DIM, font=FONT_SMALL).grid(
        row=0, column=1, sticky="w", padx=(10, 0))
    full, short = tk.StringVar(value=lch.get("name", "")), tk.StringVar(value=lch.get("short", ""))
    styled_entry(f, full).grid(row=1, column=0, sticky="we", ipady=4, pady=(2, 0))
    e = styled_entry(f, short)
    e.config(width=22)
    e.grid(row=1, column=1, sticky="we", ipady=4, pady=(2, 0), padx=(10, 0))
    return full, short


class ShortNameDialog:
    """Right-click -> Short name: a shorter name for a model or launcher on the bar, the menus and the tray."""

    def __init__(self, meter: "Meter", full: str, url: str = "", launcher: dict | None = None):
        self.m, self.full, self.url = meter, full, url
        self.launcher = launcher
        self.win = w = new_window(meter, "short name")
        tk.Label(w, text=f"Short name for {full}", bg=BG, fg=FG, font=FONT_DIM).grid(row=0, column=0, sticky="w")
        tk.Label(w, text="Shown on the bar, in the menus and in the tray. Leave it empty to show the full name.",
                 bg=BG, fg=DIM, font=FONT_SMALL).grid(row=1, column=0, sticky="w")
        self.var = tk.StringVar(value=(launcher or {}).get("short") or ("" if launcher else meter.cfg["short_names"].get(full, "")))
        e = styled_entry(w, self.var)
        e.grid(row=2, column=0, sticky="we", ipady=4, pady=(8, 12))
        e.bind("<Return>", lambda _e: self.save())
        btns = tk.Frame(w, bg=BG)
        btns.grid(row=3, column=0, sticky="e")
        styled_button(btns, "Cancel", w.destroy).pack(side="left")
        styled_button(btns, "Save", self.save, primary=True).pack(side="left", padx=(6, 0))
        w.bind("<Escape>", lambda _e: w.destroy())
        show_window(w, e)
        e.select_range(0, "end")

    def save(self) -> None:
        value = self.var.get().strip()
        value = "" if value == self.full else value
        if self.launcher:  # the launcher's own short name: other launchers of the same model keep theirs
            for lch in self.m.cfg["launchers"]:
                if lch.get("name") == self.launcher.get("name") and launcher_url(lch["command"]) == self.url:
                    if value:
                        lch["short"] = value
                    else:
                        lch.pop("short", None)
        elif value:
            self.m.cfg["short_names"][self.full] = value
        else:
            self.m.cfg["short_names"].pop(self.full, None)
        self.m.save()
        self.m.tray.refresh()
        self.win.destroy()


# --------------------------------------------------------------------------- fitting to the hardware

# llama-server options that change how much memory the model needs: passed on to llama-fit-params (not the user's
# own -ot: llama-fit-params refuses to fit when tensor overrides are set, so its fit leaves a little extra room)
FIT_INPUT_FLAGS = {"-c", "--ctx-size", "-np", "--parallel", "-fa", "--flash-attn", "-ctk", "--cache-type-k", "-ctv",
                   "--cache-type-v", "-b", "--batch-size", "-ub", "--ubatch-size",
                   "--load-mode", "-lzm", "--lazy-mode", "-sm", "--split-mode", "-ts", "--tensor-split", "-mg",
                   "--main-gpu", "-dev", "--device", "--no-mmap", "-kvu", "--kv-unified", "--swa-full"}
# the options llama-fit-params decides; a fit replaces the launcher's own
FIT_OUTPUT_FLAGS = {"-ngl", "--gpu-layers", "--n-gpu-layers", "--n-cpu-moe", "-ncmoe", "--cpu-moe", "-cmoe"}


def command_groups(command: str) -> list[list[str]]:
    """The server command of a launcher (a script's & line onwards, variables filled in) as [option, values...] groups;
    the first group is the program."""
    text = expand_ps(command)
    if is_script(command):
        lines = text.split("\n")
        start = next((i for i, ln in enumerate(lines) if ln.strip().startswith("&")), 0)
        text = "\n".join(lines[start:])
    tokens = [t.strip('"') if t.count('"') == 2 and t[0] == t[-1] == '"' else t for t in split_command(parse_command(text))]
    groups: list[list[str]] = []
    for t in tokens:
        if is_flag(t) or not groups:
            groups.append([t])
        else:
            groups[-1].append(t)
    return groups


def llama_fit(command: str) -> dict:
    """Runs llama.cpp's llama-fit-params for a llama-server launcher: how many layers fit on the GPU, and which
    expert weights go to the CPU, for the memory free right now. {"ngl", "ot": [...], "args"} or {"error"}."""
    groups = command_groups(command)
    if not groups:
        return {"error": "the launcher has no command"}
    exe = os.path.join(os.path.dirname(groups[0][0].strip('"')), "llama-fit-params.exe")
    if not os.path.isfile(exe):
        return {"error": f"this llama.cpp build has no llama-fit-params.exe (looked in {os.path.dirname(exe)})"}
    model = next((g[1] for g in groups if g[0] in ("-m", "--model") and len(g) > 1), "")
    if not model:
        return {"error": "the command has no -m model"}
    args = [exe, "-m", model]
    for g in groups[1:]:
        if g[0] in FIT_INPUT_FLAGS:
            args += g
    if any(g[0].startswith("--spec") or g[0] in ("-md", "--model-draft") for g in groups):
        args += ["--fit-target", "1536"]  # a drafter needs memory the fit doesn't see: leave more room
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=180, creationflags=NO_WINDOW,
                             encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": f"llama-fit-params didn't finish: {e}"}
    line = next((ln for ln in reversed(out.stdout.splitlines()) if "-ngl" in ln), "")
    if not line:
        why = [ln for ln in (out.stderr + out.stdout).splitlines() if "error" in ln.lower()]
        return {"error": (why[-1].strip() if why else "llama-fit-params gave no answer")[:200]}
    toks = [t.strip('"') for t in split_command(line)]
    ngl = next((toks[i + 1] for i, t in enumerate(toks) if t == "-ngl" and i + 1 < len(toks)), "")
    ots = [toks[i + 1] for i, t in enumerate(toks) if t in ("-ot", "--override-tensor") and i + 1 < len(toks)]
    return {"ngl": ngl, "ot": ots, "args": args}


def fitted_text(text: str, ngl: str, ots: list[str]) -> str:
    """The launcher's text with the fit applied, one option per line as the editor lays it out: -ngl set, the old
    --n-cpu-moe and fitted -ot lines replaced by the new -ot."""
    lines = text.split("\n")
    out, at = [], None
    for ln in lines:
        st = ln.strip().rstrip("`").strip()
        flag = st.split(" ", 1)[0] if st else ""
        if flag in FIT_OUTPUT_FLAGS - {"-ngl", "--gpu-layers", "--n-gpu-layers"}:
            continue
        if flag in ("-ot", "--override-tensor") and "blk\\." in st:
            continue  # an earlier fit's
        if flag in ("-ngl", "--gpu-layers", "--n-gpu-layers"):
            indent = ln[: len(ln) - len(ln.lstrip())]
            ln = f"{indent}{flag} {ngl}" + (" `" if ln.rstrip().endswith("`") else "")
            at = len(out)
        out.append(ln)
    if at is None:  # no -ngl yet: after the program line
        at = next((i for i, ln in enumerate(out) if ln.strip().startswith("&") or ln.strip().startswith('"')), 0)
        out.insert(at + 1, f"  -ngl {ngl} `")
        at += 1
    if not out[at].rstrip().endswith("`"):
        out[at] += " `"
    indent = out[at][: len(out[at]) - len(out[at].lstrip())] or "  "
    last_ot_line = f'{indent}-ot "{",".join(ots)}"' if ots else ""
    if last_ot_line:
        later = any(ln.strip() and not ln.strip().startswith("#") for ln in out[at + 1:])
        out.insert(at + 1, last_ot_line + (" `" if later else ""))
    return "\n".join(out)


# Strata options that depend on the graphics card and memory, which Strata's setup chooses for this PC
STRATA_HW_FLAGS = ("--vram-reserve-mib", "--kv", "--kv-resident", "--expert-cache", "--prefill", "--spec")


def strata_reference(prof: dict) -> tuple[str, dict] | None:
    """Strata's own launch profile for the same model (the one Strata set up and tuned on this PC)."""
    folder = os.path.join(STRATA_DIR, "launch")
    try:
        names = sorted(fn for fn in os.listdir(folder) if fn.endswith(".json") and fn.count(".") == 1)
    except OSError:
        return None
    for fn in names:
        path = os.path.join(folder, fn)
        try:
            ref = read_profile(path)
        except (OSError, ValueError):
            continue
        if ref.get("model_name") == prof.get("model_name") and ref.get("exe") == prof.get("exe"):
            return path, ref
    return None


def strata_hw_values(ref: dict) -> dict[str, list[str]]:
    """The hardware options Strata generated for its profile (before anyone's hand edits)."""
    args = [str(a) for a in (ref.get("args_derived") or ref.get("args_written") or ref.get("args") or [])]
    groups: dict[str, list[str]] = {}
    cur = None
    for a in args:
        if a.startswith("--"):
            cur = a
            groups[cur] = []
        elif cur:
            groups[cur].append(a)
    return {f: groups[f] for f in STRATA_HW_FLAGS if f in groups}


def strata_tune_note(ref_path: str) -> str:
    """What Strata's tuner measured for a profile, if it ran."""
    try:
        with open(ref_path[:-5] + ".tune.json", encoding="utf-8") as f:
            res = (json.load(f).get("result") or {})
    except (OSError, ValueError):
        return ""
    tok = (res.get("values") or {}).get("tuned_tok_s") or (res.get("values") or {}).get("base_tok_s")
    msg = res.get("message") or ""
    return f"Strata's tuner on this PC: {tok} tok/s. {msg}".strip() if tok else msg


def replace_text(t: tk.Text, text: str) -> None:
    """Replaces a text box's contents as one step that Ctrl+Z undoes."""
    t.config(autoseparators=False)
    t.edit_separator()
    t.delete("1.0", "end")
    t.insert("1.0", text)
    t.edit_separator()
    t.config(autoseparators=True)


# --------------------------------------------------------------------------- launch commands as settings

def unquote(token: str) -> str:
    return token[1:-1] if len(token) > 1 and token[0] == token[-1] == '"' and '"' not in token[1:-1] else token


def quote_token(value: str) -> str:
    """A value as a command-line token: quoted when it has spaces or characters PowerShell reads itself."""
    if value.startswith("$") or (len(value) > 1 and value[0] == value[-1] == '"') or '"' in value:
        return value
    return f'"{value}"' if not value or re.search(r"[\s,;(){}@#&|<>`']", value) else value


def split_launch(command: str) -> dict | None:
    """A launcher's command as {preamble, program, groups: [[option, value tokens...]], postamble, script}: a
    script's lines before and after its & command stay as they are. None if it isn't program-then-options."""
    script = is_script(command)
    pre, post, body = "", "", command
    if script:
        lines = command.split("\n")
        start = next((i for i, ln in enumerate(lines) if ln.strip().startswith("&")), None)
        if start is None:
            return None
        end = start
        while end < len(lines) - 1 and lines[end].rstrip().endswith("`"):
            end += 1
        pre, body, post = "\n".join(lines[:start]), "\n".join(lines[start:end + 1]), "\n".join(lines[end + 1:])
    tokens = split_command(parse_command(body))
    if not tokens:
        return None
    groups: list[list[str]] = []
    for t in tokens[1:]:
        if is_flag(t):
            groups.append(t.split("=", 1) if t.startswith("--") and "=" in t else [t])
        elif groups:
            groups[-1].append(t)
        else:
            return None  # a value before any option: not something the settings form can show
    return {"preamble": pre, "program": tokens[0], "groups": groups, "postamble": post, "script": script}


def join_launch(parts: dict, program: str, groups: list[list[str]]) -> str:
    if not parts.get("script"):
        return " ".join([program] + [t for g in groups for t in g])
    body = " `\n".join([f"& {program}"] + ["  " + " ".join(g) for g in groups])
    pre, post = parts.get("preamble") or "", parts.get("postamble") or ""
    return (pre + "\n" if pre else "") + body + ("\n" + post if post else "")


def setup_dark_ttk(w) -> None:
    style = ttk.Style(w)
    style.theme_use("clam")
    style.configure("QT.TCombobox", fieldbackground=BAR_BG, background=BAR_BG, foreground=FG, arrowcolor=FG,
                    bordercolor=SEP, lightcolor=BAR_BG, darkcolor=BAR_BG, insertcolor=FG, padding=(6, 3))
    style.map("QT.TCombobox", fieldbackground=[("readonly", BAR_BG)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", BAR_BG)], selectforeground=[("readonly", FG)],
              bordercolor=[("focus", GREEN)])
    w.option_add("*TCombobox*Listbox.background", BAR_BG)
    w.option_add("*TCombobox*Listbox.foreground", FG)
    w.option_add("*TCombobox*Listbox.selectBackground", SEP)
    w.option_add("*TCombobox*Listbox.selectForeground", FG)
    w.option_add("*TCombobox*Listbox.font", FONT_DIM)


class ParamEditor(tk.Frame):
    """An engine's settings as a form, one per row: the option, its value (a box, a tick, a list or a file) and ✕.
    Only the engine's real options can be added, and each value is checked against what the option takes."""

    def __init__(self, parent, engine_label: str, height: int = 380, width: int = 720, quote=None, expand=None):
        super().__init__(parent, bg=BG)
        self.engine_label = engine_label
        self.catalog: Catalog | None = None
        self.read_error = ""
        self.rows: list[dict] = []
        self.history: list[list[tuple]] = []
        self.quote = quote or (lambda v: v)
        self.expand = expand or (lambda v: v)
        setup_dark_ttk(self.winfo_toplevel())

        outer = tk.Frame(self, bg=BAR_BG, highlightthickness=1, highlightbackground=SEP)
        outer.pack(fill="both", expand=True)
        self.canvas = c = tk.Canvas(outer, bg=BAR_BG, highlightthickness=0, height=height, width=width)
        ys = tk.Scrollbar(outer, orient="vertical", command=c.yview)
        c.config(yscrollcommand=ys.set)
        c.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.form = tk.Frame(c, bg=BAR_BG, padx=8, pady=6)
        self.form_id = c.create_window(0, 0, window=self.form, anchor="nw")
        self.form.bind("<Configure>", lambda _e: c.config(scrollregion=c.bbox("all")))
        c.bind("<Configure>", lambda e: c.itemconfigure(self.form_id, width=e.width))
        self.form.columnconfigure(1, weight=1)
        self.winfo_toplevel().bind("<MouseWheel>", self._wheel, add="+")

        add = tk.Frame(self, bg=BG)
        add.pack(fill="x", pady=(8, 0))
        tk.Label(add, text="Add a setting", bg=BG, fg=DIM, font=FONT_SMALL).pack(side="left")
        self.add_var = tk.StringVar()
        self.add_box = ttk.Combobox(add, textvariable=self.add_var, style="QT.TCombobox", font=FONT_DIM, width=34,
                                    height=16)
        self.add_box.pack(side="left", padx=(8, 0))
        self.add_box.bind("<KeyRelease>", self._filter)
        self.add_box.bind("<<ComboboxSelected>>", lambda _e: self._describe(self.add_var.get().strip()))
        self.add_box.bind("<Return>", lambda _e: self.add())
        styled_button(add, "Add", self.add).pack(side="left", padx=(6, 0))
        self.count = tk.Label(add, text="", bg=BG, fg=DIM, font=FONT_SMALL)
        self.count.pack(side="right")
        self.help = tk.Label(self, text="", bg=BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left",
                             wraplength=width)
        self.help.pack(fill="x", pady=(6, 0))

    # ---- data in and out ----

    def set_catalog(self, catalog: "Catalog | None", error: str = "") -> None:
        self.collect()
        self.catalog, self.read_error = catalog, error
        names = catalog.names() if catalog else []
        self.add_box.config(values=names)
        self.count.config(text=f"{len(names)} settings read from the {self.engine_label}" if catalog else
                          (error or f"couldn't read the {self.engine_label}'s settings"),
                          fg=DIM if catalog else YELLOW)
        self.render()

    def set_groups(self, groups: list[list[str]], raw: bool = True) -> None:
        """Rows from [option, value tokens...] groups. raw: the tokens are as written in a command line (quoted)."""
        self.rows = []
        for g in groups:
            shown = " ".join(unquote(t) for t in g[1:]) if raw else " ".join(g[1:])
            self.rows.append({"flag": g[0], "raw": list(g[1:]), "shown": shown, "value": shown, "on": True})
        self.render()

    def collect(self) -> None:
        for r in self.rows:
            if "var" in r:
                r["value"] = r["var"].get() if r.get("kind") != "flag" else ""
                if r.get("kind") == "flag":
                    r["on"] = bool(r["var"].get())

    def groups(self) -> list[list[str]]:
        """[option, value tokens...] for each row that's on, in order; an unchanged value keeps its tokens as written."""
        self.collect()
        out = []
        for r in self.rows:
            if r.get("kind") == "flag":
                if r["on"]:
                    out.append([r["flag"]])
                continue
            v = r["value"].strip()
            if v == r["shown"].strip():
                out.append([r["flag"], *r["raw"]])
                continue
            opt = self.catalog.find(r["flag"]) if self.catalog else None
            many = (opt.nargs > 1) if opt and opt.kind != "any" else len(r["raw"]) > 1
            values = [unquote(t) for t in split_command(v)] if many else ([v] if v else [])
            out.append([r["flag"], *(self.quote(x) for x in values)])
        return out

    def problems(self) -> list[str]:
        """What's wrong, row by row (the rows are marked red); empty when the settings can be saved."""
        self.collect()
        out = []
        for r in self.rows:
            msg = self.check(r)
            r["label"].config(fg=RED if msg else CMD_COLORS["flag"]) if "label" in r else None
            if msg:
                out.append(msg)
        return out

    def check(self, r: dict) -> str:
        if not self.catalog:
            return ""
        if r.get("kind") == "flag":
            return ""
        value = r.get("value", "")
        expanded = self.expand(value)
        if "$" in expanded:  # a script variable set by code: its value isn't known until it runs
            return "" if self.catalog.find(r["flag"]) else self.catalog.check(r["flag"], "", self.engine_label)
        return self.catalog.check(r["flag"], unquote(expanded), self.engine_label)

    # ---- editing ----

    def snapshot(self) -> None:
        self.collect()
        self.history.append([dict((k, v) for k, v in r.items() if k not in ("var", "label", "widget")) for r in self.rows])
        del self.history[:-30]

    def undo(self) -> bool:
        if not self.history:
            return False
        self.rows = self.history.pop()
        self.render()
        return True

    def find_rows(self, *flags: str) -> list[dict]:
        self.collect()
        names = set(flags)
        if self.catalog:
            for f in flags:
                o = self.catalog.find(f)
                if o:
                    names |= set(o.names)
        return [r for r in self.rows if r["flag"] in names]

    def set_value(self, flag: str, value: str, after: str | None = None) -> str:
        """Sets an option (adding it when it isn't there); returns its old value, or None if it was added."""
        rows = self.find_rows(flag)
        if rows:
            old = rows[0]["value"]
            rows[0]["value"] = value
            if isinstance(rows[0].get("var"), tk.StringVar):
                rows[0]["var"].set(value)
            return old
        row = {"flag": flag, "raw": [], "shown": "\0", "value": value, "on": True}
        at = len(self.rows)
        if after:
            hits = [i for i, r in enumerate(self.rows) if r in self.find_rows(after)]
            at = hits[-1] + 1 if hits else at
        self.rows.insert(at, row)
        return None

    def remove_rows(self, rows: list[dict]) -> None:
        self.rows = [r for r in self.rows if not any(r is x for x in rows)]

    def add(self) -> None:
        name = self.add_var.get().strip().split(" ")[0]
        if not name:
            return
        opt = self.catalog.find(name) if self.catalog else None
        if self.catalog and not opt:
            self.help.config(text=f"✗ {name} isn't a {self.engine_label} setting. Pick one from the list.", fg=RED)
            return
        if not name.startswith("-"):
            self.help.config(text="✗ A setting starts with - or --.", fg=RED)
            return
        self.snapshot()
        self.rows.append({"flag": name, "raw": [], "shown": "\0", "value": "", "on": True})
        self.add_var.set("")
        self.add_box.config(values=self.catalog.names() if self.catalog else [])
        self.render()
        new = self.rows[-1]
        if "widget" in new:
            new["widget"].focus_set()
        self.canvas.update_idletasks()
        self.canvas.yview_moveto(1.0)
        self._describe(name)

    def delete(self, row: dict) -> None:
        self.snapshot()
        self.remove_rows([row])
        self.render()

    # ---- the form ----

    def render(self) -> None:
        self.collect()
        for child in self.form.winfo_children():
            child.destroy()
        for i, r in enumerate(self.rows):
            self._row(i, r)
        if not self.rows:
            tk.Label(self.form, text="No settings yet: add one below.", bg=BAR_BG, fg=DIM, font=FONT_SMALL).grid(
                row=0, column=0, sticky="w", pady=8)
        self.problems()

    def _row(self, i: int, r: dict) -> None:
        opt = self.catalog.find(r["flag"]) if self.catalog else None
        kind = opt.kind if opt else "text"
        if kind == "flag" and r["value"].strip():
            kind = "text"  # a value where none belongs: show it so it can be fixed
        r["kind"] = kind
        lab = tk.Label(self.form, text=r["flag"], bg=BAR_BG, fg=CMD_COLORS["flag"], font=("Consolas", 10), anchor="w")
        lab.grid(row=i, column=0, sticky="w", padx=(0, 12), pady=2)
        lab.bind("<Enter>", lambda *_e, r=r: self._describe(r["flag"], r))
        r["label"] = lab
        widget, browse = None, None
        if kind == "flag":
            r["var"] = tk.BooleanVar(value=r.get("on", True))
            widget = tk.Checkbutton(self.form, variable=r["var"], bg=BAR_BG, activebackground=BAR_BG,
                                    selectcolor=BG, fg=FG, relief="flat", highlightthickness=0, anchor="w")
            widget.grid(row=i, column=1, sticky="w", pady=2)
        else:
            r["var"] = tk.StringVar(value=r["value"])
            if kind in ("choice",) and opt and "$" not in r["value"]:
                values = list(opt.choices) + ([""] if opt.optional else [])
                widget = ttk.Combobox(self.form, textvariable=r["var"], values=values, style="QT.TCombobox",
                                      font=FONT_DIM, state="readonly")
                widget.bind("<<ComboboxSelected>>", lambda *_e, r=r: self._changed(r))
            else:
                widget = styled_entry(self.form, r["var"])
                widget.config(font=("Consolas", 10))
            widget.grid(row=i, column=1, sticky="we", pady=2, ipady=2)
            if kind == "path" and opt:
                browse = styled_button(self.form, "Browse…", lambda r=r, o=opt: self._browse(r, o))
                browse.config(padx=8, pady=0, font=FONT_SMALL)
                browse.grid(row=i, column=2, sticky="w", padx=(6, 0))
            if isinstance(widget, tk.Entry):
                widget.after_idle(lambda w=widget: w.xview_moveto(1.0))  # a long path shows its file name
        r["widget"] = widget
        r["var"].trace_add("write", lambda *_a, r=r: self._changed(r))
        widget.bind("<FocusIn>", lambda *_e, r=r: self._describe(r["flag"], r), add="+")
        x = tk.Label(self.form, text="✕", bg=SEP, fg=FG, font=FONT_SMALL, width=3, cursor="hand2")
        x.grid(row=i, column=3, sticky="e", padx=(6, 0), pady=2)
        x.bind("<Button-1>", lambda *_e, r=r: self.delete(r))

    def _changed(self, r: dict) -> None:
        if "var" not in r:
            return
        r["value"] = r["var"].get() if r.get("kind") != "flag" else ""
        if r.get("kind") == "flag":
            r["on"] = bool(r["var"].get())
        msg = self.check(r)
        r["label"].config(fg=RED if msg else CMD_COLORS["flag"])
        if msg:
            self.help.config(text=f"✗ {msg}", fg=RED)
        else:
            self._describe(r["flag"], r)

    def _describe(self, flag: str, r: dict | None = None) -> None:
        if r is not None:
            msg = self.check(r)
            if msg:
                self.help.config(text=f"✗ {msg}", fg=RED)
                return
        opt = self.catalog.find(flag) if self.catalog else None
        if not opt:
            self.help.config(text="", fg=DIM)
            return
        names = ", ".join(opt.names)
        takes = {"flag": "on/off", "number": "a number", "path": "a file", "choice": "one of " + ", ".join(opt.choices),
                 "choices": "a comma list of " + ", ".join(opt.choices), "text": opt.placeholder or "text",
                 "any": "a value if it needs one"}.get(opt.kind, "")
        self.help.config(text=f"{names}  ·  takes {takes}\n{opt.help}".strip(), fg=DIM)

    def _browse(self, r: dict, opt: "Option") -> None:
        from tkinter import filedialog

        cur = unquote(self.expand(r["var"].get().strip()))
        start = cur if os.path.isdir(cur) else os.path.dirname(cur) if cur else ""
        if opt.folder:
            path = filedialog.askdirectory(parent=self.winfo_toplevel(), initialdir=start or None)
        else:
            path = filedialog.askopenfilename(parent=self.winfo_toplevel(), initialdir=start or None)
        if path:
            r["var"].set(os.path.normpath(path))

    def _filter(self, e) -> None:
        if e.keysym in ("Return", "Up", "Down", "Escape"):
            return
        text = self.add_var.get().strip().lower()
        names = self.catalog.names() if self.catalog else []
        if text:
            names = [n for n in names if text in n.lower()] or names
        self.add_box.config(values=names)
        if text:
            self._describe(self.add_var.get().strip())

    def _wheel(self, e) -> None:
        try:
            over = self.winfo_containing(e.x_root, e.y_root)
        except (KeyError, tk.TclError):
            return
        if over is not None and str(over).startswith(str(self.canvas)) and not isinstance(over, ttk.Combobox):
            self.canvas.yview_scroll(int(-e.delta / 120), "units")


def load_catalog_async(meter: "Meter", engine: "Engine", program: str, done) -> None:
    """Reads an engine's settings off the window's thread (Strata's takes a few seconds the first time)."""
    def work():
        try:
            cat = engine.catalog(program)
            err = "" if cat else f"couldn't read the settings of {program}"
        except Exception as e:  # noqa: BLE001
            cat, err = None, f"couldn't read the settings: {e}"
        meter.commands.put(lambda: done(cat, err))

    threading.Thread(target=work, daemon=True).start()


class LauncherDialog:
    """Add or edit one launcher. A known engine's command (llama-server) shows as a settings form; anything else, or
    on request, as text."""

    def __init__(self, parent: "ServersDialog", launcher: dict | None, port: str | None = None):
        self.parent = parent
        self.original = launcher
        self.port = port or (launcher_url(launcher["command"]) if launcher and launcher.get("command") else None)
        self.win = w = new_window(parent.m, f"launcher for {port_of(self.port)}" if self.port else "launcher")
        lch = launcher or {"name": "", "command": "", "cwd": ""}
        self.parts: dict | None = None
        self.engine = None
        self.mode = "text"

        self.name, self.short = name_fields(w, lch)

        head = tk.Frame(w, bg=BG)
        head.grid(row=2, column=0, columnspan=2, sticky="we")
        self.head_text = tk.Label(head, text="", bg=BG, fg=DIM, font=FONT_SMALL)
        self.head_text.pack(side="left")
        self.switch = tk.Label(head, text="", bg=BG, fg=DIM, font=FONT_SMALL, cursor="hand2")
        self.switch.pack(side="right")
        self.switch.bind("<Button-1>", lambda _e: self.toggle())
        self.tidy_link = tk.Label(head, text="Tidy layout", bg=BG, fg=DIM, font=FONT_SMALL, cursor="hand2")
        self.tidy_link.bind("<Button-1>", lambda _e: self.tidy())

        self.body = tk.Frame(w, bg=BG)
        self.body.grid(row=3, column=0, columnspan=2, sticky="we", pady=(2, 8))
        self.body.columnconfigure(0, weight=1)

        # text mode
        self.text_box = box = tk.Frame(self.body, bg=BG)
        box.columnconfigure(0, weight=1)
        self.cmd = tk.Text(box, width=96, height=20, font=("Consolas", 10), bg=BAR_BG, fg=FG, insertbackground=FG,
                           relief="flat", wrap="none", undo=True, highlightthickness=1, highlightcolor=GREEN,
                           highlightbackground=SEP, padx=8, pady=6)
        ys = tk.Scrollbar(box, orient="vertical", command=self.cmd.yview)
        xs = tk.Scrollbar(box, orient="horizontal", command=self.cmd.xview)
        self.cmd.config(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.cmd.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="we")
        for tag, color in CMD_COLORS.items():
            self.cmd.tag_configure(tag, foreground=color)
        text = lch.get("command", "")
        self.cmd.insert("1.0", text if is_script(text) else format_command(text))
        self.cmd.bind("<<Paste>>", lambda _e: self.win.after(1, self.tidy))
        self.cmd.bind("<KeyRelease>", lambda _e: self.describe())

        # settings mode
        self.form_box = fb = tk.Frame(self.body, bg=BG)
        fb.columnconfigure(1, weight=1)
        tk.Label(fb, text="Executable", bg=BG, fg=DIM, font=FONT_SMALL).grid(row=0, column=0, sticky="w")
        self.program = tk.StringVar()
        pe = styled_entry(fb, self.program)
        pe.config(font=("Consolas", 10))
        pe.grid(row=0, column=1, sticky="we", ipady=3, padx=(8, 0))
        pe.bind("<FocusOut>", lambda _e: self.program_changed())
        b = styled_button(fb, "Browse…", self.browse_program)
        b.config(padx=8, font=FONT_SMALL)
        b.grid(row=0, column=2, padx=(6, 0))
        self.script_note = tk.Label(fb, text="", bg=BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left",
                                    cursor="hand2")
        self.script_note.grid(row=1, column=0, columnspan=3, sticky="we", pady=(4, 0))
        self.script_note.bind("<Button-1>", lambda _e: self.toggle())
        self.editor = ParamEditor(fb, "llama-server", quote=quote_token, expand=self.expand_value, width=700)
        self.editor.grid(row=2, column=0, columnspan=3, sticky="we", pady=(8, 0))

        tk.Label(w, text="Working folder (optional)", bg=BG, fg=DIM, font=FONT_SMALL).grid(
            row=4, column=0, sticky="w")
        self.cwd = tk.StringVar(value=lch.get("cwd", ""))
        styled_entry(w, self.cwd).grid(row=5, column=0, columnspan=2, sticky="we", ipady=4, pady=(2, 8))

        self.info = tk.Label(w, text="", bg=BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left", wraplength=720)
        self.info.grid(row=6, column=0, columnspan=2, sticky="we", pady=(0, 10))

        btns = tk.Frame(w, bg=BG)
        btns.grid(row=7, column=0, columnspan=2, sticky="we")
        self.fit_btn = styled_button(btns, "Fit to my GPU", self.fit)
        self.fit_btn.pack(side="left")
        styled_button(btns, "Save", self.save, primary=True).pack(side="right")
        styled_button(btns, "Cancel", w.destroy).pack(side="right", padx=(0, 6))
        w.bind("<Escape>", lambda _e: w.destroy())
        w.bind("<Control-z>", self.undo)

        if not self.to_settings(quiet=True):
            self.show_text()
        self.describe()
        show_window(w, self.cmd if self.mode == "text" else pe)

    # ---- the two views ----

    def show_text(self) -> None:
        self.mode = "text"
        self.form_box.grid_remove()
        self.text_box.grid(row=0, column=0, sticky="we")
        self.head_text.config(text="Command line or PowerShell script that starts the server")
        self.tidy_link.pack(side="right", padx=(0, 14))
        self.update_switch()
        self.describe()

    def update_switch(self) -> None:
        if self.mode == "settings":
            self.switch.config(text="Edit as text")
        else:
            parts = split_launch(self.text_command())
            eng = engine_for(self.resolve(parts["program"], parts)) if parts else None
            self.switch.config(text=f"Edit as {eng.label} settings" if eng else "")

    def to_settings(self, quiet: bool = False) -> bool:
        """Switches to the settings form, if the command is a known engine's program with its options."""
        c = self.text_command() if self.mode == "text" else self.command()
        parts = split_launch(c) if c else None
        eng = engine_for(self.resolve(parts["program"], parts)) if parts else None
        if not eng:
            if not quiet:
                self.info.config(text="The settings form is for a known engine's program followed by its options "
                                      "(llama-server ...).", fg=YELLOW)
            return False
        self.parts, self.engine, self.mode = parts, eng, "settings"
        self.text_box.grid_remove()
        self.tidy_link.pack_forget()
        self.form_box.grid(row=0, column=0, sticky="we")
        self.head_text.config(text=f"{eng.label} settings")
        self.program.set(unquote(parts["program"]))
        lines = [ln for ln in (parts["preamble"] + "\n" + parts["postamble"]).split("\n") if ln.strip()]
        self.script_note.config(text=(f"PowerShell script: {len(lines)} lines around the command (variables, "
                                      "checks) stay as they are. Edit as text to change them.") if parts["script"] else "")
        self.editor.engine_label = eng.label
        self.editor.set_groups(parts["groups"])
        self.load_catalog()
        self.update_switch()
        return True

    def toggle(self) -> None:
        if self.mode == "settings":
            c = self.command()
            self.cmd.delete("1.0", "end")
            self.cmd.insert("1.0", c if is_script(c) else format_command(c))
            self.show_text()
        else:
            self.to_settings()

    def load_catalog(self) -> None:
        program = self.resolve(self.program.get().strip(), self.parts)
        self.editor.count.config(text=f"reading the {self.engine.label}'s settings…", fg=DIM)

        def done(cat, err):
            if window_alive(self.win):
                self.editor.set_catalog(cat, err)

        load_catalog_async(self.parent.m, self.engine, program, done)

    # ---- reading the command ----

    def resolve(self, program: str, parts: dict | None) -> str:
        """The program file a (script's) command runs: its variable filled in."""
        if parts and parts.get("script") and program.startswith("$"):
            program = expand_ps(parts["preamble"] + "\n& " + program).rsplit("& ", 1)[-1]
        return unquote(program.strip())

    def expand_value(self, value: str) -> str:
        if self.parts and self.parts.get("script") and "$" in value:
            return expand_ps(self.parts["preamble"] + "\n" + value).rsplit("\n", 1)[-1]
        return value

    def text_command(self) -> str:
        text = self.cmd.get("1.0", "end-1c")
        return text.strip("\n") if is_script(text) else parse_command(text)

    def command(self) -> str:
        if self.mode == "text":
            return self.text_command()
        program = self.program.get().strip()
        program = program if program.startswith("$") else quote_token(program) if " " in program else program
        return join_launch(self.parts, program, self.editor.groups())

    def program_changed(self) -> None:
        if self.mode != "settings":
            return
        eng = engine_for(self.resolve(self.program.get().strip(), self.parts))
        if eng and eng is not self.engine:
            self.engine = eng
            self.editor.engine_label = eng.label
        if eng:
            self.load_catalog()

    def browse_program(self) -> None:
        from tkinter import filedialog

        cur = self.resolve(self.program.get().strip(), self.parts)
        path = filedialog.askopenfilename(parent=self.win, initialdir=os.path.dirname(cur) if cur else None,
                                          filetypes=[("Programs", "*.exe"), ("All files", "*.*")])
        if path:
            self.program.set(os.path.normpath(path))
            self.program_changed()

    def undo(self, _e=None):
        if self.mode == "settings" and not isinstance(self.win.focus_get(), (tk.Entry, ttk.Combobox)):
            if self.editor.undo():
                self.info.config(text="Undone.", fg=DIM)
            return "break"
        return None

    # ---- fitting ----

    def fit(self) -> None:
        """llama.cpp's own fit: the most layers and expert weights the GPU's free memory holds."""
        c = self.command()
        parts = split_launch(c) if c else None
        if not parts or STRATA_CONTROL.search(c) or not isinstance(engine_for(self.resolve(parts["program"], parts)),
                                                                   LlamaServer):
            self.info.config(text="Fit works for llama-server launchers.", fg=DIM)
            return
        busy = [port_of(u) for u, p in self.parent.m.pollers.items()
                if is_local(u) and p.snapshot()["up"] and p.snapshot()["loaded"]]
        self.info.config(text="Measuring what fits in the graphics memory free now…", fg=DIM)
        self.fit_btn.config(state="disabled")

        def work():
            res = llama_fit(c)

            def done():
                if not window_alive(self.win):
                    return
                self.fit_btn.config(state="normal")
                if res.get("error"):
                    self.info.config(text=f"✗ Couldn't fit: {res['error']}", fg=RED)
                    return
                if self.mode == "settings":
                    self.apply_fit(res)
                else:
                    replace_text(self.cmd, fitted_text(self.cmd.get("1.0", "end-1c"), res["ngl"], res["ot"]))
                    self.highlight()
                layers = sorted({int(n) for o in res["ot"] for n in re.findall(r"blk\\\.(\d+)\\\.", o)})
                cpu = f"; expert weights of layers {layers[0]}-{layers[-1]} stay on the CPU" if layers else \
                    "; everything fits on the GPU"
                note = (f" Another model is loaded on the GPU ({', '.join(busy)}), so this leaves room for it: "
                        "stop or unload it and fit again to use the whole card.") if busy else ""
                self.info.config(text=f"✓ Fitted by llama.cpp: -ngl {res['ngl']}{cpu}. Check it and press Save; "
                                      f"Ctrl+Z undoes it.{note}", fg=YELLOW if busy else GREEN)

            self.parent.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def apply_fit(self, res: dict) -> None:
        ed = self.editor
        ed.snapshot()
        ed.remove_rows([r for r in ed.find_rows(*FIT_OUTPUT_FLAGS) if r["flag"] not in ("-ngl", "--gpu-layers",
                                                                                         "--n-gpu-layers")])
        ed.remove_rows([r for r in ed.find_rows("-ot") if "blk\\." in r["value"]])  # an earlier fit's
        ed.set_value("-ngl", res["ngl"])
        if res["ot"]:
            ngl = ed.find_rows("-ngl")
            at = ed.rows.index(ngl[0]) + 1 if ngl else len(ed.rows)
            ed.rows.insert(at, {"flag": "-ot", "raw": [], "shown": "\0", "value": ",".join(res["ot"]), "on": True})
        ed.render()

    # ---- text view helpers ----

    def tidy(self) -> None:
        """Lay a pasted or edited command out one flag per line again (a script stays as written)."""
        if is_script(self.cmd.get("1.0", "end-1c")):
            self.describe()
            return
        c = self.text_command()
        if c:
            self.cmd.delete("1.0", "end")
            self.cmd.insert("1.0", format_command(c))
        self.describe()

    def highlight(self) -> None:
        t = self.cmd
        for tag in CMD_COLORS:
            t.tag_remove(tag, "1.0", "end")
        first = True
        for n, line in enumerate(t.get("1.0", "end-1c").split("\n"), start=1):
            if line.lstrip().startswith("#"):
                t.tag_add("comment", f"{n}.0", f"{n}.end")
                continue
            for m in CMD_TOKEN.finditer(line):
                tok, a, b = m.group(0), f"{n}.{m.start()}", f"{n}.{m.end()}"
                if tok in ("&", "`"):
                    t.tag_add("tick", a, b)
                elif first:
                    t.tag_add("program", a, b)
                    first = False
                elif is_flag(tok):
                    t.tag_add("flag", a, b)
                elif tok.startswith("$"):
                    t.tag_add("var", a, b)
                elif tok.startswith('"') or "\\" in tok:
                    t.tag_add("string", a, b)

    def describe(self) -> None:
        if self.mode == "text":
            self.highlight()
            self.update_switch()
        c = self.command()
        if c:
            kind = "PowerShell script · " if is_script(c) else ""
            url = launcher_url(c)
            moved = (f" · note: this serves {port_of(url)}, not {port_of(self.port)}, so it will be listed under "
                     f"{port_of(url)}") if self.port and url != self.port else ""
            self.info.config(text=f"{kind}Will serve {url} · model {launcher_name(c)}{moved}", fg=DIM)
        elif self.port:
            self.info.config(text=f"Paste the command line or script that starts the server on {port_of(self.port)} "
                                  f"(--port {port_of(self.port).lstrip(':')}).", fg=DIM)

    # ---- saving ----

    def option_problems(self, c: str) -> list[str]:
        """The engine's own check of the options: unknown ones and values they don't take."""
        if self.mode == "settings":
            return self.editor.problems() if self.editor.catalog else []
        parts = split_launch(c)
        eng = engine_for(self.resolve(parts["program"], parts)) if parts else None
        cat = eng.catalog(self.resolve(parts["program"], parts)) if eng else None
        if not cat:
            return []
        self.parts = parts
        out = []
        for g in parts["groups"]:
            value = self.expand_value(" ".join(unquote(t) for t in g[1:]))
            if cat.find(g[0]) and "$" in value:
                continue  # a variable set by code: its value isn't known until the script runs
            msg = cat.check(g[0], unquote(value), eng.label)
            if msg:
                out.append(msg)
        return out

    def problem(self, c: str) -> str:
        """Why a command can't run as a launcher, or ""."""
        if not c:
            return "Enter the command line."
        if is_script(c):
            errors = ps_syntax_errors(c)
            if errors:
                return "PowerShell can't run this script: " + "; ".join(errors[:2])
            program = script_program(c)
            if not program:
                return "The script doesn't start a server: run it with & (for example & $LlamaServer ...)."
        else:
            program = split_command(c)[0].strip('"')
            bad = strata_bad_flags(c) if STRATA_CONTROL.search(c) else []
            if bad:
                return (f"Strata's server doesn't take {' '.join(bad)} (they're options of the strata launch command). "
                        "Leave them out, and set engine options in the Strata profile.")
        if os.path.isabs(program) and not os.path.isfile(program):
            return f"Program not found: {program}"
        missing = missing_files(c, self.cwd.get().strip() or None)
        if missing:
            return f"File not found: {missing[0]}"
        bad = self.option_problems(c)
        if bad:
            more = f" (and {len(bad) - 1} more, marked red)" if len(bad) > 1 else ""
            return bad[0] + more
        return ""

    def save(self) -> None:
        c = self.command()
        why = self.problem(c)
        if why:
            self.info.config(text=f"✗ {why}", fg=RED)
            return
        lch = {**(self.original or {}), "name": self.name.get().strip() or launcher_name(c), "command": c,
               "cwd": self.cwd.get().strip()}
        self.parent.put_launcher(self.original, lch, self.short.get().strip())
        self.win.destroy()


class StrataDialog:
    """Edit a Strata launcher's launch profile (%LOCALAPPDATA%\\Strata\\launch\\<name>.json) itself: its port and the
    engine settings, as a form of the Strata engine's real options. Strata keeps options changed by hand as the
    person's own (user_args), so its setup won't undo them."""

    def __init__(self, parent: "ServersDialog", launcher: dict):
        self.parent = parent
        self.original = launcher
        self.path = strata_profile(launcher)
        self.prof = read_profile(self.path)
        self.win = w = new_window(parent.m, f"Strata profile {os.path.basename(self.path)}")
        self.name, self.short = name_fields(w, launcher)

        head = tk.Frame(w, bg=BG)
        head.grid(row=2, column=0, columnspan=2, sticky="we")
        tk.Label(head, text="Strata launch profile", bg=BG, fg=DIM, font=FONT_SMALL).pack(side="left")
        link = tk.Label(head, text="Open the file", bg=BG, fg=DIM, font=FONT_SMALL, cursor="hand2")
        link.pack(side="right")
        link.bind("<Button-1>", lambda _e: os.startfile(self.path))
        tk.Label(w, text=self.path, bg=BG, fg=FG, font=FONT_SMALL, anchor="w", justify="left", wraplength=720).grid(
            row=3, column=0, columnspan=2, sticky="we", pady=(2, 8))

        pf = tk.Frame(w, bg=BG)
        pf.grid(row=4, column=0, columnspan=2, sticky="we", pady=(0, 8))
        tk.Label(pf, text="Port", bg=BG, fg=DIM, font=FONT_SMALL).pack(side="left")
        self.port = tk.StringVar(value=str(self.prof.get("port") or port_of(launcher_url(launcher["command"])).lstrip(":")))
        e = styled_entry(pf, self.port)
        e.config(width=8)
        e.pack(side="left", padx=(8, 0), ipady=3)
        model = self.prof.get("model_name") or ""
        tk.Label(pf, text=f"model {model}" if model else "", bg=BG, fg=DIM, font=FONT_SMALL).pack(side="left", padx=(16, 0))

        tk.Label(w, text="Engine settings (the profile's \"args\")", bg=BG, fg=DIM,
                 font=FONT_SMALL).grid(row=5, column=0, columnspan=2, sticky="w")
        self.editor = ParamEditor(w, "Strata engine", width=720)
        self.editor.grid(row=6, column=0, columnspan=2, sticky="we", pady=(2, 8))
        self.editor.set_groups(arg_groups([str(a) for a in self.prof.get("args") or []]), raw=False)
        self.engine_exe = strata_engine_exe(STRATA_DIR, str(self.prof.get("exe") or ""))
        if self.engine_exe:
            self.editor.count.config(text="reading the Strata engine's settings…", fg=DIM)
            load_catalog_async(parent.m, StrataEngine(), self.engine_exe,
                               lambda cat, err: self.editor.set_catalog(cat, err) if window_alive(self.win) else None)
        else:
            self.editor.set_catalog(None, "Strata's engine wasn't found, so the settings can't be checked")

        text = ("Save writes the profile now (a copy of the old one is kept in "
                f"{os.path.join(CONFIG_DIR, 'strata-backups')}). Strata reads it when its server starts: "
                "use Restart, not Unload/Load.")
        self.bad = strata_bad_flags(launcher["command"])
        if self.bad:
            text = (f"⚠ This launcher's command line has options Strata's server doesn't take, so it can't start: "
                    f"{' '.join(self.bad)}. They're options of the strata launch command; Save removes them. "
                    "Engine settings go in the list above; drafting (MTP) is set in Strata itself.\n\n" + text)
        self.info = tk.Label(w, text=text, bg=BG, fg=YELLOW if self.bad else DIM, font=FONT_SMALL, anchor="w",
                             justify="left", wraplength=720)
        self.info.grid(row=7, column=0, columnspan=2, sticky="we", pady=(0, 10))
        btns = tk.Frame(w, bg=BG)
        btns.grid(row=8, column=0, columnspan=2, sticky="we")
        styled_button(btns, "Strata's values for this PC", self.fit).pack(side="left")
        styled_button(btns, "Save", self.save, primary=True).pack(side="right")
        styled_button(btns, "Cancel", w.destroy).pack(side="right", padx=(0, 6))
        w.bind("<Escape>", lambda _e: w.destroy())
        w.bind("<Control-z>", self.undo)
        show_window(w, e)

    def undo(self, _e=None):
        if not isinstance(self.win.focus_get(), (tk.Entry, ttk.Combobox)) and self.editor.undo():
            self.info.config(text="Undone.", fg=DIM)
            return "break"
        return None

    def fit(self) -> None:
        """Strata's own hardware values for this model (what its setup chose for this PC, and its tuner checked)
        written into the settings; other settings stay as they are."""
        ref = strata_reference(self.prof)
        hw = strata_hw_values(ref[1]) if ref else {}
        if not hw:
            self.info.config(text="✗ Strata hasn't set this model up on this PC, so it has no values to use.", fg=RED)
            return
        ed = self.editor
        ed.snapshot()
        changes = []
        for flag, values in hw.items():
            value = " ".join(values)
            old = ed.set_value(flag, value)
            if old is None:
                changes.append(f"{flag} {value} (added)")
            elif old.strip() != value:
                changes.append(f"{flag} {old.strip()} → {value}")
        if not changes:
            ed.history.pop()
            self.info.config(text="✓ These settings already match Strata's values for this PC. "
                                  + strata_tune_note(ref[0]), fg=GREEN)
            return
        ed.render()
        self.info.config(text="✓ Set to Strata's values for this PC: " + "; ".join(changes) + ". "
                              + strata_tune_note(ref[0]) + " Press Save to keep them; Ctrl+Z undoes it.", fg=GREEN)

    def problem(self, args: list[str], port: str) -> str:
        if not port.isdigit() or not 0 < int(port) < 65536:
            return "Enter a port number, for example 8080."
        if not args:
            return "Add the engine settings."
        bad = self.editor.problems()
        if bad:
            more = f" (and {len(bad) - 1} more, marked red)" if len(bad) > 1 else ""
            return bad[0] + more
        for a in args:
            if re.match(r"^[A-Za-z]:\\", a) and not os.path.exists(a):
                return f"File not found: {a}"
        taken = [lch for lch in self.parent.launchers if lch is not self.original
                 and strata_profile(lch).lower() == self.path.lower()]
        if taken and str(self.prof.get("port")) != port:
            return f"“{taken[0].get('name')}” starts this profile too; change the port there as well, or Duplicate first."
        return ""

    def save(self) -> None:
        args = [t for g in self.editor.groups() for t in g]
        port = self.port.get().strip()
        why = self.problem(args, port)
        if why:
            self.info.config(text=f"✗ {why}", fg=RED)
            return
        try:
            prof = read_profile(self.path)  # again: Strata may have written it since this window opened
            changed = [str(a) for a in prof.get("args") or []] != args or str(prof.get("port")) != port
            if changed:
                prof["args"], prof["port"] = args, int(port)
                write_profile(self.path, prof)
        except (OSError, ValueError) as e:
            self.info.config(text=f"✗ Couldn't save the profile: {e}", fg=RED)
            return
        command = re.sub(r"--port\s+\d+", f"--port {port}", without_flags(self.original["command"], self.bad))
        lch = {**self.original, "name": self.name.get().strip() or self.original.get("name"), "command": command}
        if changed:
            log.info("saved Strata profile %s", self.path)
        note = (f"✓ Saved {os.path.basename(self.path)}; Strata uses it from the next start." if changed
                else "✓ Launcher saved here. Press Save to apply.")
        self.parent.put_launcher(self.original, lch, self.short.get().strip(), note=note)
        self.win.destroy()


def arg_groups(args: list[str]) -> list[list[str]]:
    """A Strata profile's args as [option, values...] groups."""
    groups: list[list[str]] = []
    for a in args:
        if a.startswith("--") or not groups:
            groups.append([a])
        else:
            groups[-1].append(a)
    return groups


class ServersDialog:
    """Each server port with the launchers that start it, in one list. Doesn't block the bar."""

    def __init__(self, meter: "Meter"):
        self.m = meter
        self.urls: list[str] = list(meter.cfg["servers"])
        self.launchers: list[dict] = [dict(lch) for lch in meter.cfg["launchers"]]
        self.labels: dict[str, str] = {}
        self.items: dict[str, object] = {}  # tree item -> its port's url (str) or a launcher (dict)
        self.restart_for: tuple[str, dict] | None = None  # (url, launcher) the Restart button would restart
        self.win = w = new_window(meter, "servers & launchers")
        w.columnconfigure(0, weight=1)

        tk.Label(w, text="Servers and launchers", bg=BG, fg=FG, font=FONT).grid(row=0, column=0, sticky="w")
        tk.Label(w, text="Each port, with the launchers that start it. The bar shows the one marked ★; "
                         "to run another, mark it ★ (Use for Start), then ▶ or ↻ on the bar.",
                 bg=BG, fg=DIM, font=FONT_SMALL, justify="left").grid(row=1, column=0, sticky="w")

        style = ttk.Style(w)
        style.theme_use("clam")
        style.configure("QT.Treeview", background=BAR_BG, fieldbackground=BAR_BG, foreground=FG, borderwidth=0,
                        rowheight=26, font=FONT_DIM)
        style.map("QT.Treeview", background=[("selected", SEP)], foreground=[("selected", FG)])
        style.layout("QT.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("QT.Treeview.Heading", background=BG, foreground=DIM, borderwidth=0, relief="flat",
                        font=FONT_SMALL, padding=(6, 4))
        style.map("QT.Treeview.Heading", background=[("active", BG)])
        box = tk.Frame(w, bg=SEP, padx=1, pady=1)
        box.grid(row=2, column=0, sticky="we", pady=(10, 8))
        self.tree = t = ttk.Treeview(box, style="QT.Treeview", columns=("short", "type", "status"),
                                     show="tree headings", height=10, selectmode="browse")
        for col, title, width in (("#0", "Port / launcher", 330), ("short", "Short name", 140),
                                  ("type", "Type", 80), ("status", "", 190)):
            t.heading(col, text=title, anchor="w")
            t.column(col, width=width, minwidth=60, stretch=col == "status", anchor="w")
        t.tag_configure("port", font=FONT)
        t.tag_configure("dim", foreground=DIM)
        t.tag_configure("bad", foreground=RED)
        ys = tk.Scrollbar(box, orient="vertical", command=t.yview)
        t.config(yscrollcommand=ys.set)
        t.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        t.bind("<Double-1>", lambda _e: self.edit() if self.selected_launcher() else None)
        t.bind("<Delete>", lambda _e: self.remove())

        r = tk.Frame(w, bg=BG)
        r.grid(row=3, column=0, sticky="we")
        styled_button(r, "Add launcher…", self.add_launcher, primary=True).pack(side="left")
        for text, cmd in (("Edit…", self.edit), ("Duplicate", self.duplicate), ("★ Use for Start", self.make_default),
                          ("Copy from running server", self.copy_running)):
            styled_button(r, text, cmd).pack(side="left", padx=(6, 0))
        styled_button(r, "Remove", self.remove).pack(side="right")

        tk.Frame(w, bg=SEP, height=1).grid(row=4, column=0, sticky="we", pady=(14, 10))
        r2 = tk.Frame(w, bg=BG)
        r2.grid(row=5, column=0, sticky="we")
        tk.Label(r2, text="Server URL", bg=BG, fg=DIM, font=FONT_SMALL).pack(side="left")
        self.var = tk.StringVar()
        e = styled_entry(r2, self.var)
        e.pack(side="left", padx=(8, 0), fill="x", expand=True, ipady=3)
        e.bind("<Return>", lambda _e: self.add_server())
        styled_button(r2, "Add", self.add_server).pack(side="left", padx=(6, 0))
        styled_button(r2, "Test", self.test).pack(side="left", padx=(6, 0))
        styled_button(r2, "Auto-find", self.auto_find).pack(side="left", padx=(6, 0))

        sf = tk.Frame(w, bg=BG)
        sf.grid(row=6, column=0, sticky="we", pady=(12, 10))
        self.status = tk.Label(sf, text="", bg=BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left", wraplength=620)
        self.status.pack(side="left", fill="x", expand=True)
        self.restart_btn = styled_button(sf, "Restart now", self.restart_now, primary=True)

        bottom = tk.Frame(w, bg=BG)
        bottom.grid(row=7, column=0, sticky="we")
        self.auto_var = tk.BooleanVar(value=bool(meter.cfg["auto_find"]))
        tk.Checkbutton(
            bottom, text="Find running servers automatically", variable=self.auto_var, bg=BG, fg=DIM,
            selectcolor=BAR_BG, activebackground=BG, activeforeground=FG, font=FONT_SMALL,
        ).pack(side="left")
        styled_button(bottom, "Save", self.save, primary=True).pack(side="right")
        styled_button(bottom, "Cancel", w.destroy).pack(side="right", padx=(0, 6))
        w.bind("<Escape>", lambda _e: w.destroy())

        for p in meter.pollers.values():
            s = p.snapshot()
            if s["up"]:
                self.labels[s["url"]] = f"running · ctx {fmt_ctx(s['ctx'])}"
        self.render()
        show_window(w)

    def alive(self) -> bool:
        return window_alive(self.win)

    def ports(self) -> list[str]:
        """Every port to list: pinned, with a launcher, or found running; in port order."""
        urls = self.urls + [launcher_url(lch["command"]) for lch in self.launchers]
        urls += [u for u in self.m.found if self.labels.get(u)]
        urls = list(dict.fromkeys(urls))
        num = lambda u: int(port_of(u).lstrip(":")) if port_of(u).lstrip(":").isdigit() else 0  # noqa: E731
        return sorted(urls, key=lambda u: (num(u), u))

    def render(self, select: object = None) -> None:
        t = self.tree
        keep = self.selected() if select is None else select
        t.delete(*t.get_children())
        self.items.clear()
        for url in self.ports():
            lchs = [lch for lch in self.launchers if launcher_url(lch["command"]) == url]
            status = self.labels.get(url, "offline") + ("" if url in self.urls or lchs else " · found")
            port = t.insert("", "end", text=f"{port_of(url)}    {url.split('://')[-1].rsplit(':', 1)[0]}",
                            values=("", "", status), open=True, tags=("port",))
            self.items[port] = url
            pref = preferred_launcher(self.launchers, url)
            for lch in lchs:
                kind = "Strata" if is_strata_launcher(lch) else "Script" if is_script(lch["command"]) else "Command"
                tags = ()
                why = launcher_problem(lch)
                if why:
                    info, tags = why, ("bad",)
                elif lch is pref:
                    info = "▶ / ↻ run this"
                else:
                    info, tags = "★ it to run it", ("dim",)
                name = lch.get("name") or launcher_name(lch["command"])
                item = t.insert(port, "end", text=f"{'★' if lch is pref else '  '}  {name}",
                                values=(lch.get("short") or "", kind, info), tags=tags)
                self.items[item] = lch
            if not lchs:
                item = t.insert(port, "end", text="     no launcher yet",
                                values=("", "", "Add launcher… or Copy from running server"), tags=("dim",))
                self.items[item] = url
        if not self.items:
            self.say("Nothing yet: start your server once and press Auto-find, or Add launcher… with its command.")
        for item, obj in self.items.items():
            if keep is not None and (obj is keep or (isinstance(keep, str) and obj == keep and t.parent(item) == "")):
                t.selection_set(item)
                t.see(item)
                break

    def say(self, text: str) -> None:
        if self.alive():
            self.restart_btn.pack_forget()
            self.restart_for = None
            color = GREEN if text.startswith("✓") else RED if text.startswith("✗") else DIM
            self.status.config(text=text, fg=color)

    def selected(self) -> object:
        sel = self.tree.selection()
        return self.items.get(sel[0]) if sel else None

    def selected_url(self) -> str | None:
        obj = self.selected()
        return launcher_url(obj["command"]) if isinstance(obj, dict) else obj

    def selected_launcher(self) -> dict | None:
        obj = self.selected()
        return obj if isinstance(obj, dict) else None

    # ports ---------------------------------------------------------------
    def add_server(self) -> None:
        url = normalize_url(self.var.get())
        if not url:
            self.say("✗ Type a URL, e.g. http://127.0.0.1:8082")
            return
        if url not in self.urls:
            self.urls.append(url)
        self.var.set("")
        self.render(select=url)
        self.test(url)

    def test(self, url: str | None = None) -> None:
        url = url or self.selected_url()
        if not url:
            self.say("Select a port first.")
            return
        self.say(f"Checking {url}…")

        def work():
            verdict = check_server(url)

            def done():
                if self.alive():
                    self.labels[url] = ("running · " + verdict[2:]) if verdict.startswith("✓") else "offline"
                    self.render()
                    self.say(f"{verdict}  ({url})")

            self.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def auto_find(self) -> None:
        self.say("Looking for servers on this computer…")

        def work():
            found = find_servers()

            def done():
                if not self.alive():
                    return
                self.m.add_found(found)
                if not found:
                    self.say("✗ No server is running. Is it started (llama-server needs /slots enabled)?")
                    return
                for r in found:
                    self.labels[r["url"]] = f"running · ctx {fmt_ctx(r['ctx'])}"
                self.render()
                names = ", ".join(f"{port_of(r['url'])} {r['name']}".strip() for r in found)
                self.say(f"✓ Found {len(found)}: {names}")

            self.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    # launchers -----------------------------------------------------------
    def add_launcher(self) -> None:
        LauncherDialog(self, None, port=self.selected_url())

    def copy_running(self) -> None:
        url = self.selected_url()
        candidates = [url] if url else [u for u in self.ports() if self.labels.get(u, "offline") != "offline"]
        local = [u for u in candidates if is_local(u)]
        if not local:
            self.say("✗ Start the server the way you normally do, then select its port and try again.")
            return
        url = local[0]
        self.say(f"Reading the command line of the server on {port_of(url)}…")

        def work():
            pid = pid_for(url)
            cmd = process_command_line(pid) if pid else ""

            def done():
                if not self.alive():
                    return
                if not cmd:
                    self.say(f"✗ Nothing is running on {port_of(url)}, or its command line couldn't be read.")
                    return
                LauncherDialog(self, {"name": launcher_name(cmd), "command": cmd, "cwd": ""}, port=url)
                self.say(f"✓ Copied from the server on {port_of(url)}. Check it and press Save.")

            self.m.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def open_editor(self, lch: dict) -> None:
        """A Strata launcher edits its launch profile; any other launcher its command line or script."""
        if strata_profile(lch) and os.path.isfile(strata_profile(lch)):
            try:
                StrataDialog(self, lch)
                return
            except (OSError, ValueError) as e:
                self.say(f"✗ Couldn't read {strata_profile(lch)}: {e}. Showing the command instead.")
        LauncherDialog(self, lch)

    def edit(self) -> None:
        lch = self.selected_launcher()
        if lch:
            self.open_editor(lch)
        else:
            self.say("Select a launcher (the lines under a port) first.")

    def unique_name(self, name: str, url: str, skip: dict | None = None) -> str:
        """Launcher names must differ per port: the bar's rows and the start logs are named after them."""
        taken = {lch.get("name") for lch in self.launchers
                 if lch is not skip and launcher_url(lch["command"]) == url}
        if name not in taken:
            return name
        base = re.sub(r" \(\d+\)$", "", name)
        n = 2
        while f"{base} ({n})" in taken:
            n += 1
        return f"{base} ({n})"

    def duplicate(self) -> None:
        lch = self.selected_launcher()
        if not lch:
            self.say("Select a launcher to copy first.")
            return
        url = launcher_url(lch["command"])
        copy = {k: v for k, v in lch.items() if k not in ("default", "short")}  # its own name on the bar
        copy["name"] = self.unique_name(lch.get("name") or launcher_name(lch["command"]), url)
        src = strata_profile(lch)
        if src:  # a Strata launcher: copy its launch profile too, so the copy's settings are its own
            try:
                prof = read_profile(src)
                folder = os.path.join(CONFIG_DIR, "strata")
                os.makedirs(folder, exist_ok=True)
                dst = os.path.join(folder, f"{safe_name(copy['name'])}.json")
                prof["log"] = dst[:-5] + ".engine.log"
                write_profile(dst, prof)
            except (OSError, ValueError) as e:
                self.say(f"✗ Couldn't copy the Strata profile {src}: {e}")
                return
            copy["command"] = lch["command"].replace(f'"{src}"', f'"{dst}"')
        self.launchers.insert(self.launchers.index(lch) + 1, copy)
        self.render(select=copy)
        self.say(f"✓ Copied as “{copy['name']}”. Edit it to try different settings, and ★ it to put it on the bar.")
        self.open_editor(copy)

    def make_default(self) -> None:
        lch = self.selected_launcher()
        if not lch:
            self.say("Select the launcher ▶ Start should run.")
            return
        url = launcher_url(lch["command"])
        if not can_run(lch):
            self.say("✗ That launcher can't run (a file it needs is missing). Fix it with Edit… first.")
            return
        for other in self.launchers:
            if launcher_url(other["command"]) == url:
                other.pop("default", None)
        lch["default"] = True
        self.render(select=lch)
        self.say(f"✓ ▶ Start on {port_of(url)} now runs “{lch.get('name')}”. Press Save to apply.")

    def remove(self) -> None:
        obj = self.selected()
        if obj is None:
            self.say("Select a port or launcher first.")
        elif isinstance(obj, dict):
            self.launchers.remove(obj)
            self.render(select=launcher_url(obj["command"]))
            self.say(f"Removed “{obj.get('name')}”. Press Cancel to keep it.")
        else:
            own = [lch for lch in self.launchers if launcher_url(lch["command"]) == obj]
            if obj not in self.urls and not own:
                self.say("That server was found running; it leaves the list when it stops.")
                return
            if obj in self.urls:
                self.urls.remove(obj)
            for lch in own:
                self.launchers.remove(lch)
            self.render()
            extra = f" and its {len(own)} launcher{'s' if len(own) != 1 else ''}" if own else ""
            self.say(f"Removed {port_of(obj)}{extra}. Press Cancel to undo. "
                     f"(A server that's running is still found while it runs.)")

    def put_launcher(self, original: dict | None, lch: dict, short: str | None = None, note: str = "") -> None:
        url = launcher_url(lch["command"])
        if lch.get("default"):
            if original is None or launcher_url(original["command"]) != url:
                lch.pop("default")  # it moved to another port: don't take over that port's ▶ Start
        lch["name"] = self.unique_name(lch["name"], url, skip=original)
        if original is not None and any(x is original for x in self.launchers):
            self.launchers[[i for i, x in enumerate(self.launchers) if x is original][0]] = lch
        else:
            self.launchers.append(lch)
        if short is not None:
            if short and short != lch["name"]:
                lch["short"] = short
            else:
                lch.pop("short", None)
        if not self.alive():
            return
        self.render(select=lch)
        message = note or "✓ Launcher saved here. Press Save to apply."
        # the edited launcher's server is running: its new settings apply only once it starts again
        old_url = launcher_url(original["command"]) if original else url
        p = self.m.pollers.get(old_url)
        snap = p.snapshot() if p else None
        run = self.m.running_launcher(old_url, snap) if snap and snap["up"] and is_local(old_url) and original else None
        if run and run.get("name") == original.get("name"):
            self.say(f"{message} The server on {port_of(old_url)} is still running "
                     "the old settings until it restarts.")
            self.restart_for = (old_url, lch)
            self.restart_btn.pack(side="right", padx=(8, 0))
        else:
            self.say(message)

    def restart_now(self) -> None:
        if self.restart_for:
            url, lch = self.restart_for
            self.m.launchers.restart(url, current_strata_paths(lch))
            self.say(f"Restarting the server on {port_of(url)} with the new settings…")

    def save(self) -> None:
        self.m.cfg["auto_find"] = self.auto_var.get()
        self.m.cfg["launchers"] = self.launchers
        self.m.set_servers(self.urls)
        self.win.destroy()


# --------------------------------------------------------------------------- bar rows

# --------------------------------------------------------------------------- stats window

CARD_BG = "#17181b"
BLUE = "#5aa9e6"
FONT_BIG = ("Segoe UI Semibold", 22)
FONT_MID = ("Segoe UI Semibold", 12)
FINISH_WORDS = {"stop": ("Done", DIM), "length": ("Max tokens", YELLOW), "cancel": ("Cancelled", DIM),
                "disconnect": ("Disconnected", DIM), "error": ("Error", RED), "tool_calls": ("Tool call", DIM),
                "timeout": ("Timed out", RED)}


def blend(color: str, into: str = CARD_BG, amount: float = 0.25) -> str:
    """A color mixed into the card's background (Tk has no transparency): the shade under a sparkline."""
    a, b = int(color[1:], 16), int(into[1:], 16)
    mix = [round(((a >> s) & 255) * amount + ((b >> s) & 255) * (1 - amount)) for s in (16, 8, 0)]
    return "#%02x%02x%02x" % tuple(mix)


def num(v, digits: int = 0) -> str:
    """A number with thousands separators, or a dash."""
    if not isinstance(v, (int, float)):
        return "—"
    return f"{v:,.{digits}f}"


class Spark:
    """A minute of one reading as a small line chart."""

    def __init__(self, parent, color: str, height: int = 38):
        self.c = tk.Canvas(parent, width=1, height=height, bg=CARD_BG, highlightthickness=0)
        self.color, self.h = color, height
        self.last = (None, None)
        self.c.bind("<Configure>", lambda _e: self.draw(*self.last))

    def draw(self, values, top: float | None = None) -> None:
        self.last = (values, top)
        self.w = max(self.c.winfo_width(), 20)
        self.c.delete("all")
        pts = [v for v in (values or []) if isinstance(v, (int, float))]
        if len(pts) < 2:
            return
        top = top or max(max(pts), 1e-9)
        step = self.w / (len(pts) - 1)
        xy = []
        for i, v in enumerate(pts):
            xy += [i * step, self.h - 2 - (self.h - 4) * min(max(v / top, 0), 1)]
        self.c.create_polygon(0, self.h, *xy, self.w, self.h, fill=blend(self.color), outline="")
        self.c.create_line(*xy, fill=self.color, width=1.5)


class StatsWindow:
    """A server's monitor: what it's doing, speed, hardware, context, and its recent requests.
    Strata servers report all of it (/metrics); for llama-server it shows what /slots tells, and the hardware
    from a Strata server if one is running (Strata's readings are for the whole computer)."""

    CARDS = [("speed", "Speed", GREEN), ("gpu", "GPU load", GREEN), ("vram", "VRAM", GREEN), ("temp", "GPU temp", YELLOW),
             ("power", "Power", GREEN), ("pcie", "PCIe", BLUE), ("cpu", "CPU", GREEN), ("disk", "Disk read", BLUE)]
    STATES = [("idle", "Idle", DIM), ("reading", "Reading", BLUE), ("generating", "Generating", GREEN),
              ("queued", "Queued", YELLOW), ("unloaded", "Unloaded", DIM), ("offline", "Offline", RED)]

    def __init__(self, meter: "Meter", url: str):
        self.m, self.url = meter, url
        self.all_requests: list | None = None  # "Show all": every request Strata keeps, fetched now and then
        self._fetching = False
        self._fetched_at = 0.0
        self.win = w = new_window(meter, f"stats {port_of(url)}")
        w.resizable(True, True)
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.bind("<Escape>", lambda _e: self.close())

        # what it's doing
        head = tk.Frame(w, bg=CARD_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=SEP)
        head.grid(row=0, column=0, columnspan=4, sticky="we")
        head.columnconfigure(1, weight=1)
        self.title = tk.Label(head, text="", bg=CARD_BG, fg=FG, font=FONT_MID)
        self.title.grid(row=0, column=0, sticky="w")
        pills = tk.Frame(head, bg=CARD_BG)
        pills.grid(row=0, column=1, sticky="w", padx=(14, 0))
        self.pills = {}
        for key, text, color in self.STATES:
            lab = tk.Label(pills, text=f"● {text}", bg=CARD_BG, fg=SEP, font=FONT_SMALL, padx=8, pady=1)
            lab.pack(side="left", padx=(0, 4))
            self.pills[key] = (lab, color)
        self.phase = tk.Label(head, text="", bg=CARD_BG, fg=FG, font=FONT_DIM)
        self.phase.grid(row=1, column=0, sticky="w", pady=(8, 2))
        self.phase_right = tk.Label(head, text="", bg=CARD_BG, fg=DIM, font=FONT_DIM)
        self.phase_right.grid(row=1, column=1, columnspan=2, sticky="e", pady=(8, 2))
        self.progress = tk.Canvas(head, width=1, height=6, bg=CARD_BG, highlightthickness=0)
        self.progress.grid(row=2, column=0, columnspan=3, sticky="we")

        # the eight cards
        self.cards = {}
        for i, (key, title, color) in enumerate(self.CARDS):
            f = tk.Frame(w, bg=CARD_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=SEP)
            f.grid(row=1 + i // 4, column=i % 4, sticky="nsew", padx=(0 if i % 4 == 0 else 8, 0), pady=(8, 0))
            tk.Label(f, text=title, bg=CARD_BG, fg=DIM, font=FONT_SMALL).grid(row=0, column=0, columnspan=2, sticky="w")
            big = tk.Frame(f, bg=CARD_BG)
            big.grid(row=1, column=0, columnspan=2, sticky="we")
            value = tk.Label(big, text="—", bg=CARD_BG, fg=FG, font=FONT_BIG)
            value.pack(side="left")
            unit = tk.Label(big, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL)
            unit.pack(side="left", anchor="s", pady=(0, 7), padx=(2, 0))
            value2 = tk.Label(big, text="", bg=CARD_BG, fg=FG, font=FONT_BIG)
            unit2 = tk.Label(big, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL)
            if key == "speed":  # decode now and the prompt reading speed, side by side
                unit2.pack(side="right", anchor="s", pady=(0, 7), padx=(2, 0))
                value2.pack(side="right")
            sub = tk.Label(f, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL, anchor="w")
            sub.grid(row=2, column=0, sticky="w")
            sub2 = tk.Label(f, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL, anchor="e")
            sub2.grid(row=2, column=1, sticky="e")
            f.columnconfigure(0, weight=1)
            spark = Spark(f, color)
            spark.c.grid(row=3, column=0, columnspan=2, sticky="we", pady=(8, 0))
            self.cards[key] = {"value": value, "unit": unit, "value2": value2, "unit2": unit2, "sub": sub, "sub2": sub2,
                               "spark": spark}
        for col in range(4):
            w.columnconfigure(col, weight=1, uniform="card")

        # context and memory
        left = tk.Frame(w, bg=CARD_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=SEP)
        left.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        tk.Label(left, text="Context fill", bg=CARD_BG, fg=FG, font=FONT_MID).pack(anchor="w")
        self.gauge = tk.Canvas(left, width=170, height=145, bg=CARD_BG, highlightthickness=0)
        self.gauge.pack(pady=(6, 4))
        self.meters = {}
        for key, title, color in (("experts", "Experts in VRAM", GREEN), ("ram", "System RAM", GREEN),
                                  ("drafts", "Drafts accepted", BLUE), ("gputemp", "GPU temperature", YELLOW)):
            row = tk.Frame(left, bg=CARD_BG)
            row.pack(fill="x", pady=(6, 0))
            tk.Label(row, text=title, bg=CARD_BG, fg=FG, font=FONT_SMALL).pack(side="left")
            val = tk.Label(row, text="—", bg=CARD_BG, fg=DIM, font=FONT_SMALL)
            val.pack(side="right")
            bar = tk.Canvas(left, width=1, height=6, bg=CARD_BG, highlightthickness=0)
            bar.pack(fill="x", pady=(3, 0))
            self.meters[key] = (val, bar, color)

        # recent requests
        right = tk.Frame(w, bg=CARD_BG, padx=14, pady=10, highlightthickness=1, highlightbackground=SEP)
        right.grid(row=3, column=1, columnspan=3, sticky="nsew", padx=(8, 0), pady=(8, 0))
        top = tk.Frame(right, bg=CARD_BG)
        top.pack(fill="x")
        tk.Label(top, text="Recent requests", bg=CARD_BG, fg=FG, font=FONT_MID).pack(side="left")
        self.show_all = styled_button(top, "Show all", self.toggle_all)
        self.show_all.config(font=FONT_SMALL, padx=10)
        self.show_all.pack(side="right")
        self.totals = tk.Label(right, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL, anchor="w")
        self.totals.pack(fill="x", pady=(2, 6))
        style = ttk.Style(w)
        style.theme_use("clam")
        style.configure("QTS.Treeview", background=CARD_BG, fieldbackground=CARD_BG, foreground=FG, borderwidth=0,
                        rowheight=24, font=FONT_SMALL)
        style.map("QTS.Treeview", background=[("selected", SEP)], foreground=[("selected", FG)])
        style.layout("QTS.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("QTS.Treeview.Heading", background=CARD_BG, foreground=DIM, borderwidth=0, relief="flat",
                        font=FONT_SMALL)
        style.map("QTS.Treeview.Heading", background=[("active", CARD_BG)])
        cols = [("time", "Time", 86, "w"), ("status", "Status", 92, "w"), ("prompt", "Prompt", 74, "e"),
                ("reused", "Reused", 74, "e"), ("output", "Output", 62, "e"), ("tps", "Tok/s", 58, "e"),
                ("hit", "VRAM hit rate", 140, "e"), ("dur", "Duration", 70, "e")]
        box = tk.Frame(right, bg=CARD_BG)
        box.pack(fill="both", expand=True)
        self.table = t = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", height=9, style="QTS.Treeview",
                                      selectmode="none")
        for key, text, width, anchor in cols:
            t.heading(key, text=text, anchor=anchor)
            t.column(key, width=width, minwidth=40, stretch=key == "hit", anchor=anchor)
        for word, color in {"warn": YELLOW, "bad": RED}.items():
            t.tag_configure(word, foreground=color)
        style.configure("QTS.Vertical.TScrollbar", background=SEP, troughcolor=CARD_BG, bordercolor=CARD_BG,
                        arrowcolor=DIM, lightcolor=SEP, darkcolor=SEP, gripcount=0)
        style.map("QTS.Vertical.TScrollbar", background=[("active", DIM)])
        ys = ttk.Scrollbar(box, orient="vertical", command=t.yview, style="QTS.Vertical.TScrollbar")
        t.config(yscrollcommand=ys.set)
        t.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.note = tk.Label(right, text="", bg=CARD_BG, fg=DIM, font=FONT_SMALL, anchor="w", justify="left")
        self.note.pack(fill="x", pady=(4, 0))
        w.rowconfigure(3, weight=1)

        self._rows_shown: list = []
        self.refresh()
        show_window(w)

    # ------------------------------------------------------------------
    def alive(self) -> bool:
        return window_alive(self.win)

    def close(self) -> None:
        self.m._stats.pop(self.url, None)
        self.win.destroy()

    def toggle_all(self) -> None:
        if self.all_requests is None:
            self.all_requests = []
            self._fetched_at = 0.0
        else:
            self.all_requests = None
        self.refresh(reschedule=False)

    def _fetch_all(self) -> None:
        """Every request Strata keeps (the table's Show all), read off the bar's thread."""
        if self._fetching:
            return
        self._fetching = True

        def work():
            try:
                reqs = (fetch_json(f"{self.url}/metrics?requests=all", 6) or {}).get("requests") or []
            except Exception:  # noqa: BLE001
                reqs = None

            def done():
                self._fetching = False
                if reqs is not None and self.all_requests is not None:
                    self.all_requests = reqs

            self.m.commands.put(done)

        self._fetched_at = time.monotonic()
        threading.Thread(target=work, daemon=True).start()

    def hardware(self, metrics: dict | None) -> tuple[dict, dict, dict]:
        """This server's hardware readings, else those of any running Strata server (they're for the whole PC)."""
        if metrics and metrics.get("hardware"):
            return metrics["hardware"], metrics.get("hardware_static") or {}, metrics.get("history") or {}
        for p in self.m.pollers.values():
            other, _ = p.details()
            if other and other.get("hardware"):
                return other["hardware"], other.get("hardware_static") or {}, other.get("history") or {}
        return {}, {}, {}

    # ------------------------------------------------------------------
    def refresh(self, reschedule: bool = True) -> None:
        if not self.alive():
            return
        try:
            self._refresh()
        except Exception:  # noqa: BLE001 - keep the window updating
            log.exception("error updating the stats window")
        if reschedule:
            self.win.after(1000, self.refresh)

    def _refresh(self) -> None:
        p = self.m.pollers.get(self.url)
        s = p.snapshot() if p else None
        metrics, slots = p.details() if p else (None, None)
        strata = bool(s and s["kind"] == "strata" and metrics)
        live = (metrics or {}).get("live") or {}
        eng = (metrics or {}).get("engine") or {}
        hw, static, hist = self.hardware(metrics)
        name = self.m.display_name(self.url)
        self.title.config(text=f"{name}  ·  {port_of(self.url)}")

        # state
        if not s or not s["up"]:
            state = "offline"
        elif strata:
            state = live.get("state") or "idle"
            if state == "idle" and live.get("queued"):
                state = "queued"
        else:
            state = "generating" if s["busy"] else "idle"
        for key, (lab, color) in self.pills.items():
            on = key == state or (key == "queued" and live.get("queued"))
            lab.config(fg=color if on else SEP, bg=blend(color, CARD_BG, 0.18) if on else CARD_BG)

        frac, phase, right = 0.0, "", ""
        if state == "reading":
            read, total = live.get("prompt_read"), live.get("prompt_total") or live.get("prompt_tokens")
            phase = "Reading the prompt"
            if read is not None and total:
                frac = read / total
                right = f"{num(read)} / {num(total)} tokens"
                if live.get("prefill_tok_s_mean"):
                    right += f" · {num(live['prefill_tok_s_mean'])} tok/s"
        elif state == "generating" and strata:
            gen, cap = live.get("generated") or 0, live.get("max_tokens")
            phase = (live.get("phase") or "writing").capitalize()  # thinking, answering, writing a tool call: <name>
            frac = gen / cap if cap else 0.0
            right = f"{num(gen)} tokens" + (f" · {live['tok_s']:.1f} tok/s" if live.get("tok_s") else "")
        elif state == "generating":
            phase, right = "Writing", f"{s['out_rate']:.1f} tok/s"
        elif state == "unloaded":
            phase = "The model isn't loaded"
        elif state == "offline":
            phase = "The server isn't running"
        else:
            phase = "Waiting for a request"
        self.phase.config(text=phase)
        self.phase_right.config(text=right)
        self.bar(self.progress, frac, GREEN if state == "generating" else BLUE)

        # cards
        reqs = (metrics or {}).get("requests") or []
        last = reqs[0] if reqs else {}
        decode = live.get("tok_s") if state == "generating" else None
        if decode is None:
            decode = last.get("decode_tok_s") if strata else (s["out_rate"] if s and s["up"] else None)
        prefill = live.get("prefill_tok_s_mean") if strata else (s["pp_rate"] if s and s["up"] else None)
        if not prefill and last.get("prompt_read") and last.get("prompt_ms"):
            prefill = last["prompt_read"] / (last["prompt_ms"] / 1000)
        self.card("speed", num(decode, 1), "t/s", "decode now" if state == "generating" else "last reply",
                  hist.get("tok_s"), value2=num(prefill), unit2="t/s",
                  sub2="prefill this request" if state == "reading" else "prefill")
        self.card("gpu", num(hw.get("gpu_util")), "%", static.get("gpu_name") or "", hist.get("gpu_util"), top=100)
        used, total = hw.get("gpu_mem_used"), hw.get("gpu_mem_total")
        experts = eng.get("expert_slots")
        self.card("vram", num(used / 1e9, 1) if used else "—", f"/ {total / 1e9:.0f} GB" if total else "GB",
                  f"{num(experts)} experts cached" if experts else "", hist.get("gpu_mem_used"), top=total)
        self.card("temp", num(hw.get("gpu_temp")), "°C", "", hist.get("gpu_temp"), top=100)
        limit = hw.get("gpu_power_limit")
        self.card("power", num(hw.get("gpu_power")), "W", f"of {num(limit)} W limit" if limit else "",
                  hist.get("gpu_power"), top=limit)
        gen_, width = hw.get("gpu_pcie_gen"), hw.get("gpu_pcie_width")
        rx = [v for v in (hist.get("gpu_pcie_rx_mb") or []) if isinstance(v, (int, float))]
        self.card("pcie", f"Gen{gen_}" if gen_ else "—", f"x{width}" if width else "",
                  f"to GPU {rx[-1]:,.0f} MB/s" if rx else "", hist.get("gpu_pcie_rx_mb"))
        cores, threads = static.get("cores"), static.get("threads")
        self.card("cpu", num(hw.get("cpu")), "%", f"{cores} cores · {threads} threads" if cores else "",
                  hist.get("cpu"), top=100)
        self.card("disk", num(hw.get("disk_read_mb"), 1), "MB/s",
                  f"write {num(hw.get('disk_write_mb'), 1)} MB/s" if hw else "", hist.get("disk_read_mb"))

        # context gauge
        ctx = s["ctx"] if s else 0
        filled = s["used"] if s else 0
        if strata and not filled and last and last.get("gen") == eng.get("gen"):  # nothing seen running yet: the last request
            filled = int(last.get("prompt_total") or last.get("prompt_tokens") or 0) + int(last.get("output_tokens") or 0)
        self.draw_gauge(filled / ctx if ctx else 0.0, f"{fmt_k(filled)} / {fmt_ctx(ctx)}" if ctx else "—")

        # memory bars
        slots_n, experts_n, cache_mib = eng.get("expert_slots"), eng.get("experts"), eng.get("expert_cache_mib")
        self.meter_row("experts", (slots_n / experts_n) if slots_n and experts_n else None,
                       f"{num(slots_n)} · {cache_mib / 1024:.1f} GB" if slots_n and cache_mib else "—")
        ram, ram_total = hw.get("ram_used"), hw.get("ram_total")
        self.meter_row("ram", ram / ram_total if ram and ram_total else None,
                       f"{ram / 1e9:.1f} / {ram_total / 1e9:.0f} GB" if ram and ram_total else "—")
        tot = (metrics or {}).get("totals") or {}
        offered, accepted = tot.get("drafts_offered"), tot.get("drafts_accepted")
        self.meter_row("drafts", accepted / offered if offered else None,
                       f"{accepted / offered:.0%} of {num(offered)}" if offered else "—")
        temp = hw.get("gpu_temp")
        self.meter_row("gputemp", temp / 100 if temp else None, f"{temp:.0f} °C" if temp else "—")

        # requests
        if self.all_requests is not None and strata and time.monotonic() - self._fetched_at > 5:
            self._fetch_all()
        rows = self.all_requests if self.all_requests else reqs
        kept = (metrics or {}).get("requests_kept")
        self.show_all.config(text=("Show recent" if self.all_requests is not None else
                                   f"Show all ({kept})" if kept else "Show all"))
        if strata:
            self.show_all.pack(side="right")
        else:
            self.show_all.pack_forget()
        if tot.get("requests"):
            out_s = tot.get("decode_ms", 0) / 1000
            self.totals.config(text=f"{num(tot['requests'])} requests · {num(tot.get('prompt_tokens'))} prompt tokens "
                                    f"({num(tot.get('reused'))} from cache) · {num(tot.get('output_tokens'))} written"
                                    + (f" at {tot['output_tokens'] / out_s:.1f} tok/s" if out_s else ""))
        else:
            self.totals.config(text="")
        table = [self.request_row(r) for r in rows]
        if table != self._rows_shown:
            self._rows_shown = table
            self.table.delete(*self.table.get_children())
            for values, tag in table:
                self.table.insert("", "end", values=values, tags=(tag,) if tag else ())
        if not strata and s and s["up"]:
            self.note.config(text="llama-server doesn't keep a list of requests: this table and the hardware "
                                  "readings come from Strata servers." + (" Shown: a running Strata server's hardware."
                                                                          if hw else ""))
        elif strata and not rows:
            self.note.config(text="No requests yet.")
        else:
            self.note.config(text="")

    @staticmethod
    def request_row(r: dict) -> tuple[tuple, str]:
        word, color = FINISH_WORDS.get(r.get("finish") or "", ((r.get("finish") or "—").capitalize(), DIM))
        hit, pcie = r.get("hit_rate"), r.get("pcie_share")
        hit_text = (f"{hit:.1%}" if hit is not None else "—") + (f" +{pcie:.1%} PCIe" if pcie else "")
        when = time.strftime("%I:%M:%S %p", time.localtime(r["time"])).lstrip("0") if r.get("time") else "—"
        values = (when, word, num(r.get("prompt_total") or r.get("prompt_tokens")), num(r.get("reused")),
                  num(r.get("output_tokens")), num(r.get("decode_tok_s"), 1), hit_text,
                  f"{r['duration_s']:.1f} s" if isinstance(r.get("duration_s"), (int, float)) else "—")
        return values, {YELLOW: "warn", RED: "bad"}.get(color, "")

    # drawing ----------------------------------------------------------
    def card(self, key, value, unit, sub, history, top=None, value2="", unit2="", sub2="") -> None:
        c = self.cards[key]
        c["value"].config(text=value)
        c["unit"].config(text=unit)
        c["value2"].config(text=value2)
        c["unit2"].config(text=unit2)
        c["sub"].config(text=sub)
        c["sub2"].config(text=sub2)
        c["spark"].draw(history, top)

    @staticmethod
    def bar(canvas: tk.Canvas, frac: float | None, color: str) -> None:
        canvas.delete("all")
        w, h = max(canvas.winfo_width(), 10), int(canvas["height"])
        canvas.create_rectangle(0, 0, w, h, fill=BAR_BG, outline="")
        if frac:
            canvas.create_rectangle(0, 0, max(3, int(w * min(frac, 1.0))), h, fill=color, outline="")

    def meter_row(self, key: str, frac: float | None, text: str) -> None:
        val, bar, color = self.meters[key]
        val.config(text=text)
        self.bar(bar, frac, color)

    def draw_gauge(self, frac: float, text: str) -> None:
        g = self.gauge
        g.delete("all")
        x0, y0, x1, y1 = 25, 15, 145, 135
        color = GREEN if frac < 0.6 else YELLOW if frac < 0.85 else RED
        g.create_arc(x0, y0, x1, y1, start=-45, extent=270, style="arc", outline=BAR_BG, width=10)
        if frac > 0:
            g.create_arc(x0, y0, x1, y1, start=225, extent=-270 * min(frac, 1.0), style="arc", outline=color, width=10)
        g.create_text(85, 70, text=f"{frac:.0%}", fill=FG, font=FONT_BIG)
        g.create_text(85, 100, text=text, fill=DIM, font=FONT_SMALL)


class Row:
    """One server's line on the bar. All rows share one grid, so their columns line up."""

    def __init__(self, meter: "Meter", url: str):
        self.m = meter
        self.url = url
        f = meter.rows
        fo = meter.fonts  # the bar's zooming fonts
        self.dot = tk.Label(f, text="●", bg=BG, fg=DIM, font=fo["dim"])
        self.name = tk.Label(f, text="", bg=BG, fg=DIM, font=fo["small"])
        self.speed = tk.Label(f, text="-- tok/s", bg=BG, fg=DIM, font=fo["main"])
        self.total = tk.Label(f, text="· 0 tok", bg=BG, fg=DIM, font=fo["dim"])
        self.pp = tk.Label(f, text="· -- ppts", bg=BG, fg=DIM, font=fo["dim"])
        self.sep = tk.Label(f, text="|", bg=BG, fg=SEP, font=fo["dim"])
        self.ctx = tk.Label(f, text="-- / --", bg=BG, fg=DIM, font=fo["dim"])
        self.bar = tk.Canvas(f, width=meter.px(BAR_W), height=meter.px(BAR_H), bg=BG, highlightthickness=0)
        self.btn = tk.Label(f, text="", bg=BG, fg=DIM, font=fo["dim"], cursor="hand2", anchor="w")  # as wide as its text
        self.re = tk.Label(f, text="", bg=BG, fg=DIM, font=fo["dim"], cursor="hand2", width=2, anchor="w")
        self.st = tk.Canvas(f, width=meter.px(13), height=meter.px(12), bg=BG, highlightthickness=0)  # opens the stats window
        self._st_on = False
        self.st.bind("<Button-1>", lambda _e: (self.m.open_stats(self.url) if self._st_on else None, "break")[1])
        self.st.bind("<Enter>", lambda _e: self.draw_stats_icon(FG))
        self.st.bind("<Leave>", lambda _e: self.draw_stats_icon(DIM))
        # the Strata button after ▶/■: ⏏ unloads a loaded model; on an unloaded server, ■ stops it (a second click within 3 s)
        self.ul = tk.Label(f, text="", bg=BG, fg=DIM, font=fo["dim"], anchor="w")
        self._ul_action: str | None = None  # "unload" | "stop" | None
        self._ul_fg = DIM
        self._ul_armed_until = 0.0
        self.ul.bind("<Button-1>", self.ul_click)
        self.ul.bind("<Enter>", lambda _e: self.ul.config(fg=FG) if self._ul_action else None)
        self.ul.bind("<Leave>", lambda _e: self.ul.config(fg=self._ul_fg))
        self.re.bind("<Button-1>", self.restart_click)
        self.re.bind("<Enter>", lambda _e: self.re.config(fg=FG) if self._restart else None)
        self.re.bind("<Leave>", lambda _e: self.re.config(fg=self._re_fg))
        self._restart: dict | None = None  # the launcher ↻ restarts
        self._re_fg = DIM
        self._re_armed_until = 0.0
        self._re_needs_arm = False
        self.btn.bind("<Button-1>", self.click)
        self.btn.bind("<Enter>", lambda _e: self.btn.config(fg=FG))
        self.btn.bind("<Leave>", lambda _e: self.btn.config(fg=self._btn_fg))
        self._btn_fg = DIM
        self._action = None
        self._armed_until = 0.0
        self.full_name = ""  # the name before the user's short name, for right-click -> Short name
        self.target: dict | None = None  # the launcher this row shows (whose short name right-click sets), if known
        self.widgets = [self.dot, self.name, self.speed, self.total, self.pp, self.sep, self.ctx, self.bar, self.btn, self.re,
                        self.st, self.ul]

    def layout(self, row: int, compact: bool) -> None:
        self._compact = compact
        self._stats_shown = True
        for w in self.widgets:
            w.grid_forget()
        cells = [(self.dot, "w"), (self.name, "w"), (self.speed, "e"), (self.re, "w"), (self.st, "w"), (self.total, "w"),
                 None if compact else (self.pp, "w"), (self.sep, "w"), (self.ctx, "e"), (self.bar, "w"), (self.btn, "w"),
                 (self.ul, "w")]
        px = self.m.px
        for col, cell in enumerate(cells):
            if cell:
                w, sticky = cell
                a, b = (2, 4) if w is self.bar else (0, 2) if w in (self.re, self.ul) else (0, 6)
                w.grid(row=row, column=col, sticky=sticky, padx=(px(a), px(b)), pady=px(1))

    def rescale(self) -> None:
        """The pixel-sized parts after a zoom (the fonts follow by themselves)."""
        self.bar.config(width=self.m.px(BAR_W), height=self.m.px(BAR_H))
        self.st.config(width=self.m.px(13), height=self.m.px(12))
        self.draw_stats_icon(DIM)

    def stats(self, show: bool) -> None:
        """The token, context and bar columns: hidden on a row that isn't serving, so it takes no room."""
        if show == getattr(self, "_stats_shown", True):
            return
        self._stats_shown = show
        for w in (self.total, self.pp, self.sep, self.ctx, self.bar):
            if not show:
                w.grid_remove()
            elif not (w is self.pp and getattr(self, "_compact", False)):
                w.grid()

    def destroy(self) -> None:
        for w in self.widgets:
            w.destroy()

    def click(self, _e=None) -> str:
        if self._action == "stop":
            # first click arms it, a second click within 3 s stops the server
            if time.monotonic() < self._armed_until:
                self._armed_until = 0
                self.m.launchers.stop(self.url)
            else:
                self._armed_until = time.monotonic() + 3
        elif self._action == "start":
            lch = self.m.launchers.for_url(self.url)
            if lch:
                self.m.launchers.start(lch)
        elif self._action == "load":
            self.m.launchers.strata(self.url, "load")
        elif self._action == "switch":
            lch = self.m.launchers.for_url(self.url)
            if lch:
                self.m.launchers.restart(self.url, lch)
        return "break"  # don't start a drag

    def ul_click(self, _e=None) -> str:
        if self._ul_action == "unload":
            self.m.launchers.strata(self.url, "unload")
        elif self._ul_action == "stop":
            if time.monotonic() < self._ul_armed_until:
                self._ul_armed_until = 0
                self.m.launchers.stop(self.url)
            else:
                self._ul_armed_until = time.monotonic() + 3
        return "break"  # don't start a drag

    def restart_click(self, _e=None) -> str:
        """↻: restarts the server with its launcher. A loaded model is in use, so that takes a second click."""
        if not self._restart:
            return "break"
        if self._re_needs_arm and time.monotonic() >= self._re_armed_until:
            self._re_armed_until = time.monotonic() + 3
            return "break"
        self._re_armed_until = 0
        self.m.launchers.restart(self.url, self._restart)
        return "break"

    def draw_stats_icon(self, color: str) -> None:
        """The stats button: three rising bars, shown while the server is up."""
        self.st.delete("all")
        if self._st_on:
            k = self.m.scale
            for i, h in enumerate((4, 7, 10)):
                self.st.create_rectangle(round((1 + i * 4) * k), round((11 - h) * k), round((3 + i * 4) * k), round(11 * k),
                                         fill=color, outline="")

    def set_button(self, action: str | None, text: str, color: str) -> None:
        self._action, self._btn_fg = action, color
        self.btn.config(text=text, fg=color, cursor="hand2" if action else "")

    def update(self, s: dict, launcher: dict | None, state: str, started_at: float | None, failed: str = "") -> None:
        run = self.m.running_launcher(self.url, s) if s["up"] else launcher
        strata = s["kind"] == "strata"
        # an unloaded Strata server whose launcher isn't the port's ★ one: ▶ Start ends it and starts the ★ launcher
        switch = (strata and s["up"] and not s["loaded"] and not state and launcher and is_local(self.url)
                  and (run or {}).get("name") != launcher.get("name"))
        if switch:
            run = launcher
        self.target = run
        if run:
            self.full_name, shown = run.get("name") or launcher_name(run["command"]), self.m.launcher_label(run)
        else:
            self.full_name = s["name"] or "llama-server"
            shown = self.m.short(self.full_name)
        self.name.config(text=f"{shown} {port_of(self.url)}")
        self.bar.delete("all")

        # start / stop button
        if switch:
            self.set_button("switch", "▶", GREEN)
        elif state in ("starting", "loading", "restarting"):
            secs = int(time.monotonic() - (started_at or time.monotonic()))
            self.set_button(None, f"… {secs}s", YELLOW)
        elif state in ("stopping", "unloading"):
            self.set_button(None, "…", YELLOW)
        elif strata and s["up"] and not s["loaded"]:
            self.set_button("load", "▶", GREEN)
        elif strata and s["up"]:
            armed = time.monotonic() < self._armed_until
            self.set_button("stop", "■?" if armed else "■", RED if armed else DIM)
        elif s["up"] and is_local(self.url):
            armed = time.monotonic() < self._armed_until
            self.set_button("stop", "■?" if armed else "■", RED if armed else DIM)
        elif not s["up"] and launcher:
            self.set_button("start", "▶", GREEN)
        else:
            self.set_button(None, "", DIM)

        # ↻ restart: a running local server (loaded or not), started again with the port's ★ launcher
        self._restart = (launcher or run) if s["up"] and is_local(self.url) and not state else None
        self._re_needs_arm = bool(s["loaded"] or not strata)
        armed = time.monotonic() < self._re_armed_until
        self._re_fg = RED if armed else DIM
        self.re.config(text=("↻?" if armed else "↻") if self._restart else "", fg=self._re_fg,
                       cursor="hand2" if self._restart else "")
        # ⏏ unload: a loaded Strata model; the server keeps running and loads it again on the next request or ▶.
        # ■ stop: an unloaded Strata server on this computer (unloaded still answers requests, which load it again)
        if strata and s["up"] and not state and s["loaded"]:
            self._ul_action, text, self._ul_fg = "unload", "⏏", DIM
        elif strata and s["up"] and not state and is_local(self.url):
            armed = time.monotonic() < self._ul_armed_until
            self._ul_action, text, self._ul_fg = "stop", "■?" if armed else "■", RED if armed else DIM
        else:
            self._ul_action, text, self._ul_fg = None, "", DIM
        self.ul.config(text=text, fg=self._ul_fg, cursor="hand2" if self._ul_action else "")
        if self._st_on != s["up"]:
            self._st_on = s["up"]
            self.st.config(cursor="hand2" if s["up"] else "")
            self.draw_stats_icon(DIM)

        if state == "restarting":
            self.dot.config(fg=YELLOW)
            self.speed.config(text="restarting…", fg=DIM)
            for w in (self.total, self.pp, self.ctx):
                w.config(text="")
            self.stats(False)
            return
        if s["up"] and strata and not s["loaded"]:
            self.dot.config(fg=YELLOW if state == "loading" else DIM)
            self.speed.config(text="loading…" if state == "loading" else "stopped" if switch else "unloaded", fg=DIM)
            for w in (self.total, self.pp, self.ctx):
                w.config(text="")
            self.stats(False)
            return
        if not s["up"]:
            if failed and not state:
                self.dot.config(fg=RED)
                why = failed if len(failed) <= 44 else failed[:43].rstrip() + "…"  # the whole reason: tray message and log
                self.speed.config(text=f"didn't start: {why}", fg=RED)
                for w in (self.total, self.pp, self.ctx):
                    w.config(text="")
                self.stats(False)
                return
            self.dot.config(fg=YELLOW if state == "starting" else DIM if launcher else RED)
            self.speed.config(text="loading…" if state == "starting" else "stopped" if launcher else "offline",
                              fg=DIM)
            for w in (self.total, self.pp, self.ctx):
                w.config(text="")
            self.stats(False)
            return
        self.stats(True)
        live = FG if s["busy"] else DIM
        self.dot.config(fg=GREEN if s["busy"] else DIM)
        self.speed.config(text=f"{s['out_rate']:.1f} tok/s" if s["out_rate"] else "-- tok/s", fg=live)
        self.total.config(text=f"· {fmt_k(s['total'])} tok", fg=live)
        self.pp.config(text=f"· {s['pp_rate']:.0f} ppts" if s["pp_rate"] else "· -- ppts")
        self.ctx.config(text=f"{fmt_k(s['used'])} / {fmt_ctx(s['ctx'])}" if s["ctx"] else "-- / --", fg=live)
        frac = min(1.0, s["used"] / s["ctx"]) if s["ctx"] else 0.0
        color = GREEN if frac < 0.6 else YELLOW if frac < 0.85 else RED
        bw, bh = self.m.px(BAR_W), self.m.px(BAR_H)
        self.bar.create_rectangle(0, 0, bw, bh, fill=BAR_BG, outline="")
        if frac > 0:
            self.bar.create_rectangle(0, 0, max(2, int(bw * frac)), bh, fill=color, outline="")


# --------------------------------------------------------------------------- window

class Meter:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.commands: queue.Queue = queue.Queue()
        self.pollers: dict[str, Poller] = {}
        self.row_widgets: dict[str, Row] = {}
        self.found: set[str] = set()  # running servers found automatically (not pinned)
        self._dialog: ServersDialog | None = None
        self._stats: dict[str, "StatsWindow"] = {}  # open stats windows by server
        self._room: dict[int, int] = {}  # the room kept in the bar's number columns (reserve_columns)
        self._room_px: dict[int, int] = {}
        self._order: list[str] = []
        self._closing = False
        self._was_up: dict[str, bool] = {}
        self._dx = self._dy = None  # drag offset, set when a press on the bar starts a drag

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)
        # Tk's default answer to a close request (Alt+F4 on the focused bar, or another program closing windows)
        # destroys the bar and ends the app; it closes only from Quit
        self.root.protocol("WM_DELETE_WINDOW", lambda: log.info("ignored a request to close the bar window"))
        self.root.report_callback_exception = lambda *exc: log.error("error in the bar", exc_info=exc)
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", bool(cfg["topmost"]))
        self.root.attributes("-alpha", float(cfg["opacity"]))
        # the bar zooms as a whole: its own named fonts (in pixels, for fine steps) and every pixel size times self.scale
        self.scale = float(cfg["scale"])
        self._resize: tuple[int, float, int] | None = None  # (pointer x, scale, bar width) when an edge drag began
        dpi = self.root.winfo_fpixels("1i")
        self._font_px = {k: pt * dpi / 72 for k, (_fam, pt) in BAR_FONTS.items()}
        self.fonts = {k: tkfont.Font(self.root, family=fam, size=-max(6, round(self._font_px[k] * self.scale)))
                      for k, (fam, _pt) in BAR_FONTS.items()}
        self.rows = tk.Frame(self.root, bg=BG, padx=self.px(10), pady=self.px(5))
        self.rows.pack()
        self.empty = tk.Label(self.rows, text="● No llama-server running", bg=BG, fg=DIM, font=self.fonts["dim"])

        self.topmost_var = tk.BooleanVar(value=bool(cfg["topmost"]))
        self.compact_var = tk.BooleanVar(value=bool(cfg["compact"]))
        self.startup_var = tk.BooleanVar(value=startup_enabled())
        self.opacity_var = tk.DoubleVar(value=float(cfg["opacity"]))
        self.reset_var = tk.StringVar(value=cfg["total_resets"])
        self.menu = tk.Menu(self.root, tearoff=0)
        self.bind_bar(self.root)
        self.bind_bar(self.rows)
        self.bind_bar(self.empty)
        self.launchers = Launchers(self)
        self.tray = Tray(self)

        self.sync_rows()
        self.place()
        if not cfg["visible"] and self.tray.ok:
            self.root.withdraw()
        self._next_find = 0.0
        self.tick()

    # servers ---------------------------------------------------------------
    def row_order(self) -> list[str]:
        """Pinned servers, then launchers' servers, then servers found running."""
        urls = list(self.cfg["servers"])
        urls += [launcher_url(lch["command"]) for lch in self.cfg["launchers"]]
        urls += sorted(self.found, key=lambda u: (port_of(u), u))
        return list(dict.fromkeys(urls))

    def sync_rows(self) -> None:
        urls = self.row_order()
        for url in list(self.pollers):
            if url not in urls:
                self.pollers.pop(url).stop()
                self.row_widgets.pop(url).destroy()
        for url in urls:
            if url not in self.pollers:
                self.pollers[url] = Poller(url, self.cfg["total_resets"]).start()
                row = Row(self, url)
                for w in row.widgets:
                    if w not in (row.btn, row.re, row.st, row.ul):
                        self.bind_bar(w)
                self.row_widgets[url] = row
        self._order = urls
        self.relayout()
        self.tray.refresh()

    def ensure_row(self, url: str) -> None:
        if url not in self.pollers:
            self.found.add(url)
            self.sync_rows()

    def set_servers(self, urls: list[str], save: bool = True) -> None:
        self.cfg["servers"] = list(dict.fromkeys(u for u in (normalize_url(x) for x in urls) if u))
        self.sync_rows()
        if save:
            self.save()

    def add_found(self, found: list[dict]) -> None:
        new = {r["url"] for r in found} - set(self._order)
        if new:
            self.found |= new
            self.sync_rows()

    def forget_stale(self) -> None:
        """Drops auto-found servers that have been offline for a while (and aren't starting)."""
        now = time.monotonic()
        keep = set(self.cfg["servers"]) | {launcher_url(lch["command"]) for lch in self.cfg["launchers"]}
        stale = {u for u in self.found if u not in keep and u in self.pollers and not self.launchers.busy(u)
                 and not self.pollers[u].snapshot()["up"] and now - self.pollers[u].snapshot()["down_since"] > FORGET_AFTER_S}
        if stale:
            self.found -= stale
            self.sync_rows()

    def auto_find(self, report: bool) -> None:
        def work():
            found = find_servers()

            def done():
                self.add_found(found)
                if report:
                    if found:
                        names = ", ".join(f"{port_of(r['url'])} {r['name']}".strip() for r in found)
                        self.tray.notify(f"Found {len(found)} server(s): {names}")
                    else:
                        self.tray.notify("No llama-server is running on this computer.")

            self.commands.put(done)

        threading.Thread(target=work, daemon=True).start()

    def short(self, name: str) -> str:
        """The user's short name for a model no launcher of theirs started."""
        return self.cfg["short_names"].get(name) or name

    @staticmethod
    def launcher_label(lch: dict) -> str:
        return lch.get("short") or lch.get("name") or launcher_name(lch["command"])

    def running_launcher(self, url: str, s: dict) -> dict | None:
        """The launcher whose server is running on a port, as far as can be told: the one this app started there,
        else the only one of the right kind (Strata or not) for the model the server reports."""
        lchs = [lch for lch in self.cfg["launchers"] if launcher_url(lch["command"]) == url
                and is_strata_launcher(lch) == (s["kind"] == "strata")]
        active = self.launchers.active.get(url)
        if active:
            for lch in lchs:
                if lch.get("name") == active.get("name"):
                    return lch
        same = [lch for lch in lchs if s["name"] and model_key(lch) == s["name"]] or lchs
        return same[0] if same else None

    def display_name(self, url: str) -> str:
        p = self.pollers.get(url)
        s = p.snapshot() if p else None
        if s and s["up"]:
            run = self.running_launcher(url, s)
            return self.launcher_label(run) if run else self.short(s["name"] or port_of(url))
        lch = self.launchers.active.get(url) or self.launchers.for_url(url)
        return self.launcher_label(lch) if lch else port_of(url)

    def row_at(self, widget) -> "Row | None":
        for row in self.row_widgets.values():
            if widget in row.widgets:
                return row
        return None

    def server_actions(self) -> list[tuple[str, callable, bool]]:
        """Start/stop entries for the tray menu."""
        out = []
        for url in self._order:
            p = self.pollers.get(url)
            if not p:
                continue
            snap = p.snapshot()
            up, state, lch = snap["up"], self.launchers.busy(url), self.launchers.for_url(url)
            name = self.display_name(url)
            if state:
                out.append((f"{name}: {state}…", lambda: None, False))
            elif up and is_local(url) and lch and (self.running_launcher(url, snap) or {}).get("name") != lch.get("name"):
                out.append((f"Switch to {self.launcher_label(lch)}", lambda u=url, lc=lch: self.launchers.restart(u, lc), True))
                if snap["kind"] == "strata" and snap["loaded"]:
                    out.append((f"Unload {name}", lambda u=url: self.launchers.strata(u, "unload"), True))
                elif snap["kind"] == "strata":
                    out.append((f"Load {name} instead", lambda u=url: self.launchers.strata(u, "load"), True))
                elif snap["kind"] != "strata":
                    out.append((f"Stop {name}", lambda u=url: self.launchers.stop(u), True))
            elif up and snap["kind"] == "strata":
                run = self.running_launcher(url, snap)
                if run and is_local(url):
                    out.append((f"Restart {name}", lambda u=url, r=run: self.launchers.restart(u, r), True))
                if snap["loaded"]:
                    out.append((f"Unload {name}", lambda u=url: self.launchers.strata(u, "unload"), True))
                else:
                    out.append((f"Load {name}", lambda u=url: self.launchers.strata(u, "load"), True))
            elif up and is_local(url):
                run = self.running_launcher(url, snap)
                if run:
                    out.append((f"Restart {name}", lambda u=url, r=run: self.launchers.restart(u, r), True))
                out.append((f"Stop {name}", lambda u=url: self.launchers.stop(u), True))
            elif not up and lch:
                out.append((f"Start {name}", lambda lc=lch: self.launchers.start(lc), True))
        return out

    def open_servers(self) -> None:
        if self._dialog is not None and self._dialog.alive():
            self._dialog.win.lift()
            self._dialog.win.focus_force()
            return
        self._dialog = ServersDialog(self)

    # layout ----------------------------------------------------------------
    def relayout(self) -> None:
        self.empty.grid_forget()
        compact = bool(self.cfg["compact"])
        i = 0
        for url in self._order:
            if url in self.row_widgets:
                self.row_widgets[url].layout(i, compact=compact)
                i += 1
        if not self._order:
            self.empty.grid(row=0, column=0)

    def bind_bar(self, w) -> None:
        w.bind("<ButtonPress-1>", self.start_drag)
        w.bind("<B1-Motion>", self.drag)
        w.bind("<ButtonRelease-1>", self.end_drag)
        w.bind("<Double-Button-1>", self.double_click)
        w.bind("<Button-3>", self.popup)
        w.bind("<Motion>", self.edge_cursor)
        w.bind("<Leave>", lambda _e: self._resize is None and self.set_cursor(""), add="+")
        w.bind("<Control-MouseWheel>", lambda e: self.zoom(self.scale * (1.1 if e.delta > 0 else 1 / 1.1)))

    # size -----------------------------------------------------------------
    def px(self, n: float) -> int:
        """A pixel size of the bar at its zoom."""
        return max(1, round(n * self.scale)) if n else 0

    def zoom(self, scale: float, save: bool = True) -> None:
        """Zooms the whole bar: fonts, gaps, the context bar and the icons, so the columns stay as they were."""
        scale = round(min(SCALE_MAX, max(SCALE_MIN, scale)), 3)
        if abs(scale - self.scale) < 0.005:
            return
        self.scale = self.cfg["scale"] = scale
        for k, f in self.fonts.items():
            f.configure(size=-max(6, round(self._font_px[k] * scale)))
        self.rows.config(padx=self.px(10), pady=self.px(5))
        self._room, self._room_px = {}, {}  # the kept column room is measured again in the new size
        for row in self.row_widgets.values():
            row.rescale()
        self.relayout()
        self.reserve_columns()
        if save:
            self.save()

    def near_edge(self, e) -> bool:
        """Is the pointer on the strip at the bar's right edge (the resize handle)?"""
        return e.x_root >= self.root.winfo_rootx() + self.root.winfo_width() - EDGE_PX

    def set_cursor(self, cursor: str) -> None:
        for w in (self.root, self.rows):
            if w.cget("cursor") != cursor:
                w.config(cursor=cursor)

    def edge_cursor(self, e) -> None:
        if self._resize is None:
            self.set_cursor("sb_h_double_arrow" if self.near_edge(e) else "")

    def double_click(self, e) -> None:
        if self.near_edge(e):
            self.zoom(1.0)  # the edge: back to 100%
        else:
            self.toggle_compact(flip=True)

    # menu -----------------------------------------------------------------
    def popup(self, e) -> str:
        m = self.menu
        m.delete(0, "end")
        row = self.row_at(e.widget)
        if row and row.full_name:
            m.add_command(label=f"Short name for {row.full_name}…",
                          command=lambda r=row: ShortNameDialog(self, r.full_name, r.url, r.target))
        m.add_command(label="Servers & launchers…", command=self.open_servers)
        m.add_command(label="Find servers now", command=lambda: self.auto_find(report=True))
        m.add_separator()
        m.add_checkbutton(label="Compact", variable=self.compact_var, command=self.toggle_compact)
        m.add_checkbutton(label="Always on top", variable=self.topmost_var, command=self.toggle_topmost)
        if sys.platform == "win32":
            self.startup_var.set(startup_enabled())
            m.add_checkbutton(label="Start with Windows", variable=self.startup_var, command=self.toggle_startup)
        op = tk.Menu(m, tearoff=0)
        for v in (1.0, 0.95, 0.85, 0.75, 0.6):
            op.add_radiobutton(label=f"{int(v * 100)}%", value=v, variable=self.opacity_var, command=self.set_opacity)
        m.add_cascade(label="Opacity", menu=op)
        sz = tk.Menu(m, tearoff=0)
        size_var = tk.DoubleVar(value=round(self.scale, 2))
        self._size_var = size_var  # (kept: a menu variable that is collected unchecks its items)
        for v in (0.8, 1.0, 1.25, 1.5, 2.0):
            sz.add_radiobutton(label=f"{int(v * 100)}%", value=v, variable=size_var, command=lambda v=v: self.zoom(v))
        sz.add_separator()
        sz.add_command(label=f"Now {self.scale:.0%}: drag the bar's right edge or Ctrl + scroll", state="disabled")
        m.add_cascade(label="Size", menu=sz)
        rs = tk.Menu(m, tearoff=0)
        self.reset_var.set(self.cfg["total_resets"])
        for value, label in (("chat", "When a new chat starts"), ("request", "Every request (each agent step)"),
                             ("manual", "Only when I reset it")):
            rs.add_radiobutton(label=label, value=value, variable=self.reset_var, command=self.set_reset)
        rs.add_separator()
        rs.add_command(label="Reset total now", command=self.reset_totals)
        m.add_cascade(label="Reset token total", menu=rs)
        m.add_command(label="Hide bar (keep in tray)", command=lambda: self.set_visible(False))
        m.add_separator()
        m.add_command(label=f"{APP_NAME} {VERSION}", state="disabled")
        m.add_command(label="Quit", command=self.quit)
        # Windows only gives a popup menu its clicks right away when its window is the active one, and Tk never activates
        # a borderless window like the bar when it's clicked: without this the first click on an item only activated it
        hwnd = activate(self.root)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()
            if hwnd:
                import ctypes

                ctypes.windll.user32.PostMessageW(hwnd, 0, 0, 0)  # WM_NULL: what Windows asks for after a popup menu
        # the bar window's own binding would open the menu a second time (a click on a label reaches both): the first
        # click on an item only closed the first menu
        return "break"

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
        self.cfg["total_resets"] = self.reset_var.get()
        for p in self.pollers.values():
            with p.lock:
                p.reset_mode = self.cfg["total_resets"]
        self.save()

    def reset_totals(self) -> None:
        for p in self.pollers.values():
            with p.lock:
                p._reset_now, p.total = True, 0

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
        log.info("quit chosen")
        self._closing = True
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
        if self.near_edge(e):  # the right edge resizes: the left edge stays put and the bar zooms to the pointer
            self._resize = (e.x_root, self.scale, max(1, self.root.winfo_width()))
            self._dx = self._dy = None
            return
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def drag(self, e) -> None:
        if self._resize is not None:
            x0, s0, w0 = self._resize
            want = w0 + (e.x_root - x0)  # the width the pointer asks for; the zoom that gives it
            target = s0 * want / w0
            if abs(target - self.scale) >= 0.03:  # in steps, so a drag doesn't re-lay the bar on every pixel
                self.zoom(target, save=False)
            return
        if self._dx is None:  # the press landed on a button, not the bar
            return
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def end_drag(self, _e=None) -> None:
        if self._resize is not None:
            self._resize = None
            self.set_cursor("")
        self.save()

    # drawing --------------------------------------------------------------
    def tick(self) -> None:
        if self._closing:
            return
        try:
            self._tick()
        except Exception:  # noqa: BLE001 - log it and keep the bar updating
            log.exception("error updating the bar")
        self.root.after(250, self.tick)

    def _tick(self) -> None:
        while True:  # work handed over from the tray and background threads
            try:
                self.commands.get_nowait()()
            except queue.Empty:
                break
        now = time.monotonic()
        if self.cfg["auto_find"] and now >= self._next_find:
            self._next_find = now + FIND_EVERY_S
            self.auto_find(report=False)
        self.forget_stale()

        lines, any_busy = [], False
        for url in self._order:
            p, row = self.pollers.get(url), self.row_widgets.get(url)
            if not p or not row:
                continue
            s = p.snapshot()
            state = self.launchers.busy(url)
            if s["up"]:
                self.launchers.failed.pop(url, None)
            elif self._was_up.get(url) and not state:  # it stopped: who started it no longer names the port
                self.launchers.active.pop(url, None)
            self._was_up[url] = s["up"]
            row.update(s, self.launchers.active.get(url) if state else self.launchers.for_url(url), state,
                       self.launchers.started_at.get(url), self.launchers.failed.get(url, ""))
            any_busy |= s["busy"]
            label = self.display_name(url)
            if state:
                lines.append(f"{label}: {state}…")
            elif s["up"] and not s["loaded"]:
                lines.append(f"{label}: unloaded")
            elif s["up"]:
                lines.append(f"{label}: {s['out_rate']:.1f} tok/s · {fmt_k(s['total'])} tok · "
                             f"{fmt_k(s['used'])}/{fmt_ctx(s['ctx'])}")
            else:
                lines.append(f"{label}: stopped")
        self.tray.set_status("\n".join(lines) or f"{APP_NAME}: no server running", any_busy)
        self.reserve_columns()

    def reserve_columns(self) -> None:
        """Keeps room for the widest usual number in each column while a row is serving (COLUMN_ROOM)."""
        serving = any(getattr(r, "_stats_shown", False) for r in self.row_widgets.values())
        compact = bool(self.cfg["compact"])
        if not self._room_px:  # measured on a label like the row's own (its padding included), plus the cell's 6 px
            probe = tk.Label(self.rows)
            for col, (text, f) in COLUMN_ROOM.items():
                probe.config(text=text, font=self.fonts[f])
                self._room_px[col] = probe.winfo_reqwidth() + self.px(6)
            probe.destroy()
        want = {col: px if serving and not (compact and col == 6) else 0 for col, px in self._room_px.items()}
        if want != self._room:
            self._room = want
            for col, px in want.items():
                self.rows.columnconfigure(col, minsize=px)

    def open_stats(self, url: str) -> None:
        win = self._stats.get(url)
        if win is not None and win.alive():
            win.win.deiconify()
            win.win.lift()
            win.win.focus_force()
            return
        self._stats[url] = StatsWindow(self, url)


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--url", action="append", help="llama-server base URL to always show; repeat for several")
    args = ap.parse_args()

    if not single_instance():
        return
    setup_log()
    log.info("%s %s started", APP_NAME, VERSION)

    cfg = load_config()
    if args.url:
        cfg["servers"] = [normalize_url(u) for u in args.url]
    meter = Meter(cfg)
    try:
        meter.root.mainloop()
    finally:
        log.info("stopped")
        meter.tray.stop()
        logging.shutdown()
    os._exit(0)  # don't linger with background threads or a tray icon after the bar is gone


def setup_log() -> None:
    """Log to %APPDATA%\\QwenTokens\\logs\\qwentokens.log; the exe has no console to show errors."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(APP_LOG, maxBytes=512_000, backupCount=1, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(threadName)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    if sys.stderr is None:  # windowed exe: send stray output and crash dumps to the log too
        sys.stdout = sys.stderr = handler.stream
    faulthandler.enable(handler.stream)
    sys.excepthook = lambda *exc: log.critical("unhandled error", exc_info=exc)
    threading.excepthook = lambda a: log.error("error in thread %s", a.thread and a.thread.name,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


if __name__ == "__main__":
    main()
