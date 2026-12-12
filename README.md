# trine-launcher

Modular launcher and `options.txt` manager for **Trine** / Frozenbyte games supporting **Headscale / Tailnet direct P2P**, **Pure LAN**, and **Online** modes, with boot/reload-aware temporary firewall rules (`UDP/TCP 27300-27315`) on NixOS and standard Linux distros.

## Install / Share

```sh
chmod +x /path/to/trine_launcher/trine-launcher
ln -sf /path/to/trine_launcher/trine-launcher ~/.local/bin/trine-launcher
```
- **Important:** Use a **symbolic link** (`ln -s`, not a hard link `ln` or `cp`, and preserve symlinks if zipping with `tar -cf` / `zip -y`). If copied or hard-linked alone into `~/.local/bin`, it cannot find `cli.py` alongside it.

- On NixOS, `~/.local/bin` is not in default GUI `$PATH`, so reference `/home/<user>/.local/bin/trine-launcher` (or `/home/<user>/Games/trine_launcher/trine-launcher`) in Heroic and Steam unless `~/.local/bin` is added to your user `PATH`.
- Check all options anytime: `trine-launcher -h` / `trine-launcher --help`.

## Modes & Performance (`options.txt`)

| Mode | CLI Flag | Heroic Env (`TRINE_MODE`) | `options.txt` Changes | When to use |
| :--- | :--- | :--- | :--- | :--- |
| Online | `--online` *(default)* | `online` | `UseLANOnly=false`, `DisableSteamRelay=false`, `FixedLocalAddress=""` | Normal internet / public or passworded online lobby |
| Tailnet (Headscale) | `--tailnet` | `tailnet` | `UseLANOnly=false`, `DisableSteamRelay=true`, `UseFixedPortRange=true` (`27300-27315`), `FixedLocalAddress` & `FixedExternalAddress` = `tailscale0` IPv4, `NetworkPresetKbit=10000`, `AutoAdjustNetworkSync=false` | Playing over Tailscale/Headscale to bypass Valve/master relays |
| LAN Only | `--lan` | `lan` | Same + `UseLANOnly=true`, `UseLANLobbies=true` | Local `/24` LAN discovery (also works if all peers share `100.64.0.x/24` on Tailscale) |

Original files are backed up on first touch (`options.txt.orig`) and before each launch (`options.txt.bak`).

## Usage

### 1. Heroic Games Launcher
Two integration options (both read `TRINE_*` Environment Variables from Heroic):

- **Recommended — Wrappers (`Settings -> Wrappers`):**
  1. Add `/home/<user>/.local/bin/trine-launcher` **before** `gamerun` (`scope`).
  2. Add Environment Variables: `TRINE_MODE=tailnet`, `TRINE_FW=1`.
  3. Automatically restores pre-launch `options.txt` when the game exits and supports `TRINE_FW_CLOSE=1`.
- **Alternative — Before Launch Script (`Settings -> Advanced -> Select a script to run before the game is launched`):**
  1. Set script path to `/home/<user>/.local/bin/trine-launcher`.
  2. Add `TRINE_MODE=tailnet` and `TRINE_FW=1` in Environment Variables (extracted from `HEROIC_GAME_SETTINGS`).
  3. Note: does not wrap game exit, so `options.txt` stays in the selected mode until changed/launched with `--online`.

### 2. Steam Launch Options
```sh
/home/<user>/.local/bin/trine-launcher --tailnet --fw -- %command%
```
- Omit `--tailnet --fw` or switch to `--online` for normal Steam play.
- Optionally pass `--kbit 10000` with `--online` if you want 10 Mbit preset in public lobbies:
  `trine-launcher --online --kbit 10000 -- %command%`

### 3. Firewall Management
- `--fw` / `TRINE_FW=1`: opens `UDP/TCP 27300-27315` on `tailscale0` once per boot (or per `systemctl reload firewall`). Uses native `run0` (`trine-firewall.service`, clean Polkit dialog without extra `.policy` files, works inside Heroic/Steam `bwrap` sandboxes) with `sudo`/`pkexec` fallback.
- `--fw-close` / `TRINE_FW_CLOSE=1`: removes rules and reloads the firewall automatically on game exit (wrapper/Steam mode only).
- `--fw-only`: open ports manually now and exit.
- `--fw-reset`: remove rules and reload firewall daemon back to original state immediately.
- Test Polkit manually: `trine-launcher --fw-reset && trine-launcher --fw-only` (if cached by Polkit's keep timeout, clear with `run0 -K`).

### 4. EOS Overlay Hotkey Remap (`Shift+Tab -> Shift+F3`)
- Automatically enabled in wrapper mode for Epic/EGS games (`TRINE_REMAP_OVERLAY=auto`, force/disable with `--remap-overlay` / `--no-remap-overlay`).
- Uses Linux `evdev` observer + `/dev/uinput` virtual keyboard (no `EVIOCGRAB`, never locks input) and queries active-window focus via Hyprland IPC, Sway/i3 IPC, or X11 `xdotool`.
- On unsupported desktop environments, logs a warning and leaves `Shift+Tab` untouched unless `--remap-always` (`TRINE_REMAP_ALWAYS=1`) is set.

## Troubleshooting

Logs are written to `/tmp/trine-launcher.log`:
```sh
tail -n 30 /tmp/trine-launcher.log
```
Common overrides: `-g Trine2` / `TRINE_GAME=Trine2`, `-i tailscale0` / `TRINE_IFACE=tailscale0`, `--dry-run -v`.
