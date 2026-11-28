# Lantern

A TV launcher for Moonlight on the Raspberry Pi 5. Boots straight to a controller-driven game grid, pairs Bluetooth controllers on its own, turns the TV on and off over HDMI-CEC, handles Tailscale sign-in on screen, and drops to the full desktop when you need it.

## Install

On a freshly flashed **Raspberry Pi OS (64-bit)**, Lite or Desktop, with a network connection:

```
curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
```

Or clone it and run `./install.sh` yourself.

Run it as your normal user, not with sudo. The only thing it asks for is your password. It checks the Pi first (64-bit OS, Pi model, internet, 2 GB free space) and waits if the Pi is still installing its own first-boot updates. Then it shows numbered steps, takes about 5–10 minutes, prints a summary of what it installed and anything it skipped, and restarts into Lantern after a 10-second countdown (press any key to cancel).

If something fails, it shows the relevant lines from `/var/log/lantern-install.log` and the command to run again. Running it again picks up where it stopped.

Options: `--no-tailscale`, `--no-xpadneo`, `--no-autostart`, `--no-reboot` (with the one-liner: `... | bash -s -- --no-tailscale`).

On the gaming PC: install [Sunshine](https://app.lizardbyte.dev/Sunshine). For remote play, install Tailscale there too, using the same account.

## First run

The first time Lantern starts, it walks you through three steps. You can skip any of them, and run them again later from **Settings → Set up again**.

1. **Pair a controller.** Put your controller in pairing mode. If nothing else is connected, Lantern finds it and pairs it on its own. A controller or keyboard plugged in with USB works right away.
2. **Choose your gaming PC.** PCs on your network (found by mDNS or a quick scan of your subnet) and on Tailscale are listed. Or type an address.
3. **Enter this PIN on your PC.** Type the 4-digit PIN into Sunshine's web page under PIN. PCs you already paired in classic Moonlight show up on their own.

Later, a new controller in pairing mode is paired automatically when no controller or keyboard is connected. Otherwise Lantern shows a small "wants to connect" card and lets you decide. If automatic pairing fails three times in a row for the same controller, Lantern stops trying it on its own.

## Controls

Button names on screen follow your controller: PlayStation names for a DualSense or DualShock, Xbox names for everything else.

| Xbox | PlayStation | Keyboard | Action |
|---|---|---|---|
| D-pad / left stick | D-pad / left stick | Arrows | Move |
| A | Cross | Enter | Select |
| B | Circle | Esc | Back |
| Hold A, or Y | Hold Cross, or Triangle | Y | Game settings (on a game) |
| LB / RB | L1 / R1 | [ / ] | Switch tabs |
| Menu | Options | | Power menu |
| View | Create | | Pair the controller that wants to connect |
| Xbox button | PS button | | Switch the TV to Lantern |
| Hold Menu + View + LB + RB | Hold Options + Create + L1 + R1 | | Leave a game |

## Per-game settings

On a game, hold A (or press Y / Triangle) to set resolution, frame rate, bitrate and HDR for that game only. Anything left on *Default* follows your main settings. Games with their own settings get a small badge. Lantern warns you when a choice is more than the Pi 5 can decode in hardware (for example 4K above 60 fps, or AV1). These settings are stored on the Pi in `~/.config/lantern/profiles.json`.

## TV, sleep and wake

- **HDMI-CEC.** Lantern registers as a playback device and uses whichever HDMI port has the TV on it. Picking up a controller while Lantern is asleep turns the TV on and switches it to Lantern. So does the Xbox / PS button at any time. A controller that connects while Lantern is awake doesn't take over the TV. Check the status in **Settings → TV connection**. CEC must be turned on in the TV's own settings (often under a brand name like Anynet+, Bravia Sync or SimpLink).
- **Screensaver** (Settings, default 5 minutes): the home screen fades into slowly drifting light. Never during a game.
- **Sleep** (Power menu, or after the idle time in Settings, default 20 minutes): turns the TV off, dims Lantern and pauses background work. With **Turn off all HDMI devices on sleep** (default on), the standby goes to every HDMI device, so a soundbar on ARC turns off too, and it's asked to come back on when Lantern wakes. Idle time only counts on the home screen, never during a game. If the TV is clearly showing another device, idle sleep leaves it on. Turning the TV off with its own remote puts Lantern to sleep too. Any button wakes it, and that press doesn't do anything else.
- **Sleep timer** (Power menu): 30–120 minutes, shown as a countdown in the top bar. It runs during games too: when it's up, the stream ends (the game keeps running on the PC unless *Close the game on the PC when you leave* is on) and Lantern sleeps.
- **Bluetooth scanning** shares the Pi's radio with connected controllers (while it scans, a DualSense's reports drop from ~88/s to ~15/s). So Lantern never scans during a game, doesn't scan in the background while a controller is connected (except gently on the Controllers page and the setup screen), and only scans often when no controller is connected.
- **Wake-on-LAN.** Lantern remembers each PC's network card while the PC is on, and wakes the selected PC when Lantern wakes. Offline PCs have a **Wake PC** button. It only works on your home network, not over Tailscale, and the PC needs Wake-on-LAN turned on in its BIOS and network adapter settings.

## Updating

- On the TV: **Power menu → Update Lantern**. It shows the installed and latest version, then downloads and installs the update and restarts the launcher.
- From a terminal: `lantern update`.
- Running the install one-liner again on a Pi that already has Lantern does the same quick update. To force a full reinstall, pass an option: `... | bash -s -- --full`.
- **Automatic updates** (Settings, on by default): Lantern checks at startup and every 6 hours, shows *Update available* in the top bar, and installs updates only while it's asleep.

Updates replace Lantern's own files and services, and only run apt when a new version needs a package that isn't installed yet. The previous version is kept in `/opt/lantern.prev`. If the new version doesn't come up healthy within 60 seconds (the API answers and the launcher screen loads), Lantern rolls back to it on its own. Every update is logged to `/var/log/lantern-update.log`. Your PCs, settings and pairings stay. `lantern version` prints the installed version and commit.

## Getting out

Power menu (Menu / Options button):
- **Sleep** and **Sleep timer.** See above.
- **Classic Moonlight** opens Moonlight's own interface with every setting.
- **Switch to desktop** (only if the Desktop image is installed). Use *Return to Lantern* in the app menu to come back.
- **Exit to terminal.** Type `lantern` to come back.
- **Shut down.** A controller can't wake the Pi from this. Unplug it and plug it back in.

## How it works

```
systemd ─ lantern-api      Python, 127.0.0.1:8737 (stdlib + python3-dbus/evdev)
        │                  wraps moonlight-qt, BlueZ (D-Bus), cec-ctl, tailscale,
        │                  avahi; reads controllers from /dev/input and streams
        │                  them to the UI over Server-Sent Events
        └ lantern-session  on tty1, as your user:
             loop: cage + Chromium kiosk (the UI)
                   → UI writes an intent and closes the kiosk
                   → moonlight-qt stream runs straight on KMS (hardware HEVC)
                   → back to the UI
```

Moonlight itself is the stock package and isn't modified. That's on purpose: a reskinned fork would break every time Moonlight updates. Lantern passes your settings as command-line flags. Before passing a flag, it checks that the installed Moonlight supports it, so a Moonlight update can't break launching.

Everything personal stays on the Pi: PCs, settings and per-game settings in `~/.config/lantern`, logs in `~/.local/state/lantern`.

## Troubleshooting

- `lantern logs` shows the recent logs (pairing output is in `~/.local/state/lantern/pair.log`)
- `lantern restart` restarts the launcher
- Install problems: `/var/log/lantern-install.log`. Update problems: `/var/log/lantern-update.log`
- Black screen or no HEVC: set Video codec to H.264 in Settings, then check `~/.local/state/lantern/moonlight.log`
- No sound: check that the TV is the audio output in Classic Moonlight's settings
- Controllers drop out: with a network cable plugged in, turn Wi-Fi off. The Pi's Wi-Fi and Bluetooth share one radio.
- The TV doesn't turn on or off: check **Settings → TV connection**, and turn on CEC in the TV's settings
- Chromium troubleshooting flags (for example `--remote-debugging-port=9222`) can go in `~/.config/lantern/chromium-flags`, one per line.

## Development

`python3 -m unittest discover tests` runs the unit tests (no hardware needed). `LANTERN_MOCK=1 python3 lib/lantern-api.py` runs the API without any of the hardware tools, for UI work on another computer. Point `LANTERN_CONF` and `LANTERN_STATE` at a folder outside the repo (or at `./.dev/`, which is ignored by git).

## Uninstall

`lantern uninstall` removes Lantern and restores your previous boot setup. Moonlight, Tailscale, your pairings and your settings stay.
