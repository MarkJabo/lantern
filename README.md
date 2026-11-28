# Lantern

A TV launcher for Moonlight on the Raspberry Pi 5. Boots straight to a controller-driven game grid, handles Bluetooth controller pairing and Tailscale sign-in on screen, and drops to the full desktop when you need it.

## Install

On a fresh **Raspberry Pi OS (64-bit)**, Lite or Desktop, with Ethernet plugged in:

```
curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
```

Or clone it and run `./install.sh` yourself.

Run it as your normal user, not with sudo. It asks for your password once, takes about 5-10 minutes, then reboots into Lantern.

Options: `--no-tailscale`, `--no-xpadneo`, `--no-autostart` (with the one-liner: `... | bash -s -- --no-tailscale`).

## Updating

- On the TV: **Power menu → Update Lantern**. It shows the installed and latest version, then downloads and installs the update and restarts the launcher.
- From a terminal: `lantern update`.
- Running the install one-liner again on a Pi that already has Lantern does the same quick update. To force a full reinstall, pass an option: `... | bash -s -- --full`.

Updates replace Lantern's own files and services. They only run apt when a new version needs a package that isn't installed yet. Your hosts, settings, Moonlight pairings and Bluetooth pairings stay. `lantern version` prints the installed version and commit.

On the gaming PC: install [Sunshine](https://app.lizardbyte.dev/Sunshine). For remote play, install Tailscale there too, using the same account.

## First run

1. **Controller.** Plug a DualSense or Xbox controller in by USB (or use a keyboard), go to Controllers, press Scan, and pair your wireless controller. If a controller that used to work stops connecting, open it and choose **Pair again**. That clears the old pairing on both sides.
2. **Host.** Go to Hosts. Your PC shows up if it's on the same network (found by mDNS or a quick scan of your subnet) or on Tailscale. Otherwise choose *Enter an address*. Lantern shows a 4-digit PIN; type it into Sunshine's web page under PIN. The screen closes as soon as the PC accepts the PIN. PCs you already paired in classic Moonlight show up on their own.
3. **Play.** Pick a game. Hold **Start + Select + L1 + R1** to leave the stream.

## Controls

| Controller | Keyboard | Action |
|---|---|---|
| D-pad / left stick | Arrows | Move |
| A / Cross | Enter | Select |
| B / Circle | Esc | Back |
| LB / RB | [ / ] | Switch tabs |
| Start | | Power menu |

## Getting out

Power menu (Start button):
- **Classic Moonlight** opens Moonlight's own interface with every setting.
- **Switch to desktop** (only if the Desktop image is installed). Use *Return to Lantern* in the app menu to come back.
- **Exit to terminal.** Type `lantern` to come back.
- **Update Lantern.** See *Updating* above.

## How it works

```
systemd ─ lantern-api      Python, 127.0.0.1:8737 (stdlib + python3-dbus/evdev)
        │                  wraps moonlight-qt, BlueZ (D-Bus), tailscale, avahi;
        │                  reads controllers from /dev/input and streams them
        │                  to the UI over Server-Sent Events
        └ lantern-session  on tty1, as your user:
             loop: cage + Chromium kiosk (the UI)
                   → UI writes an intent and closes the kiosk
                   → moonlight-qt stream runs straight on KMS (hardware HEVC)
                   → back to the UI
```

Moonlight itself is the stock package and isn't modified. That's on purpose: a reskinned fork would break every time Moonlight updates. Lantern passes your settings as command-line flags. Before passing a flag, it checks that the installed Moonlight supports it, so a Moonlight update can't break launching.

## Troubleshooting

- `lantern logs` shows the recent logs (pairing output is in `~/.local/state/lantern/pair.log`)
- `lantern restart` restarts the launcher
- Black screen or no HEVC: set Codec to H.264 in Settings, then check `~/.local/state/lantern/moonlight.log`
- No sound: check that the TV is the audio output in Classic Moonlight's settings
- Controllers drop out: with Ethernet plugged in, turn Wi-Fi off. The Pi's Wi-Fi and Bluetooth share one radio.
- Chromium troubleshooting flags (for example `--remote-debugging-port=9222`) can go in `~/.config/lantern/chromium-flags`, one per line.

## Uninstall

`lantern uninstall` removes Lantern and restores your previous boot setup. Moonlight, Tailscale and your pairings stay installed.
