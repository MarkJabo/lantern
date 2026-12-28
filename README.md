# Lantern

A TV launcher for Moonlight on the Raspberry Pi 5. Boots straight to a controller-driven game grid, pairs Bluetooth controllers on its own, turns the TV on and off over HDMI-CEC, handles Tailscale sign-in on screen, and drops to the full desktop when you need it.

## Install

On a freshly flashed **Raspberry Pi OS (64-bit)**, Lite or Desktop, with a network connection:

```
curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
```

It installs the newest [release](https://github.com/MarkJabo/lantern/releases). Or clone it and run `./install.sh` yourself.

Run it as your normal user, not with sudo. The only thing it asks for is your password. It checks the Pi first (64-bit OS, Pi model, internet, 2 GB free space) and waits if the Pi is still installing its own first-boot updates. Then it shows numbered steps, takes about 5–10 minutes, prints a summary of what it installed and anything it skipped, and restarts into Lantern after a 10-second countdown (press any key to cancel).

If something fails, it shows the relevant lines from `/var/log/lantern-install.log` and the command to run again. Running it again picks up where it stopped.

On Raspberry Pi OS trixie it also asks, first, whether to add [DualSense wave haptics](#dualsense-wave-haptics) (default no).

Options: `--no-tailscale`, `--no-xpadneo`, `--no-autostart`, `--no-reboot`, `--haptics` / `--no-haptics` (answers the haptics question) (with the one-liner: `... | bash -s -- --no-tailscale`).

On the gaming PC: install [Sunshine](https://app.lizardbyte.dev/Sunshine). For remote play, install Tailscale there too, using the same account.

## First run

The first time Lantern starts, it walks you through three steps. You can skip any of them, and run them again later from **Settings → Set up again**.

1. **Pair a controller.** Put your controller in pairing mode. If nothing else is connected, Lantern finds it and pairs it on its own. A controller or keyboard plugged in with USB works right away.
2. **Choose your gaming PC.** PCs on your network (found by mDNS or a quick scan of your subnet) and on Tailscale are listed. Or type an address.
3. **Enter this PIN on your PC.** Type the 4-digit PIN into Sunshine's web page under PIN. PCs you already paired in classic Moonlight show up on their own.

Later, a new controller in pairing mode is paired automatically when no controller or keyboard is connected. Otherwise Lantern shows a small "wants to connect" card and lets you decide. If automatic pairing fails three times in a row for the same controller, Lantern stops trying it on its own.

**Pair again** on a controller that's connected but not responding first restarts it, and only pairs it from scratch once it's in pairing mode, so choosing it by mistake never breaks a pairing that works. Every pairing step gives up within 20 seconds and says why, with one next step. A controller that connects without working (its driver didn't start) is restarted automatically, a few times with growing pauses. Bluetooth mice and keyboards pair from **Controllers → Scan** too; a mouse gets a cursor sized for the TV that hides again when you use the controller.

**Radio.** The Pi's Bluetooth shares one radio with its Wi-Fi, and USB 3 ports (the blue ones) and 2.4 GHz wireless receivers disturb the same band. The Controllers page warns about these. With a network cable connected, turn Wi-Fi off on the **Network** page. Plug receivers into a black USB 2 port, or use Bluetooth keyboards and mice instead: they share the radio without fighting it. Scanning for new devices also slows connected controllers (a DualSense's reports drop from about 90 to 15 a second), so Lantern only scans by itself when no controller is connected, and never during a game. **Scan** on the Controllers page still works any time.

**Signal strength and dropouts.** The Controllers page shows each connected controller's signal as bars and dBm, and how many dropouts it had in the last minute (gaps of 0.2 s or more in its reports, measured from the DualSense's motion sensors, which report continuously), updated every second or two. Try spots for the Pi (or its antenna) and watch both numbers: strong signal with dropouts means interference rather than distance. Three bars or more (about −70 dBm and up) is solid; below about −78 dBm controllers start to lag and drop, and the page says so. Behind the TV, in a metal case or next to USB 3 cables is where the signal usually suffers. Bluetooth LE controllers (Xbox) report real dBm. Classic Bluetooth controllers (PlayStation) report strength relative to the radio's ideal range, so their dBm is an estimate, marked ≈.

**No stuck buttons.** If a controller's link goes quiet while a button is held, Lantern lets go of the button until the controller is heard again, and then reads its real state, so a held direction can't keep scrolling by itself. (In a game, Moonlight reads the controller itself; there a dropout holds the last state until the link recovers.)

**USB Bluetooth adapter.** A USB adapter with an external antenna usually reaches farther than the Pi's built-in Bluetooth, which shares its antenna with Wi-Fi. Adapters with a Realtek RTL8761B chip (for example the TP-Link UB500 and UB500 Plus, or the ASUS USB-BT500) work with Raspberry Pi OS's kernel; their firmware is in the `firmware-realtek` package, which Raspberry Pi OS already has. Plug the adapter into a black USB 2 port and open the Controllers page: Lantern offers to use it. It switches right away, without a restart, but only once the adapter is working; the built-in radio is then powered off, not disabled, so if the adapter is unplugged or fails (also at boot), Lantern goes back to the built-in Bluetooth by itself and says so on the Controllers page. Controllers remember the radio they were paired with, so pair each one again after switching; the Controllers page lists them and ticks them off. If the adapter was ever blocked with rfkill, systemd restores that block every time it's plugged into the same port; Lantern clears the soft block on the adapter it's about to use (a hard block, from a physical switch, stays).

## Controls

Buttons on screen are shown as glyphs that match what's in your hand: PlayStation buttons for a DualSense or DualShock, Xbox buttons for everything else, and keys when only a keyboard is connected. The top bar shows one small icon per connected controller with its signal (Bluetooth controllers) and battery level; a controller that hasn't sent any input yet is dimmed.

| Xbox | PlayStation | Keyboard | Action |
|---|---|---|---|
| D-pad / left stick | D-pad / left stick | Arrows | Move |
| A | Cross | Enter | Select |
| B | Circle | Esc | Back (pressed again and again, it always ends on the Play shelf) |
| Y | Triangle | Y | Game menu (on a game): favorite, game settings, resume / quit |
| LB / RB | L1 / R1 | [ / ] | Switch tabs |
| Menu | Options | | Power menu |
| View | Create | | Pair the controller that wants to connect |
| Xbox button | PS button | | Switch the TV to Lantern |
| Hold Menu + View + LB + RB | Hold Options + Create + L1 + R1 | | Leave a game |
| | | Volume keys | Volume (also during games) |

**Back** closes what's open, then moves to the page's tab, then to the Play tab, then to the game you were on. Moving up from the top of a list goes to that page's own tab; moving down from the bottom of a list goes back to its top. Each page remembers the item you were on for 5 minutes, so coming back to it lands there.

**Players.** When two or more controllers are in use as a game starts (each pressed something in the last 2 minutes on the home screen), each one is its own player. Otherwise every controller controls player 1, so whichever controller you pick up, even one that connects mid-game, works in single-player games, which only listen to player 1. **Settings → Input → Separate players** off makes it always player 1. A controller connecting or disconnecting shows a small popup at the bottom of the home screen with its signal and battery.

## Frame rate and your TV

A stream only looks as smooth as the TV's refresh rate: a 120 fps stream on an HDMI output running at 60 Hz shows every other frame, and Moonlight counts the rest as dropped. For each game Moonlight switches the TV to a mode that fits the stream (for example 2560x1440 at 120 Hz for a 1440p, 120 fps stream) and back to the home screen's mode afterwards. Lantern reads the modes your TV offers and, when none fits a game's frame rate at its resolution, plays the game at the highest frame rate the TV can show and says so on the launch screen. **Settings → Your TV during games** shows what will happen with your settings. The Pi 5's HDMI goes up to 4K at 60 Hz, so 120 fps needs 1440p or 1080p, and many TVs only offer 120 Hz modes once their game mode or enhanced HDMI signal setting is on for that input.

New installs start with 1440p at 120 fps, 150 Mbps, HEVC with HDR, V-Sync and frame pacing off, and stereo sound (choose 5.1 surround in **Settings → Audio → Sound** if you have the speakers for it). Lantern lowers the frame rate per game if your TV can't show it. Frame pacing only applies with V-Sync on, as in Moonlight (its own settings grey it out otherwise), so Lantern greys it out too and never passes it without V-Sync. If motion feels uneven, cap the game on your PC to 60 or 120 fps: a game running at, say, 100–115 fps into a 120 Hz TV holds some frames for two refreshes, and the Pi 5 has no variable refresh rate to absorb that. Measured on a Pi 5, frame pacing makes no difference there either way (Moonlight has no V-Sync timing source on the Pi's display path), so it's best left off.

## Per-game settings

On a game, press Y / Triangle and choose **Game settings** to set resolution, frame rate, bitrate, HDR, V-Sync and frame pacing for that game only. Anything left on *Default* follows your main settings. Games with their own settings get a small badge. Lantern warns you when a choice is more than the Pi 5 can decode in hardware (for example 4K above 60 fps, or AV1). These settings are stored on the Pi in `~/.config/lantern/profiles.json`.

## DualSense wave haptics

Games that use a PS5 controller's haptics and speaker on PC (instead of plain rumble) can play them on the Pi too, over Bluetooth or a USB cable.

- **Pi:** answer yes when the installer asks, or run `lantern haptics on` later (`off` removes it, `status` shows it). It adds a second Moonlight, Nonary's [moonlight-qt](https://github.com/Nonary/moonlight-qt) with Lantern's fixes, a few MB, in `/opt/moonlight-haptics`. Raspberry Pi OS trixie only.
- **PC:** [Vibepollo](https://github.com/Nonary/Vibepollo) 2.24.34 or newer, with its optional *DualSense USB audio and haptics* component. Vibepollo checks for it only when it starts, so restart it after installing.
- **Per game:** in **Game settings**, set **Moonlight build** to **Haptics test**. Every game starts on **Standard**, the normal Moonlight. The row only appears when the haptics build is installed.

Bluetooth plays the haptics at 3 kHz in 8 bits, the controller's own Bluetooth format, with the speaker in the same reports. USB plays them through the controller's 4-channel sound card. Plugging in the cable mid-game moves the controller to USB in about 5 seconds, and unplugging moves it back. Haptics play at the strength the game sends; Vibepollo's *DualSense haptics strength* (default 1) makes them stronger.

Known limits, on the PC's side ([Vibepollo#923](https://github.com/Nonary/Vibepollo/issues/923)): about 6% of the speaker audio is lost before it reaches the Pi (Lantern fills the gaps, so it can sound a little crackly), and haptics arrive in bursts about every 170 ms, which adds delay. With the component installed, games on **Standard** that use haptics on PC get no vibration at all, because they send haptics instead of rumble. Use Haptics test for those games, or set the game's own *DualSense waveform haptics* option in Vibepollo to off.

## Games on the home screen

- **Running games.** If a game is still running on the PC (you left the stream, or started it elsewhere), its tile says *Running* and the top of the screen says so, with **Resume** and **Quit game**. Quitting asks first. Starting a different game while one runs asks whether to quit the running one.
- **Game art.** Each game shows the cover your PC has for it. If the PC only has a placeholder, Lantern looks for the game's vertical cover on Steam and then, if you add a free key, on SteamGridDB (**Settings → More → SteamGridDB key**; get one at steamgriddb.com under Preferences → API). The key is stored only on the Pi, in `~/.config/lantern/secrets.json`. Covers are cached in `~/.cache/lantern/art`. Games without a cover get generated art. Turn lookups off with **Download game art**, or look everything up again with **Settings → More → Refresh game art**.
- **Sorting and favorites.** The Sort chip above the games switches between Recently played, Most played, Recently added, A–Z and Z–A (also in Settings). *Recently added* is when Lantern first saw the game in the PC's list; games that were there before keep the PC's own order. Mark favorites from the game menu (Y / Triangle); they always come first, with a star. The game moves to the front, but your place on the shelf stays where it was. The **All** and **★ Favorites** chips above the shelf show every game or only favorites, and Lantern opens to the view you chose last. Play counts and last-played times are kept on the Pi only, in `~/.config/lantern/library.json`.
- **Genre rows** (Settings → Home screen, on by default). Under the main shelf, rows of games by genre (Action, RPG, Indie…), like a streaming service's home screen. Up and down move between rows; left and right stay in a row. Genres come from Steam's public store data, looked up once per game and cached on the Pi (`~/.cache/lantern/art/genres.json`). Games Steam doesn't know stay in the main row only.
- **Refresh.** The Refresh chip after Sort asks the PC for its game list again, for games added or removed in Sunshine since the shelf loaded.
- **Mouse.** A Bluetooth or USB mouse works too: hovering a game or row selects it, clicking opens it, the wheel or a click-and-drag scrolls the games (a drag never starts a game), and right-click or the mouse's back button goes back.
- **Interface size** (Settings): standard, large (default) or larger text and buttons.
- **Clock** (Settings): 12-hour (default) or 24-hour.
- **Reduce motion** (Settings, off by default) stops the slow glow behind the home screen and the drifting colours on the focused tile. Both pause on their own while Lantern sleeps or a game is streaming.

When you come back from a game, focus lands on the game you just left.

## Sound

- **Volume.** If your soundbar or receiver on the TV's HDMI ARC port takes HDMI-CEC volume commands, Lantern turns it up and down the way a streaming box does, reads back the level it reports, and keeps the Pi's own HDMI output at 100%. Otherwise it sets the Pi's HDMI output. Change it in **Settings → Audio → Volume**, from the **Volume** row at the top of the Power menu, or with a keyboard's volume and mute keys, which work during games too and never reach your PC. A small indicator shows the level on the home screen. Any Pi audio output Lantern hasn't seen before starts at 100% (PipeWire starts new ones lower); after that its level is yours. A soundbar that has answered over CEC once is remembered, so if it's asleep or slow to answer after a restart, volume stays on the soundbar instead of moving to the Pi's output.
- **Sound** (Settings → Audio). One choice, and Lantern only offers what your TV says it can play (from its HDMI EDID):
  - **Stereo:** two channels, with the least delay.
  - **5.1 surround:** every speaker of your sound system. Many TVs take plain PCM only in stereo and pass 5.1 on only as Dolby Digital, so the Pi encodes it (ALSA's a52 plugin, ffmpeg's AC-3 encoder, 640 kbps) and sends it over HDMI as a bitstream. That adds about 0.05 s of audio delay (a virtual 5.1 sink in PipeWire feeds the encoder with a 48 ms buffer, at real-time priority so a busy Pi doesn't interrupt it). Games see a 7.1 speaker setup, because some only offer surround then; the Pi folds it into 5.1 (the side channels join the rears, 3 dB down) without any other processing. If the encoder doesn't start, the game plays in stereo instead of silently.
  - **7.1 surround (PCM):** only on receivers that take 8 channels of uncompressed sound.
- **No crackle.** In every Sound setting, Moonlight's audio threads run at real-time priority (`lantern_rt`, started by the session next to Moonlight). At ordinary priority a busy Pi sometimes made them miss their turn of a few milliseconds, and each miss left a tiny gap: a faint crackle, plainest in quiet music and speech, that grew over a long session. Priority changes no buffers, so it adds no delay. `moonlight.log` says when it's set (`lantern-rt` lines).
- **Speaker test** (Settings → Audio). A tone from each speaker in turn, for stereo, 5.1 or 7.1, with what your TV says it accepts (from its HDMI EDID): how many channels of PCM, and Dolby Digital or DTS. With Dolby Digital on, 5.1 plays the same way games do. If both rear speakers play a tone meant for one of them, the sound system is spreading the surround channels itself (a surround or upmix mode); the Pi sends them separately.
- **UI sounds.** Soft, short tones when you move, select, go back, open a menu, start a game, and when a controller connects or disconnects, synthesized in the browser (no sound files). Holding a direction thins them out and turns them down instead of rattling. They never play during a game or while Lantern sleeps. **Settings → Sounds** turns them on or off and sets their volume and style (Warm wood, Soft glass or Muted synth); **Settings → More → UI sounds** plays every sound so you can choose.

## TV, sleep and wake

- **HDMI-CEC.** Lantern registers as a playback device and uses whichever HDMI port has the TV on it. Picking up a controller while Lantern is asleep (pressing a button, or turning it on) turns the TV on and switches it to Lantern. So does the Xbox / PS button whenever the TV isn't showing Lantern, including during a game: if someone switched the TV to another input, any controller button brings it back to the game, and the press still reaches the game. When the TV already shows Lantern, no CEC command is sent. A controller that connects while Lantern is awake doesn't take over the TV. Lantern follows which input the TV shows from what's announced on the CEC bus, and answers the TV choosing its input (and asking who's on screen) with Active Source, the way playback devices do, so the TV sends its remote's keys to Lantern. It only answers while someone is using Lantern and the TV itself has said it shows Lantern: never while the TV is just waking up on its last input, never in the moments after another device claims the TV, and never from a guess. While the screensaver shows or Lantern is asleep it never claims the TV at all, so another device turning on (an Apple TV or game console woken with its own remote) always wins. Lantern answers the TV's power-status questions. It asks for playback address 8, though the kernel may still give it 4 if a streaming box that usually holds 4 is asleep as Lantern starts (logged); Lantern tells its own messages apart by HDMI address, so that box still wins. The full rules, case by case, are in [docs/cec-behavior.md](docs/cec-behavior.md); `tests/test_cec_spec.py` checks each case on a simulated CEC bus.
- **When Lantern may turn the TV on.** Only for a real press (a controller button, a keyboard key, a controller being turned on) or something you chose in the menus. Never when Lantern starts, updates or rolls back, after a reboot or a launcher restart (controllers already connected then don't count), when the TV's HDMI connection drops and returns, when a controller's link drops and comes straight back (Bluetooth, USB or a wireless dongle), for a volume key, or on a timer. Sleep survives restarts and reboots. While asleep, only presses Lantern reads from a controller or keyboard itself count, and nothing the browser reports. The TV or soundbar remote never turns the TV on or switches it (turning the TV on with its own remote is the TV's business); its keys only wake Lantern when the TV says it's on and showing Lantern. When the TV switches to Lantern's input, Lantern wakes up too, without sending anything. If Lantern ever finds itself awake with nobody using it, it goes back to sleep after 3 minutes. Every CEC power or input command is logged with its reason (`lantern logs`), and the system log survives reboots. Check the status in **Settings → TV connection**. CEC must be turned on in the TV's own settings (often under a brand name like Anynet+, Bravia Sync or SimpLink).
- **Screensaver** (Settings, default 5 minutes): the home screen fades into soft, dim light that travels across the whole screen and slowly changes colour, with nothing else on top (no clock, no popups), so nothing stays in one place long enough to burn in. It's the only idle picture: Lantern has no separate sleep screen. Never during a game.
- **Sleep** (Power menu, or after the idle time in Settings, default 20 minutes): turns the TV off, dims Lantern and pauses background work. With **Turn off all HDMI devices on sleep** (default on), the standby goes to every HDMI device, so a soundbar on ARC turns off too, and it's asked to come back on when Lantern wakes. Idle time only counts on the home screen, never during a game. Idle sleep only turns the TV off if Lantern turned it on (or the TV reports Lantern as its input) and nobody has touched the TV since: no input switch, no TV remote. Otherwise the screensaver keeps running, so it never turns off a TV someone is using for something else. **Sleep** from the Power menu and the sleep timer always turn everything off. Turning the TV off with its own remote puts Lantern to sleep too. Any button wakes it, and that press doesn't do anything else.
- **Idle controllers** (Settings → Input): a Bluetooth controller nobody has touched for 10 minutes on the home screen is turned off, to save its battery. Its PS or Xbox button turns it back on, which wakes the TV and switches it to Lantern. During games this is off by default (it can be 30 or 60 minutes), so a movie or a long cutscene never ends with a "controller disconnected" message.
- **Sleep timer** (Power menu): 30–120 minutes, shown as a countdown in the top bar. It runs during games too: when it's up, the stream ends (the game keeps running on the PC unless *Close the game on the PC when you leave* is on) and Lantern sleeps.
- **Bluetooth scanning** shares the Pi's radio with connected controllers (while it scans, a DualSense's reports drop from ~88/s to ~15/s). So Lantern never scans during a game, doesn't scan in the background while a controller is connected, and only scans often when no controller is connected.
- **Wake-on-LAN.** Lantern remembers each PC's network card while the PC is on, and wakes the selected PC when Lantern wakes. Offline PCs have a **Wake PC** button. It only works on your home network, not over Tailscale, and the PC needs Wake-on-LAN turned on in its BIOS and network adapter settings.

## Updating

- On the TV: **Power menu → Update Lantern**. It shows the installed and latest version, then downloads and installs the update and restarts the launcher.
- From a terminal: `lantern update` (it waits for you to leave a game; `--force` skips that).
- Running the install one-liner again on a Pi that already has Lantern does the same quick update. To force a full reinstall, pass an option: `... | bash -s -- --full`.
- **Automatic updates** (Settings, on by default): Lantern checks at startup and every 6 hours, and shows *Update available* in the top bar. It installs an update only while nobody is using it: while it's asleep, or, with sleep set to Off, after 2 hours with nobody touching it (on the home screen or the screensaver, never during a game; it comes back to the screensaver afterwards and sends nothing to the TV). It tries each version once a day at most.
- **Releases only.** Installs and updates follow the newest [release](https://github.com/MarkJabo/lantern/releases), never unfinished work, and only ever move forward to a newer release. To try unreleased changes on one Pi: `lantern channel main` (or another branch name), then `lantern update`. `lantern channel stable` goes back to releases from the next one on. `lantern channel` shows the current choice.
- **Moonlight updates** (Settings → Updates → *Update Moonlight automatically*, on by default). Lantern checks Moonlight's own package source once a week and installs a new version a week after it first sees it, under the same quiet-time rules, while the PC answers. Right after installing, it checks the new version: it starts, still accepts every option Lantern passes, and lists the PC's games. If a check fails, the version you had goes straight back. During your next games, two real failures in a row (an error exit, or no picture at all) also put the previous version back. Quitting a game yourself never counts, however soon you quit, and neither does a game started while the PC wasn't answering. A version that was put back is held (`apt-mark hold`) and never tried again; **Power menu → Moonlight** shows the versions and lets Moonlight update again.

Updates replace Lantern's own files and services, and only run apt when a new version needs a package that isn't installed yet. The previous version is kept in `/opt/lantern.prev`. If the new version doesn't come up healthy within 60 seconds (the API answers and the launcher screen loads), Lantern rolls back to it on its own. Every update is logged to `/var/log/lantern-update.log`. Your PCs, settings and pairings stay. `lantern version` prints the installed version, commit and channel. Moonlight's update notes are in `lantern logs` (`moonlight update:` lines), and how each game ended is in `~/.local/state/lantern/streams.jsonl`.

## Getting out

Power menu (Menu / Options button):
- **Sleep** and **Sleep timer.** See above.
- **Switch to desktop** (only if the Desktop image is installed). Use *Return to Lantern* in the app menu to come back.
- **Exit to terminal.** Type `lantern` to come back.
- **Shut down.** A controller can't wake the Pi from this. Unplug it and plug it back in.

Moonlight's own interface, with every setting, is in **Settings → More → Open classic Moonlight**.

## How it works

```
systemd ─ lantern-api      Python, 127.0.0.1:8737 (stdlib + python3-dbus/evdev)
        │                  wraps moonlight-qt, BlueZ (D-Bus), cec-ctl, tailscale,
        │                  avahi; reads controllers from /dev/input and streams
        │                  them to the UI over Server-Sent Events
        └ lantern-session  on tty1, as your user:
             loop: cage + Chromium kiosk (the UI)
                   → UI writes an intent and closes the kiosk
                   → Lantern's background colour on the framebuffer
                   → moonlight-qt stream runs straight on KMS (hardware HEVC)
                     (through lantern-surround for Dolby Digital 5.1;
                     lantern_rt raises its audio threads' priority)
                   → background colour, back to the UI
```

To make starting a game quicker, Lantern asks the PC to start it (the same request Moonlight makes, with your settings) while the launcher hands over, so Moonlight only has to resume it.

Moonlight itself is the stock package and isn't modified. That's on purpose: a reskinned fork would break every time Moonlight updates. Lantern passes your settings as command-line flags. Before passing a flag, it checks that the installed Moonlight supports it, so a Moonlight update can't break launching. Moonlight's own screens (the *Starting…* screen) get Lantern's font and amber accent through Qt's standard style settings; their background is Moonlight's. Xbox controllers reach games through their kernel driver (xpadneo for Bluetooth), not SDL's HIDAPI driver: Moonlight's udev rule opens xpadneo's raw HID device, which SDL would otherwise claim as a wired Xbox 360 pad and read nothing from.

Everything personal stays on the Pi: PCs, settings and per-game settings in `~/.config/lantern`, logs in `~/.local/state/lantern`.

## Troubleshooting

- `lantern logs` shows the recent logs (pairing output is in `~/.local/state/lantern/pair.log`)
- `lantern restart` restarts the launcher
- Memory: Lantern's service normally uses 25–60 MB. It restarts itself above 200 MB on the home screen, or above 400 MB at any time; a running game isn't affected (Moonlight is a separate service). `lantern logs` says when that happens.
- Sound dropped out in a game with **Dolby Digital 5.1**: each dropout is logged with its time in `~/.local/state/lantern/moonlight.log` (`lantern-surround` lines). If sound doesn't come back, leave the game and resume it.
- The TV switches inputs on its own, or another device's remote can't switch it: `~/.local/state/lantern/cec.log` has every HDMI-CEC message Lantern heard or sent, with times to the millisecond (`HEARD`, `SENT`, `EVENT`). The Pi hears broadcasts (a device claiming the screen, the TV changing inputs, standby) and messages to Lantern, but not messages between two other devices.
- Install problems: `/var/log/lantern-install.log`. Update problems: `/var/log/lantern-update.log`
- Black screen or no HEVC: set Video codec to H.264 in Settings, then check `~/.local/state/lantern/moonlight.log`
- No sound: check that the TV is the audio output in classic Moonlight's settings (Settings → More)
- No sound in games with **Dolby Digital 5.1**: set Sound to Stereo, and look for `lantern-surround` lines in `~/.local/state/lantern/moonlight.log`. The TV needs to list Dolby Digital 5.1 (the Speaker test shows what it lists).
- Controller works on the home screen but not in games, on a Vibepollo PC (Steam may show a USB DualSense for a moment): if the host has its optional *DualSense USB audio and haptics* component installed, Vibepollo's DualSense emulation (automatic `vhf` and also `vhf_ds5`) goes through that component's USB device. When that device's audio endpoint doesn't appear in time, Vibepollo removes it and creates no controller at all (its log says *Composite DualSense did not enumerate both HID and a four-channel audio endpoint*). A cause seen in practice: an old DualSense speaker endpoint that Windows saved as disabled. Remove the old, non-present DualSense devices (`pnputil /enum-devices /disconnected`, then `pnputil /remove-device` for each `VID_054C&PID_0CE6` entry), and Windows creates a fresh endpoint the next time. If you don't want [wave haptics](#dualsense-wave-haptics), disable *USBip 3.X Emulated Host Controller* in the PC's Device Manager instead, and set the gamepad type to *Vibepollo Virtual Gamepad (automatic)* (`gamepad = vhf`). Either way, restart Vibepollo afterwards.
- A DualSense connected over Bluetooth does nothing after you plug it in by USB: Linux refuses the USB copy of a controller that's still connected over Bluetooth, while the controller moves its input to the cable. The installer adds `/etc/udev/rules.d/71-lantern-dualsense-handoff.rules`, which drops the Bluetooth link and attaches the USB side (`journalctl -t lantern-ds-usb-handoff` shows it working).
- DualSense adaptive triggers in games, on a Vibepollo PC. A setup known to work with stock Moonlight on the Pi:
  - Vibepollo 2.23.6.
  - Emulated gamepad type *Vibepollo Virtual Gamepad (automatic)*, which is `gamepad = vhf` in `sunshine.conf`. The two *Emulate a DS4* options don't matter in this mode.
  - The optional *DualSense USB audio and haptics* component not installed. Its log says *DualSense USB/audio transport is not installed*.
  - In Steam: Settings → Controller → *PlayStation controller support* set to *Enabled in games w/o support*. With *Always enabled*, Steam Input takes over the controller and games see an Xbox pad without adaptive triggers; a game's own Steam Input setting (its Properties → Controller) overrides this.
  - Plain *Automatic* gives a DualShock 4, which has no adaptive triggers.

  After updating Vibepollo, check two things:
  - The gamepad type still says Vibepollo Virtual Gamepad (automatic).
  - The newest `config/logs/sunshine-*.log` contains *VHF gamepad 0 created as a DualSense controller* once a game starts.

  For a game that only accepts Xbox controllers, set that application's own Gamepad option in Vibepollo to an Xbox Series pad instead of changing the global type.
- Volume keys change the PC's volume during a game: the input bridge needs `/dev/uinput` (the installer adds `/etc/udev/rules.d/60-lantern-uinput.rules`); `lantern logs` says when it can't hold the keys back.
- Controllers drop out: with a network cable plugged in, turn Wi-Fi off. The Pi's Wi-Fi and Bluetooth share one radio. Watch the signal bars on the Controllers page while you move the Pi, or use a USB Bluetooth adapter.
- Half the frames "dropped due to network jitter" at 120 fps: the TV was at 60 Hz. Check **Settings → Your TV during games**, and turn on the TV's game mode or enhanced HDMI signal setting for the Pi's input.
- The TV doesn't turn on or off: check **Settings → TV connection**, and turn on CEC in the TV's settings
- Chromium troubleshooting flags (for example `--remote-debugging-port=9222`) can go in `~/.config/lantern/chromium-flags`, one per line. Environment for the kiosk compositor (wlroots variables, or `CAGE_ARGS`) can go in `~/.config/lantern/cage.env`, in shell syntax.

## Credits

Button and controller glyphs: [Input Prompts](https://kenney.nl/assets/input-prompts) by Kenney (CC0), in `ui/glyphs` with its license.

## Development

`python3 -m unittest discover tests` runs the unit tests (no hardware needed). `LANTERN_MOCK=1 python3 lib/lantern-api.py` runs the API without any of the hardware tools, for UI work on another computer. Point `LANTERN_CONF` and `LANTERN_STATE` at a folder outside the repo (or at `./.dev/`, which is ignored by git).

## Uninstall

`lantern uninstall` removes Lantern and restores your previous boot setup. Moonlight, Tailscale, your pairings and your settings stay.
