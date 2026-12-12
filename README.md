# Qwen Tokens

A tiny always-on-top Windows bar, with a tray icon, that shows **live token stats** for local [llama.cpp](https://github.com/ggml-org/llama.cpp) servers (`llama-server`), whichever app you use to talk to them. It finds your servers by itself and shows one row per server:

```
● 19.1 tok/s · 1.2K tok · 687 ppts | 87.8K / 131.1K ▰▰▰▰▱▱
```

With more than one server, each row starts with the model name and port, and the columns line up:

```
● Qwen4-35B-A3B :8091   34.2 tok/s · 251 tok · 690 ppts |  3.9K / 131.1K ▰▱▱▱▱▱
● qwen3-coder   :8080   31.3 tok/s · 179 tok · 512 ppts | 21.2K / 32.8K  ▰▰▰▰▱▱
```

| Field | Meaning |
| --- | --- |
| ● | green while the server is working, grey when idle, red when it can't be reached (the row then says *offline*) |
| **tok/s** | output tokens per second, live while the model writes |
| **tok** | total output tokens for the current prompt; resets on each new prompt |
| **ppts** | prompt tokens processed per second, live while it reads the prompt |
| **used / ctx** | context used by the latest request, out of the server's real context size (`n_ctx`) |
| bar | context fill: green, yellow from 60%, red from 85% |

It works with any model llama-server runs (Qwen3 Coder, etc.) and any client: Claude Code, OpenCode, a chat UI, scripts. It reads the server directly, so nothing needs a plugin.

## Install

**Download:** grab `QwenTokens.exe` from the [latest release](https://github.com/molixatus/qwen-tokens/releases/latest) and run it. Nothing else is needed.

**Or run from source** (Python 3.10+):

```
pip install -r requirements.txt
python qwen_tokens.py
```

`requirements.txt` adds the tray icon (pystray, Pillow). Without it, the bar still runs, with no tray icon.

**Or build the .exe yourself:**

```
powershell -ExecutionPolicy Bypass -File build.ps1
```

That writes `dist\QwenTokens.exe`.

## Use

- **Drag** the bar anywhere; it remembers where you left it.
- **Double-click** to toggle compact mode (hides ppts).
- **Right-click** for the menu: servers, find servers now, compact, always on top, **Start with Windows**, opacity, when the token total resets, hide bar, quit.

### Tray icon

The app puts an icon in the Windows notification area. It turns green while the server is working, and hovering it shows the current stats for each server. Click it to show or hide the bar; right-click for the same settings plus Quit. Windows 11 may put new icons under the **^** overflow at first; drag it onto the taskbar to keep it visible.

### Token total

**tok** counts the output tokens generated for the current prompt. Right-click → **Reset token total** sets when it starts over:

- **Every request** (default): each request sent to the server starts a new count.
- **Every turn**: keeps counting across back-to-back requests, such as a coding agent's tool steps, and starts over when a request arrives after 20 seconds of idle.

Only one copy runs at a time. Settings are saved in `%APPDATA%\QwenTokens\config.json`.

## Servers

**Automatic:** at startup the app looks for llama-servers running on this computer and adds any it finds. It checks every listening local port, so a server on any port is found. **Find servers now** (right-click the bar or tray icon) runs the same search on demand.

**Servers… window** (right-click → **Servers…**):

- **Auto-find** searches now and lists what it finds, with each model's name and context size.
- **Test** checks the selected server; **Remove** drops it.
- **Add** takes any URL, such as another machine on your network (`http://192.168.1.20:8080`).
- **Find servers automatically at startup** turns the startup search on or off.
- **Save** applies the list; the bar shows one row per server.

**At launch:** `--url` sets the list (repeat it for several):

```
QwenTokens.exe --url http://127.0.0.1:8080 --url http://127.0.0.1:8091
```

## Requirements

- Windows 10 or 11 (the source also runs on macOS and Linux with Python's Tk, minus Start with Windows).
- A `llama-server` with the `/slots` endpoint enabled. It is on by default; `--no-slots` turns it off.

## How it works

Every half second it reads each server's `/slots`, which reports, for each slot, the request's prompt size, how much of the prompt has been processed, and how many tokens have been generated. Speeds are worked out from how those numbers change. llama-server reports prompt progress in batch-sized jumps, so ppts is timed between jumps.

## License

MIT
