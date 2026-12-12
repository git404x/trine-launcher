# trine-launcher

Modular launcher and `options.txt` manager for **Trine** / Frozenbyte games supporting **Headscale / Tailnet direct P2P**, **Pure LAN**, and **Online** modes, with boot/reload-aware firewall rules (`UDP/TCP 27300-27315`) on Linux and Windows.

## Requirements

- **Zero third-party Python packages** (`pip install` is not required; standard library only).
- **Linux:** Python **3.9+**; `tailscale` (optional if passing `--ip`); optional `run0` / `pkexec` / `sudo` + `iptables` / `nft` / `firewalld` / `ufw` for `--fw`; `Hyprland` / `Sway` / `X11` (`xdotool`) + `/dev/uinput` for `Shift+Tab` remap.
- **Windows:** Python **3.9+** (`python.org` installer or `winget install Python.Python.3.12` — uses [`trine-launcher.bat`](trine-launcher.bat) via `py.exe` even if `python` isn't on `PATH`, and ignores the Microsoft Store `WindowsApps` stub); Tailscale Windows client; Windows Defender Firewall (`--fw` prompts UAC via `netsh`).

## Install / Share

### Linux
```sh
chmod +x /path/to/trine_launcher/trine-launcher
ln -sf /path/to/trine_launcher/trine-launcher ~/.local/bin/trine-launcher
```
- **Important:** Use a **symbolic link** (`ln -s`, not a hard link `ln` or `cp`, and preserve symlinks when archiving with `tar -cf` or `zip -y`). Copied or hard-linked alone into `~/.local/bin`, it cannot locate `cli.py`.
- On NixOS, `~/.local/bin` is not in default GUI `$PATH`, so reference `/home/<user>/.local/bin/trine-launcher` in Heroic and Steam unless added to user `PATH`.
- Check all flags anytime: `trine-launcher -h` / `trine-launcher --help`.

### Windows
Extract/copy the `trine_launcher` folder anywhere (e.g. `C:\Tools\trine_launcher`) and invoke [`trine-launcher.bat`](trine-launcher.bat).
- **Why `.bat` (not `.ps1`):** Steam Launch Options and Heroic execute `.bat` natively via `cmd.exe`, whereas `.ps1` is blocked by default PowerShell `ExecutionPolicy` unless wrapped in `powershell -ExecutionPolicy Bypass -File ...`, and `.bat` is accepted by all Windows file pickers.

## Modes & Performance (`options.txt`)

| Mode | CLI Flag | Heroic Env (`TRINE_MODE`) | `options.txt` Changes | When to use |
| :--- | :--- | :--- | :--- | :--- |
| Online | `--online` *(default)* | `online` | `UseLANOnly=false`, `DisableSteamRelay=false`, `FixedLocalAddress=""` | Normal internet / public or passworded online lobby |
| Tailnet (Headscale) | `--tailnet` | `tailnet` | `UseLANOnly=false`, `DisableSteamRelay=true`, `UseFixedPortRange=true` (`27300-27315`), `FixedLocalAddress` & `FixedExternalAddress` = Tailscale IPv4, `NetworkPresetKbit=10000`, `AutoAdjustNetworkSync=false` | Playing over Tailscale/Headscale to bypass Valve/master relays |
| LAN Only | `--lan` | `lan` | Same + `UseLANOnly=true`, `UseLANLobbies=true` | Same local `/24` LAN discovery |

Original files are backed up on first touch (`options.txt.orig`) and before each launch (`options.txt.bak`).

## Usage

### 1. Heroic Games Launcher (Linux & Windows)
Both modes read `TRINE_*` Environment Variables from Heroic:

- **Recommended — Wrappers (`Settings -> Wrappers`):**
  1. Linux: add `/home/<user>/.local/bin/trine-launcher` **before** `gamerun` (`scope`).  
     Windows: add `C:\Tools\trine_launcher\trine-launcher.bat`.
  2. Add Environment Variables: `TRINE_MODE=tailnet`, `TRINE_FW=1`.
  3. Automatically restores pre-launch `options.txt` when the game exits and supports `TRINE_FW_CLOSE=1`.
- **Alternative — Before Launch Script (`Settings -> Advanced -> Before Launch Script`):**
  1. Linux: set path to `/home/<user>/.local/bin/trine-launcher`.  
     Windows: set path to `C:\Tools\trine_launcher\trine-launcher.bat`.
  2. Add `TRINE_MODE=tailnet` and `TRINE_FW=1` in Environment Variables (imported from `HEROIC_GAME_SETTINGS`).
  3. Note: does not wrap game exit, so `options.txt` stays in the selected mode until changed or launched with `--online`.

### 2. Steam Launch Options

- **Linux:**
  ```sh
  /home/<user>/.local/bin/trine-launcher --tailnet --fw -- %command%
  ```
- **Windows:**
  ```bat
  "C:\Tools\trine_launcher\trine-launcher.bat" --tailnet --fw -- %command%
  ```
- Switch `--tailnet` to `--online` (and omit `--fw`) for normal internet play, or add `--kbit 10000` with `--online` to keep the 10 Mbit preset in public lobbies:
  `trine-launcher --online --kbit 10000 -- %command%`

### 3. DroidDeck (Android PRoot) & Headscale ACLs
- **Steam Launch Options in DroidDeck** (no `$PATH` or `--fw` needed; `python3` avoids `/sdcard` `noexec`):
  ```sh
  python3 /path/to/trine_launcher/trine-launcher --tailnet --ip 100.64.0.x -- %command%
  ```
  - If Wine inside Android PRoot fails socket `bind()`, append `-s networkModule.FixedLocalAddress=`.
  - For non-Steam `"Start without Steam"` without `%command%` support, apply once with `--keep -o <prefix>/.../options.txt` from DroidDeck's desktop terminal.
- **Headscale policy (`grants`):** ensure `"udp:27300-27315"` and `"tcp:27300-27315"` are allowed between all participating tags/groups (e.g. `autogroup:member` and `tag:admin`).

### 4. Firewall Management
- `--fw` / `TRINE_FW=1`: opens `UDP/TCP 27300-27315`:
  - **Linux:** opens on `tailscale0` once per boot (or per `systemctl reload firewall`). Uses native `run0` (`trine-firewall.service`, works inside Heroic/Steam `bwrap` sandboxes) with `sudo`/`pkexec` fallback.
  - **Windows:** adds Windows Defender Firewall inbound rules (`dir=in`, scoped to `remoteip=100.64.0.0/10` on `Tailscale`) via UAC (`netsh advfirewall firewall`).
- `--fw-close` / `TRINE_FW_CLOSE=1`: removes rules (and reloads Linux firewall) automatically on game exit (wrapper/Steam mode only; single UAC prompt on Windows).
- `--fw-only`: open ports manually now and exit (PowerShell example: `& "C:\Tools\trine_launcher\trine-launcher.bat" --fw-only`).
- `--fw-reset`: remove rules and restore firewall state immediately.
- Test Linux Polkit manually: `trine-launcher --fw-reset && trine-launcher --fw-only` (clear cached auth with `run0 -K`).

### 5. EOS Overlay Hotkey Remap (`Shift+Tab -> Shift+F3`, Linux only)
- Automatically enabled in wrapper mode for Epic/EGS games (`TRINE_REMAP_OVERLAY=auto`, force/disable with `--remap-overlay` / `--no-remap-overlay`). Skipped cleanly on Windows.
- Uses Linux `evdev` observer + `/dev/uinput` virtual keyboard (no `EVIOCGRAB`, never locks input) and queries active-window focus via Hyprland IPC, Sway/i3 IPC, or X11 `xdotool`.
- On unsupported desktop environments, logs a warning and leaves `Shift+Tab` untouched unless `--remap-always` (`TRINE_REMAP_ALWAYS=1`) is set.

## Troubleshooting

- **Linux log:** `/tmp/trine-launcher.log` (`tail -n 30 /tmp/trine-launcher.log`)
- **Windows log:** `%TEMP%\trine-launcher.log` (`Get-Content "$env:TEMP\trine-launcher.log" -Tail 30`)
- Common overrides: `-g Trine2` / `TRINE_GAME=Trine2`, `-i tailscale0` / `TRINE_IFACE=tailscale0`, `--dry-run -v`.
