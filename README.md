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

On the gaming PC: install [Sunshine](https://app.lizardbyte.dev/Sunshine). For remote play, install Tailscale there too, using the same account.

## First run

1. **Controller.** Plug a DualSense or Xbox controller in by USB (or use a keyboard), go to Controllers, press Scan, and pair your wireless controller.
2. **Host.** Go to Hosts. Your PC shows up if it's on the same network or on Tailscale. Otherwise choose *Enter an address*. Lantern shows a 4-digit PIN; type it into Sunshine's web page under PIN.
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

## How it works

```
systemd ─ lantern-api      Python, stdlib only, 127.0.0.1:8737
        │                  wraps moonlight-qt, bluetoothctl, tailscale, avahi
        └ lantern-session  on tty1, as your user:
             loop: cage + Chromium kiosk (the UI)
                   → UI writes an intent and closes the kiosk
                   → moonlight-qt stream runs straight on KMS (hardware HEVC)
                   → back to the UI
```

Moonlight itself is the stock package and isn't modified. That's on purpose: a reskinned fork would break every time Moonlight updates. Lantern passes your settings as command-line flags. Before passing a flag, it checks that the installed Moonlight supports it, so a Moonlight update can't break launching.

## Troubleshooting

- `lantern logs` shows the recent logs
- `lantern restart` restarts the launcher
- Black screen or no HEVC: set Codec to H.264 in Settings, then check `~/.local/state/lantern/moonlight.log`
- No sound: check that the TV is the audio output in Classic Moonlight's settings

## Uninstall

`lantern uninstall` removes Lantern and restores your previous boot setup. Moonlight, Tailscale and your pairings stay installed.
