# Qwen Tokens

A tiny always-on-top Windows bar, with a tray icon, that shows **live token stats** for local [llama.cpp](https://github.com/ggml-org/llama.cpp) servers (`llama-server`) and [Strata](https://github.com/Niko1221/Strata) servers, and **starts and stops** them. It finds running servers by itself and shows one row per server:

```
● qwen4-35b-a3b :8080   25.5 tok/s · 2.6K tok · 687 ppts | 66.3K / 131.1K ▰▰▰▱▱▱  ■
```

With several servers, the rows line up:

```
● qwen4-35b-a3b :8080   34.2 tok/s · 251 tok · 690 ppts |  3.9K / 131.1K ▰▱▱▱▱▱  ■
● Qwen3 Coder   :8081   stopped                                                   ▶
```

| Field | Meaning |
| --- | --- |
| ● | green while the server is working, grey when idle or stopped, yellow while loading, red when it can't be reached |
| name :port | the model (its `--alias`, or the .gguf file name) and the server's port |
| **tok/s** | output tokens per second, live while the model writes |
| **tok** | total output tokens for the current prompt; resets on each new prompt |
| **ppts** | prompt tokens processed per second, live while it reads the prompt |
| **used / ctx** | context used by the latest request, out of the server's real context size (`n_ctx`) |
| bar | context fill: green, yellow from 60%, red from 85% |
| **↻** | restart the server with its launcher (after the status, while it runs) |
| **stats** (three small bars) | open the server's stats window |
| **▶ / ■** | start the server (needs a launcher), or stop it and free its RAM and VRAM |
| **⏏** | Strata: unload the model to free the GPU; the server keeps running (shown while a model is loaded) |
| **■** after **▶** | Strata: stop an unloaded server (an unloaded server still answers, and a request loads it again); click twice |

It works with any model llama-server or Strata runs, and any client: Claude Code, OpenCode, a chat UI, scripts. It reads the server directly, so nothing needs a plugin.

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
- **Right-click** for the menu: servers & launchers, find servers now, compact, always on top, **Start with Windows**, opacity, when the token total resets, hide bar, quit.
- The number columns keep room for their widest usual value, so the bar doesn't shift as the numbers change.

### Stats window

The three small bars after **↻** open a monitor for that server, updated every second:

- what it's doing (idle, reading the prompt, thinking, answering, queued, unloaded) with a progress bar
- speed (decode and prompt reading), GPU load, VRAM and experts cached, GPU temperature, power, PCIe link, CPU and disk, each with a minute of history
- context fill, experts in VRAM, system RAM, how many draft tokens were accepted
- the recent requests: prompt, tokens reused from cache, output, tok/s, the VRAM hit rate and how long each took. **Show all** lists every request Strata keeps.

Strata servers report all of it. For llama-server the window shows speed and context; the hardware readings come from a Strata server if one is running, since they're for the whole computer.

### Start and stop

- **■** on a row stops that server: click once, then click **■?** again within 3 seconds. It ends the process listening on that port (and anything it started), which frees its RAM and VRAM. Stop works on any server running on this computer, however it was started.
- **▶** appears on a stopped server that has a **launcher**, and starts it. While it loads, the row shows *loading…* and a timer; a notification says when it's ready, or points to the log if it fails.
- **↻** next to a running server's status restarts it with its launcher, so it picks up changed settings. With a model loaded it takes a second click (**↻?**) within 3 seconds; an unloaded Strata server restarts on the first click.
- The tray menu has **Start …** / **Stop …** / **Restart …** entries too. The bar's right-click menu has only the settings.

### Strata

Strata servers are detected automatically (from `/health`) and read from Strata's `/metrics`, the same numbers its Monitor tab shows: output speed, tokens generated, prompt-reading speed and context.

On a Strata row, **⏏** unloads the model: Strata gives the GPU back, its server keeps running, and the next request (or **▶**) loads the model again. Strata refuses to unload while a prompt is running, and the notification says so. **■** stops a Strata server on this computer like any other server (a Strata server on another machine can only be unloaded, so there **■** unloads it).

**Starting Strata:** if Strata is installed, the app adds a launcher for each model set up in Strata (`%LOCALAPPDATA%\Strata\launch\*.json`), started the way Strata starts it. When a Strata launcher and a llama-server launcher use the same port, **▶** prefers Strata (unless you mark another launcher ★), and falls back to llama-server only if Strata's files are missing. It follows Strata's updates by itself. Set `"find_strata": false` in the config file to turn this off.

A Strata launcher's command runs Strata's server (`python -m serve.server`), which takes only its own options: `strata launch` options such as `--mtp`, `--drafting`, `--context` or `--vision` make it refuse to start. The app flags a launcher with such options and won't start it; saving it in its window removes them. Set engine options in the profile instead, and drafting in Strata itself.

**Editing a Strata launcher** edits its Strata launch profile (`%LOCALAPPDATA%\Strata\launch\<name>.json`) directly: its port and its engine settings (the profile's `"args"`), in the same settings form, with the options of the Strata engine the profile runs (read from its `--help` and from the engine file itself, which lists every option it takes). Strata treats options changed this way as your own (`user_args`), so its setup and the Strata app keep them. Save writes the file right away. Strata reads it only when its server starts (Load doesn't re-read it), so if that server is running, the window offers **Restart now**; the row's **↻** on the bar does the same. A copy of the old file is kept in `%APPDATA%\QwenTokens\strata-backups`. **Open the file** opens it in your JSON editor. **Strata's values for this PC** puts back the hardware options Strata chose for this model on this computer (`--vram-reserve-mib`, `--kv`, `--kv-resident`, `--expert-cache`, `--prefill`, `--spec`, from Strata's own profile of the model), says what changed and what Strata's tuner measured, and leaves your other options alone. **Duplicate** on a Strata launcher copies its profile to `%APPDATA%\QwenTokens\strata\`, so each copy keeps its own settings and Strata's own list stays unchanged.

### Launchers

A launcher is the `llama-server` command line that starts a server. Set them up in right-click → **Servers & launchers…**, which lists each port with the launchers that start it underneath:

```
Port / launcher                             Short name        Type
▾ :8080    127.0.0.1                                                   running · ctx 128K
   ★  qwen4-35b-a3b-ud-q4_k_xl (Strata)       qwen4-q4-strata   Strata    ▶ / ↻ run this
      qwen4-35b-a3b-ud-q4_k_xl (llamaserver)                    Script    ★ it to run it
▾ :8081    127.0.0.1                                                   offline
   ★  qwen4-35b-a3b-ud-iq3_xxs (Strata)       qwen4-iq3-strata  Strata    ▶ / ↻ run this
```

- **Copy from running server** (easiest): start your server the way you normally do, select its port, and press this. It copies the exact command line of the running process into a new launcher.
- **Add launcher…** (for the selected port) / **Edit…** (or double-click) take a name, the command line, and an optional working folder. The command is shown the way PowerShell lays it out, one flag per line. The window shows which URL and model the command will serve (from `--port`, `--host` and `--alias`).
- **PowerShell scripts** work too. If the text uses `$variables`, the launcher is saved as a script and run with PowerShell, so it can set paths in variables, work out values such as the CPU core count, and start the server with `&`:

  ```powershell
  $LlamaServer = "C:\llama.cpp\llama-server.exe"
  $ModelPath   = "C:\models\model.gguf"
  $PhysCores = (Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum
  if (-not $PhysCores -or $PhysCores -lt 1) { $PhysCores = 8 }

  & $LlamaServer `
    -m $ModelPath `
    --port 8082 `
    --threads $PhysCores
  ```

  **Settings form.** A launcher that runs a known engine (llama-server today) opens as a form, one setting per row: the option, its value and ✕ to remove it. On/off settings are ticks, settings with fixed values are drop-down lists, and files have **Browse…**. **Add a setting** lists only the options the engine really takes; type to filter, and the description shows below. The list is read from the engine itself (`llama-server --help`), so it matches your build, and is cached in `%APPDATA%\QwenTokens\engine-options` until the program changes. Each value is checked as you type (a number, one of the listed values, a file that exists), and Save is refused while a row is red, so a launcher can't be saved with a setting the engine doesn't take. In a PowerShell script the form edits the `&` command; the lines around it (variables, checks) stay as written, and a `$Variable` value is checked once it's filled in. **Edit as text** shows the whole command or script for anything the form doesn't cover; any other program opens as text. Ctrl+Z undoes adding, removing and fitting.

  New engines plug in through `engines.py`: an `Engine` says which programs it is and how to read their options.

  **Fit to my GPU** (llama-server launchers) runs llama.cpp's `llama-fit-params` with the launcher's model, context, cache types and batch sizes, and writes the result into the form: `-ngl`, and an `-ot` line that keeps the expert weights that don't fit on the CPU (replacing `--n-cpu-moe`). It fits the graphics memory free at that moment, so stop or unload other models first; it says so when one is loaded. With a drafter (`--spec-*`) it leaves 1.5 GB spare instead of 1 GB. Nothing is saved until you press Save, and Ctrl+Z undoes it.

  Saving checks the script with PowerShell's own syntax check, and checks that the program and model files exist. Simple assignments like `$ModelPath = "..."` are filled in so the window can show the port and model. Stop shuts down the server and the script together.
- **Several launchers per port** let you keep different configurations side by side: **Duplicate** copies the selected launcher (named `… (2)`) and opens it for editing. **★ Use for Start** picks the one the port's **▶** and **↻** run; without a ★ it's the first one, which is Strata if there's a Strata launcher. A ★ launcher whose files are missing is skipped. The bar shows each port's ★ launcher; to run another, ★ it, then press **▶**, or **↻** while the port's server is running (that stops it and starts the ★ one).
- The server's output goes to `%APPDATA%\QwenTokens\logs\<name>.log`.
- A launcher's server always has a row, so it can be started when it isn't running.

The app doesn't stop servers when it quits; they keep running until you stop them.

### Short names

Each launcher can have its own short name, such as `Q4 Strata`, shown on the bar, in the menus and in the tray. Set it in the launcher's window (**Short name on the bar**), or right-click its row → **Short name for …**. A running server's row shows the short name of the launcher that started it: the one this app started, or else the launcher of the same kind (Strata or llama-server) for the model the server reports. A server no launcher matches can be given a short name for its model the same way.

Context sizes are shown the way models name them, so 131072 shows as `128K`.

### Tray icon

The app puts an icon in the Windows notification area. It turns green while a server is working, and hovering it shows each server's stats. Click it to show or hide the bar; right-click for start/stop and the settings. Windows 11 may put new icons under the **^** overflow at first; drag it onto the taskbar to keep it visible.

### Token total

**tok** counts the output tokens generated in the current chat. A coding agent sends a new request to the server for every step, so the count keeps adding across all of them. Right-click → **Reset token total** sets when it starts over:

- **When a new chat starts** (default): the count starts over when a request doesn't continue the last prompt. The app tells by how much of the last prompt the server reused from its cache: the next step of the same chat reuses nearly all of it, a different chat very little. Follow-up messages in the same chat keep adding.
- **Every request**: each request starts a new count, so an agent's count starts over at every step.
- **Only when I reset it**: never starts over on its own.

**Reset total now** (in that menu and the tray menu) sets it to zero at any time. With Strata the count uses Strata's own running total of output tokens, so short requests that start and finish between two updates are still counted.

Only one copy runs at a time. Settings are saved in `%APPDATA%\QwenTokens\config.json`. The bar closes only from **Quit**; Alt+F4 and other close requests are ignored. If something goes wrong, details are in `%APPDATA%\QwenTokens\logs\qwentokens.log`.

## Servers

**Automatic:** every 30 seconds the app looks for llama-servers running on this computer, on any port, and adds a row for each. A server it found that stops answering is removed after 30 seconds. **Find servers now** runs the search on demand.

**Servers & launchers… window** (the same list as above, one entry per port):

- **Auto-find** searches now and lists what it finds, with each model's name and context size.
- **Add server URL** pins a server so it always has a row, such as another machine on your network (`http://192.168.1.20:8080`). **Test** checks the selected port. **Remove** on a port unpins it and removes its launchers; on a launcher it removes just that launcher. Nothing changes until you press **Save**.
- **Find running servers automatically** turns the automatic search on or off.

**At launch:** `--url` pins servers (repeat it for several):

```
QwenTokens.exe --url http://127.0.0.1:8080 --url http://192.168.1.20:8080
```

## Requirements

- Windows 10 or 11 (the source also runs on macOS and Linux with Python's Tk, minus Start with Windows, auto-find on every port, and stop for servers it didn't start).
- A `llama-server` with the `/slots` endpoint enabled (on by default; `--no-slots` turns it off), or a Strata server.

## How it works

Every half second it reads each server's `/slots`, which reports, for each slot, the request's prompt size, how much of the prompt has been processed, and how many tokens have been generated. Speeds are worked out from how those numbers change. llama-server reports prompt progress in batch-sized jumps, so ppts is timed between jumps.

Auto-find lists the ports that are listening on this computer (`netstat`) and asks each one for `/slots`. Stop finds the process that owns the server's port and ends it with `taskkill /T`. Start runs the launcher's command with no window and waits for `/health` to report `ok`.

## License

MIT
