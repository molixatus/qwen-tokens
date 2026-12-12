# Qwen Tokens

A tiny always-on-top Windows bar that shows **live token stats** for a local [llama.cpp](https://github.com/ggml-org/llama.cpp) server (`llama-server`), whichever app you use to talk to it:

```
● 19.1 tok/s · 687 ppts | 87.8K / 131.1K ▰▰▰▰▱▱
```

| Field | Meaning |
| --- | --- |
| ● | green while the server is working, grey when idle, red when it can't be reached |
| **tok/s** | output tokens per second, live while the model writes |
| **ppts** | prompt tokens processed per second, live while it reads the prompt |
| **used / ctx** | context used by the latest request, out of the server's real context size (`n_ctx`) |
| bar | context fill: green, yellow from 60%, red from 85% |

It works with any model llama-server runs (Qwen3 Coder, etc.) and any client: Claude Code, OpenCode, a chat UI, scripts. It reads the server directly, so nothing needs a plugin.

## Install

**Download:** grab `QwenTokens.exe` from the [latest release](https://github.com/molixatus/qwen-tokens/releases/latest) and run it. Nothing else is needed.

**Or run from source** (Python 3.10+, standard library only):

```
python qwen_tokens.py
```

**Or build the .exe yourself:**

```
powershell -ExecutionPolicy Bypass -File build.ps1
```

That writes `dist\QwenTokens.exe`.

## Use

- **Drag** the bar anywhere; it remembers where you left it.
- **Double-click** to toggle compact mode (hides ppts).
- **Right-click** for the menu: server URL, compact, always on top, **Start with Windows**, opacity, quit.

Only one copy runs at a time. Settings are saved in `%APPDATA%\QwenTokens\config.json`.

## Server address

The default is `http://127.0.0.1:8080`. Change it from the right-click menu (**Server URL…**) or at launch:

```
QwenTokens.exe --url http://127.0.0.1:8081
```

## Requirements

- Windows 10 or 11 (the source also runs on macOS and Linux with Python's Tk, minus Start with Windows).
- A `llama-server` with the `/slots` endpoint enabled. It is on by default; `--no-slots` turns it off.

## How it works

Every half second it reads `<server>/slots`, which reports, for each slot, the request's prompt size, how much of the prompt has been processed, and how many tokens have been generated. Speeds are worked out from how those numbers change. llama-server reports prompt progress in batch-sized jumps, so ppts is timed between jumps.

## License

MIT
