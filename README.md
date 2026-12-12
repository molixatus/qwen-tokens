# qwen-tokens

A Claude Code mod that shows **live token counts** for a local [llama.cpp](https://github.com/ggml-org/llama.cpp) server (for example Qwen3 Coder running behind `llama-server`) while it works.

## Install

At the prompt of a Claude Code terminal session:

```
/plugin install qwen-tokens --marketplace molixatus/qwen-tokens
```

Answer `y` to add the marketplace, then choose a scope (user scope loads it in every session).

From a shell:

```
claude plugin install qwen-tokens --marketplace molixatus/qwen-tokens
```

In the desktop app, where `/plugin` does not run: click **+** next to the prompt box, then **Plugins**, **Add marketplace** with `molixatus/qwen-tokens`, then **Add plugin**.

## How it works

Claude Code's own context meter only updates when a model response starts and ends. This mod polls llama-server's `/slots` endpoint every second instead, so you watch the numbers climb:

```
● Qwen: reading 29.2k/31.3k (850 t/s) · out 412 (38.0 t/s) · ctx 31.7k/131k (24%)
```

- **reading / prompt**: prompt tokens processed so far, out of the request's total, with speed
- **out**: output tokens generated so far, with tokens per second
- **ctx**: context used out of the server's real `n_ctx`

## Where it shows

- A row **above the prompt** while the server is busy (and for 30 s after, with the final numbers). It has a **Hide** button.
- The **status line**.
- A **pane** with a per-slot breakdown: run `/qwen-tokens`. Running it also brings the row back after you hide it.

Which of these appear depends on the app hosting Claude Code (terminal, desktop app, or another client).

## Settings

| Option | Default | What it is |
| --- | --- | --- |
| `serverUrl` | `http://127.0.0.1:8080` | Base URL of your llama-server. The mod reads `<serverUrl>/slots`. |

Change it in `/config`, or in `settings.json` under `pluginConfigs`.

## Requirements

- A llama.cpp `llama-server` with the `/slots` endpoint enabled (it is on by default; `--no-slots` turns it off).
- Works with any model llama-server runs, not only Qwen.

## License

MIT
