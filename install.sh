#!/bin/bash
# Lantern installer: turns a Raspberry Pi 5 into a Moonlight game-streaming box.
#
#   ./install.sh                 everything (recommended)
#   ./install.sh --no-tailscale  skip Tailscale
#   ./install.sh --no-xpadneo    skip the improved Xbox controller driver
#   ./install.sh --no-autostart  install, but don't boot into Lantern
#   ./install.sh --no-reboot     don't restart at the end
#   ./install.sh --haptics       add DualSense wave haptics without asking
#   ./install.sh --no-haptics    don't add them, and don't ask
#   ./install.sh --update        quick update of an existing install: files,
#                                services and config only (plus any newly
#                                required packages), then restart Lantern
#
# Run as your normal user (not with sudo). The only thing it asks for is your
# password, once. Safe to run again at any time, including after a failure:
# finished steps are skipped or redone harmlessly.
set -Eeuo pipefail

TAILSCALE=1; XPADNEO=1; AUTOSTART=1; REBOOT=1; MODE=full; HAPTICS=ask
for a in "$@"; do
  case "$a" in
    --no-tailscale) TAILSCALE=0 ;;
    --no-xpadneo) XPADNEO=0 ;;
    --no-autostart) AUTOSTART=0 ;;
    --no-reboot) REBOOT=0 ;;
    --haptics) HAPTICS=1 ;;
    --no-haptics) HAPTICS=0 ;;
    --update) MODE=update ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Unknown option: $a (see ./install.sh --help)"; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/lantern
LOG=/var/log/lantern-install.log
RETRY="curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash"
APT_OPTS=(-y -qq -o DPkg::Lock::Timeout=900 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

amber=$'\e[38;5;215m'; dim=$'\e[2m'; bold=$'\e[1m'; red=$'\e[31m'; green=$'\e[32m'; off=$'\e[0m'
if [ ! -t 1 ]; then amber=""; dim=""; bold=""; red=""; green=""; off=""; fi
exec 3>&1  # the terminal; step output itself goes to the log
note() { echo "  ${dim}$*${off}" >&3; echo "note: $*" >>"$LOG" 2>/dev/null || true; }
warn() { echo "  ${red}!${off} $*" >&3; echo "warning: $*" >>"$LOG" 2>/dev/null || true; }
die() { echo >&3; echo "${red}✕${off} ${bold}$1${off}" >&3; shift; for l in "$@"; do echo "  $l" >&3; done; exit 1; }

INSTALLED=(); SKIPPED=()

# ------------------------------------------------------------------ who runs this
# `lantern update` runs this as root (through lantern-priv) with LANTERN_USER
# set. Everyone else runs it as themselves and we use sudo.
if [ "$(id -u)" -eq 0 ]; then
  if [ "$MODE" != update ] || [ -z "${LANTERN_USER:-}" ]; then
    echo "Run this as your normal user, not with sudo: ./install.sh"; exit 1
  fi
  USER_NAME="$LANTERN_USER"
  as_root() { "$@"; }
else
  USER_NAME="$(id -un)"
  as_root() { sudo "$@"; }
fi

# ------------------------------------------------------------------ steps
if [ "$MODE" = full ]; then
  STEP_TOTAL=$((6 + XPADNEO + TAILSCALE))
else
  STEP_TOTAL=3
fi
STEP_N=0; CURRENT=""
run_step() {
  local title="$1"; shift
  STEP_N=$((STEP_N + 1)); CURRENT="$title"
  echo "${amber}[$STEP_N/$STEP_TOTAL]${off} ${bold}$title…${off}" >&3
  echo "=== [$STEP_N/$STEP_TOTAL] $title  ($(date '+%F %T'))" >>"$LOG"
  "$@" >>"$LOG" 2>&1 </dev/null
}

on_error() {
  local code=$?
  trap - ERR
  echo >&3
  echo "${red}✕${off} ${bold}${CURRENT:-Setup} failed.${off} Nothing is half-broken: run the installer again and it picks up where it stopped." >&3
  if [ -s "$LOG" ]; then
    echo "  Last lines of $LOG:" >&3
    grep -vE '^\s*$|^(Get|Hit|Ign|Reading|Building|Preparing|Unpacking|Selecting|Setting up|Processing)' "$LOG" \
      | tail -n 12 | sed 's/^/    /' >&3
  fi
  echo >&3
  if [ "$MODE" = full ]; then
    echo "  To try again:  $RETRY" >&3
  else
    echo "  To try again:  lantern update" >&3
  fi
  exit "$code"
}
trap on_error ERR

# ------------------------------------------------------------------ preflight
# Nothing below changes the system until every check has passed.
preflight() {
  [ "$(uname -m)" = aarch64 ] && [ "$(dpkg --print-architecture 2>/dev/null)" = arm64 ] \
    || die "Lantern needs the 64-bit version of Raspberry Pi OS." \
           "This Pi is running $(uname -m) / $(dpkg --print-architecture 2>/dev/null || echo unknown)." \
           "Fix: flash \"Raspberry Pi OS (64-bit)\" with Raspberry Pi Imager, then run the installer again."
  local model
  model="$(tr -d '\0' </proc/device-tree/model 2>/dev/null || echo unknown)"
  case "$model" in
    *"Raspberry Pi 5"*) ;;
    *"Raspberry Pi"*) warn "This is a $model. Lantern is built for the Pi 5; streaming may stutter on older models." ;;
    *) die "This doesn't look like a Raspberry Pi ($model)." "Lantern only supports Raspberry Pi OS on a Raspberry Pi 5." ;;
  esac
  local kb
  kb="$(df -Pk / | awk 'NR==2 {print $4}')"
  if [ "${kb:-0}" -lt $((2 * 1024 * 1024)) ]; then
    die "Not enough free space: $((kb / 1024)) MB free, and Lantern needs 2 GB." \
        "Fix: free up space or use a bigger SD card, then run the installer again."
  fi
  if ! curl -fsS --max-time 15 -o /dev/null https://github.com \
     || ! curl -fsS --max-time 15 -o /dev/null http://archive.raspberrypi.com/debian/; then
    die "Lantern can't reach the internet." \
        "Fix: plug in an Ethernet cable (or set up Wi-Fi with: sudo raspi-config), then run the installer again."
  fi
}

wait_for_apt() {
  # A freshly flashed Pi often runs automatic updates for its first minutes.
  local waited=0
  while pgrep -x 'apt|apt-get|dpkg|unattended-upgr' >/dev/null || pgrep -f 'apt.systemd.daily' >/dev/null; do
    if [ "$waited" -eq 0 ]; then
      note "Waiting for the Pi's automatic system updates to finish (normal on a new Pi, can take a few minutes)…"
    fi
    sleep 5; waited=$((waited + 5))
    if [ "$waited" -ge 1200 ]; then
      die "System updates have been running for 20 minutes." \
          "Fix: restart the Pi (sudo reboot), wait a few minutes, then run the installer again."
    fi
  done
}

wait_for_clock() {
  # apt refuses package lists "from the future" if the clock is still wrong.
  for _ in $(seq 1 30); do
    [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && return 0
    sleep 2
  done
  warn "The clock isn't synced yet. If package downloads fail, wait a minute and run the installer again."
}

if [ "$MODE" = full ]; then
  echo "${amber}"
  echo "   lantern"
  echo "${off}${dim}   Moonlight game streaming for your TV${off}"
  echo
fi

# DualSense wave haptics (optional): a second, patched Moonlight for the games
# you choose. Built for Raspberry Pi OS trixie only. Asked first, with the
# answer defaulting to no, so the rest of the install runs unattended.
if [ "$MODE" = full ]; then
  # shellcheck source=/dev/null
  if [ "$(. /etc/os-release && echo "${VERSION_CODENAME:-}")" != trixie ]; then
    [ "$HAPTICS" = 1 ] && echo "  DualSense haptics need Raspberry Pi OS trixie (Debian 13); skipping them."
    HAPTICS=0
  elif [ "$HAPTICS" = ask ]; then
    HAPTICS=0
    if [ -t 0 ]; then
      echo "  Add DualSense wave haptics? Games you choose can play a PS5 controller's"
      echo "  haptics and speaker. Needs Vibepollo on the PC; you can add it later with"
      printf '  "lantern haptics on". Add them now? [y/N] '
      read -r ans || ans=""
      case "$ans" in [Yy]*) HAPTICS=1 ;; esac
      echo
    fi
  fi
  STEP_TOTAL=$((STEP_TOTAL + HAPTICS))
fi

if [ "$(id -u)" -ne 0 ]; then
  if ! sudo -n true 2>/dev/null; then
    echo "  Lantern needs your password once, to install system packages."
    sudo -v
  fi
  # keep sudo alive for the duration
  while true; do sudo -n true; sleep 50; kill -0 "$$" || exit; done 2>/dev/null &
fi

as_root touch "$LOG"
as_root chown "$USER_NAME" "$LOG"
as_root chmod 644 "$LOG"
echo "##### $(date '+%F %T') install.sh $MODE ($*)" >>"$LOG"

if [ "$MODE" = full ]; then
  STEP_N=1; CURRENT="Checking this Pi"
  echo "${amber}[1/$STEP_TOTAL]${off} ${bold}Checking this Pi…${off}"
  preflight
  wait_for_apt
  wait_for_clock
  # Finish anything a previous, interrupted run left half-done.
  if [ -n "$(dpkg --audit 2>/dev/null)" ]; then
    note "Finishing an interrupted package install first"
    as_root dpkg --configure -a >>"$LOG" 2>&1
  fi
fi

# shellcheck source=/dev/null
CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME:-bookworm}")"

# ------------------------------------------------------------------ packages
# python3-dbus + python3-gi: the Bluetooth pairing agent. python3-evdev: the
# controller input bridge. v4l-utils: cec-ctl, to turn the TV on and off.
# kms++-utils: kmsprint, to read the refresh rates the TV offers.
# libasound2-plugins: ALSA's a52 plugin, the Dolby Digital encoder for 5.1 over
# HDMI to TVs and sound systems that take surround only as Dolby Digital.
# Keep this list in sync with what lantern-api imports and runs.
CHROMIUM=chromium
if ! dpkg -s chromium >/dev/null 2>&1 && dpkg -s chromium-browser >/dev/null 2>&1; then
  CHROMIUM=chromium-browser
fi
PKGS=(curl ca-certificates cage "$CHROMIUM" python3 python3-dbus python3-gi python3-evdev
      bluez avahi-utils qrencode rfkill dkms git v4l-utils kms++-utils libasound2-plugins)

install_packages() {
  as_root apt-get update -qq -o DPkg::Lock::Timeout=900
  if apt-cache show chromium-browser >/dev/null 2>&1 && ! apt-cache show chromium >/dev/null 2>&1; then
    PKGS[3]=chromium-browser
  fi
  # Audio: Lite images ship without a sound server; Moonlight needs one for HDMI audio.
  if ! dpkg -s pipewire-pulse >/dev/null 2>&1 && ! dpkg -s pulseaudio >/dev/null 2>&1; then
    PKGS+=(pipewire pipewire-pulse wireplumber)
  fi
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install "${APT_OPTS[@]}" "${PKGS[@]}"
  if ! as_root env DEBIAN_FRONTEND=noninteractive apt-get install "${APT_OPTS[@]}" fonts-inter; then
    SKIPPED+=("Inter font: not available, using the system font")
  fi
}

install_missing_packages() {
  # Updates only touch apt when a new version needs a package that isn't there yet.
  local missing=() p
  for p in "${PKGS[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "Installing new dependencies: ${missing[*]}"
    as_root apt-get update -qq -o DPkg::Lock::Timeout=900
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install "${APT_OPTS[@]}" "${missing[@]}"
  fi
}

# ------------------------------------------------------------------ moonlight
install_moonlight() {
  add_repo() {
    curl -1sLf 'https://dl.cloudsmith.io/public/moonlight-game-streaming/moonlight-qt/setup.deb.sh' \
      | as_root env distro=raspbian codename="$1" bash
    as_root apt-get install "${APT_OPTS[@]}" moonlight-qt
  }
  if command -v moonlight-qt >/dev/null; then
    echo "Already installed, upgrading if needed"
    as_root apt-get install "${APT_OPTS[@]}" --only-upgrade moonlight-qt || true
  elif ! add_repo "$CODENAME"; then
    if [ "$CODENAME" = bookworm ]; then
      echo "Moonlight install failed. See https://github.com/moonlight-stream/moonlight-docs/wiki"
      return 1
    fi
    echo "No Moonlight package for '$CODENAME' yet. Trying the bookworm package."
    as_root rm -f /etc/apt/sources.list.d/moonlight-game-streaming-moonlight-qt.list
    add_repo bookworm
  fi
  local v
  v="$(QT_QPA_PLATFORM=offscreen moonlight-qt --version 2>/dev/null | grep -o 'Moonlight [0-9.]*' | head -n1 || true)"
  INSTALLED+=("${v:-Moonlight}")
}

# ------------------------------------------------------------------ bluetooth
setup_bluetooth() {
  as_root rfkill unblock bluetooth || true
  # Upsert / remove a few keys in BlueZ's config without touching the rest.
  # Prints "changed" if a file was rewritten, so we only restart bluetoothd
  # (which drops connected controllers) when something actually changed.
  local changed
  changed="$(as_root python3 - <<'PY'
import re, pathlib

def edit(path, want, remove=()):
    p = pathlib.Path(path)
    if not p.exists() and not want:
        return False
    text = p.read_text() if p.exists() else ""
    lines = text.splitlines()
    for section, key in remove:
        rx = re.compile(rf"^\s*{key}\s*=")
        start = next((i for i, l in enumerate(lines) if l.strip() == f"[{section}]"), None)
        if start is not None:
            end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
            lines = lines[:start + 1] + [l for l in lines[start + 1:end] if not rx.match(l)] + lines[end:]
    for section, kv in want.items():
        try:
            start = next(i for i, l in enumerate(lines) if l.strip() == f"[{section}]")
        except StopIteration:
            lines += ["", f"[{section}]"]; start = len(lines) - 1
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
        for k, v in kv.items():
            rx = re.compile(rf"^\s*#?\s*{k}\s*=")
            idx = next((i for i in range(start + 1, end) if rx.match(lines[i])), None)
            if idx is None:
                lines.insert(end, f"{k} = {v}"); end += 1
            else:
                lines[idx] = f"{k} = {v}"
    new = "\n".join(lines) + "\n"
    if new != text:
        p.write_text(new)
        return True
    return False

# [LE] scan windows (units of 0.625 ms): Bluetooth LE scanning shares the Pi's
# one radio with classic controllers like the DualSense. The kernel defaults
# scan 50% of the time in the background whenever a paired LE device (an Xbox
# controller, a mouse) is off, and 100% while discovering, which starves a
# connected DualSense. 11.25 ms windows every 60 / 33.75 ms still find LE
# devices within a second or two.
changed = edit("/etc/bluetooth/main.conf",
               {"General": {"FastConnectable": "true", "JustWorksRepairing": "always"},
                "Policy": {"AutoEnable": "true", "ReconnectAttempts": "7"},
                "LE": {"ScanIntervalAutoConnect": "96", "ScanWindowAutoConnect": "18",
                       "ScanIntervalDiscovery": "54", "ScanWindowDiscovery": "18"}},
               # Privacy = device (set by older Lantern versions) breaks
               # reconnection for many controllers. Remove it.
               remove=[("General", "Privacy")])
# ClassicBondedOnly=false: some third-party pads (and older DualShocks) need it.
# UserspaceHID=false: use the kernel's HIDP instead of bluetoothd's uhid
# bridge. With uhid, the DualSense driver's feature-report requests time out
# on BlueZ 5.8x and the controller connects but never becomes a gamepad.
changed |= edit("/etc/bluetooth/input.conf", {"General": {"ClassicBondedOnly": "false", "UserspaceHID": "false"}})
print("changed" if changed else "same")
PY
)"
  as_root systemctl enable bluetooth || true
  if [ "$changed" = changed ]; then
    as_root systemctl restart bluetooth || true
    echo "Bluetooth settings updated"
  else
    as_root systemctl start bluetooth || true
  fi
}

install_xpadneo() {
  # dkms lives in /usr/sbin, so ask through sudo (which has it on its PATH).
  if as_root dkms status 2>/dev/null | grep -qE "xpadneo.*installed"; then
    echo "Already installed"
    INSTALLED+=("xpadneo (Xbox controller driver)")
    return 0
  fi
  # A failed attempt can leave a half-registered DKMS entry behind; clear it.
  local v
  for v in $(as_root dkms status 2>/dev/null | sed -n 's#^hid-xpadneo/\([^,: ]*\).*#\1#p'); do
    as_root dkms remove "hid-xpadneo/$v" --all || true
  done
  local hdr_ok=0 tmp
  as_root apt-get install "${APT_OPTS[@]}" "linux-headers-$(uname -r)" && hdr_ok=1
  [ $hdr_ok = 0 ] && as_root apt-get install "${APT_OPTS[@]}" linux-headers-rpi-2712 && hdr_ok=1
  if [ $hdr_ok = 0 ]; then
    SKIPPED+=("xpadneo: no kernel headers for $(uname -r). Xbox controllers still work, without rumble.")
    return 0
  fi
  # xpadneo's installer runs `git describe` as root, so the checkout must
  # have its tags (no --depth 1) and be owned by root (git refuses a checkout
  # owned by someone else). A partial clone keeps the download small.
  tmp="$(as_root mktemp -d)"
  if as_root git clone -q --filter=blob:none https://github.com/atar-axis/xpadneo.git "$tmp/xpadneo" && \
     as_root bash -c "cd '$tmp/xpadneo' && ./install.sh"; then
    INSTALLED+=("xpadneo (Xbox controller driver)")
  else
    SKIPPED+=("xpadneo: didn't build. Xbox controllers still work, without rumble. Details in $LOG")
  fi
  as_root rm -rf "$tmp"
}

install_tailscale() {
  if ! command -v tailscale >/dev/null; then
    if ! curl -fsSL https://tailscale.com/install.sh | sh; then
      SKIPPED+=("Tailscale: install failed (remote play). Run the installer again later to add it.")
      return 0
    fi
  else
    echo "Already installed"
  fi
  as_root systemctl enable --now tailscaled || true
  # Let Lantern manage Tailscale (sign in/out) without root.
  as_root tailscale set --operator="$USER_NAME" || echo "Operator not set yet; you'll sign in from Lantern's Network tab"
  INSTALLED+=("Tailscale (remote play)")
}

# ------------------------------------------------------------------ lantern files
install_lantern() {
  as_root mkdir -p "$DEST" /usr/local/lib/lantern
  # Replace the code wholesale so files removed upstream don't linger.
  as_root rm -rf "$DEST/lib" "$DEST/ui"
  as_root cp -r "$SRC/lib" "$SRC/ui" "$DEST/"
  as_root cp "$SRC/uninstall.sh" "$SRC/VERSION" "$DEST/"
  as_root chmod 755 "$DEST/lib/lantern-session" "$DEST/lib/lantern-api.py" "$DEST/lib/lantern-splash.py" "$DEST/uninstall.sh"
  as_root install -o root -g root -m 755 "$SRC/lib/lantern-priv" /usr/local/lib/lantern/lantern-priv
  as_root install -o root -g root -m 755 "$SRC/lib/lantern" /usr/local/bin/lantern
  as_root install -o root -g root -m 755 "$SRC/lib/lantern-haptics" /usr/local/lib/lantern/lantern-haptics

  # Remember exactly which commit is installed, for the Update screen.
  COMMIT="${LANTERN_COMMIT:-}"
  if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    COMMIT="$(git -C "$SRC" rev-parse HEAD 2>/dev/null || true)"
  fi
  if [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    echo "$COMMIT" | as_root tee "$DEST/COMMIT" >/dev/null
  else
    as_root rm -f "$DEST/COMMIT"
  fi
  echo "Version $(cat "$SRC/VERSION")${COMMIT:+ (${COMMIT:0:7})}"

  # Which versions updates follow (see lib/lantern_release.py). Only an explicit
  # choice (get.sh --channel) changes it; no file means stable releases.
  case "${LANTERN_CHANNEL:-}" in
    "") ;;
    stable) as_root rm -f /etc/lantern/channel ;;
    *)
      if python3 -I "$SRC/lib/lantern_release.py" valid "$LANTERN_CHANNEL"; then
        as_root mkdir -p /etc/lantern
        printf '%s\n' "$LANTERN_CHANNEL" | as_root tee /etc/lantern/channel >/dev/null
        echo "Channel: $LANTERN_CHANNEL"
      fi
      ;;
  esac

  local sudoers
  sudoers="$(mktemp)"
  echo "$USER_NAME ALL=(root) NOPASSWD: /usr/local/lib/lantern/lantern-priv" >"$sudoers"
  if as_root visudo -cf "$sudoers"; then
    as_root install -o root -g root -m 440 "$sudoers" /etc/sudoers.d/lantern
  else
    SKIPPED+=("Power and update buttons: the sudoers rule failed validation")
  fi
  rm -f "$sudoers"

  # input: controller bridge reads /dev/input. bluetooth: BlueZ over D-Bus.
  # video: HDMI-CEC (/dev/cec*).
  as_root usermod -aG input,video,render,audio,bluetooth "$USER_NAME"
  # pipewire: PipeWire's own group, whose members may run audio at real-time
  # priority (/etc/security/limits.d/25-pw-rlimits.conf). Nobody is in it by
  # default, so audio competed with every other program and dropped out when the
  # Pi was busy. Takes effect at the next restart of the Pi. (rtkit, the other
  # way, fails on Raspberry Pi OS's kernel.)
  if getent group pipewire >/dev/null; then as_root usermod -aG pipewire "$USER_NAME"; fi

  # Volume keys: during a game the input bridge holds back a keyboard's
  # volume keys and passes every other key on through a virtual copy, which
  # needs /dev/uinput. Same group that can already read /dev/input.
  local rule='KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"'
  echo "$rule" | as_root tee /etc/udev/rules.d/60-lantern-uinput.rules >/dev/null
  as_root udevadm control --reload-rules || true
  if [ -e /dev/uinput ]; then as_root chgrp input /dev/uinput && as_root chmod 660 /dev/uinput; fi

  # A DualSense connected over Bluetooth and then plugged in by USB: the
  # kernel refuses the USB copy while the controller moves its input to the
  # cable, so it does nothing until replugged. This hands it over to USB.
  as_root install -o root -g root -m 755 "$SRC/lib/lantern-ds-usb-handoff" /usr/local/lib/lantern/lantern-ds-usb-handoff
  echo '# Lantern: when a DualSense connected over Bluetooth is plugged in by USB, move it to USB.
ACTION=="add", SUBSYSTEM=="hid", KERNEL=="0003:054C:0CE6.*|0003:054C:0DF2.*", RUN+="/usr/bin/systemd-run --no-block --collect --quiet /usr/local/lib/lantern/lantern-ds-usb-handoff %k"' \
    | as_root tee /etc/udev/rules.d/71-lantern-dualsense-handoff.rules >/dev/null
  as_root udevadm control --reload-rules || true

  # Logs that survive a reboot. Raspberry Pi OS keeps the journal in memory
  # only (/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf); a
  # later-named drop-in in /etc wins.
  as_root mkdir -p /etc/systemd/journald.conf.d /var/log/journal
  printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\n' \
    | as_root tee /etc/systemd/journald.conf.d/50-lantern-persistent.conf >/dev/null
  as_root systemctl restart systemd-journald || true
  as_root journalctl --flush 2>/dev/null || true

  for unit in lantern-api lantern-session; do
    sed "s/__USER__/$USER_NAME/" "$SRC/systemd/$unit.service" | as_root tee "/etc/systemd/system/$unit.service" >/dev/null
  done
  as_root systemctl daemon-reload
  as_root systemctl enable lantern-api
  as_root loginctl enable-linger "$USER_NAME" || true
  if [ -f /usr/share/applications/lantern-return.desktop ]; then
    as_root install -m 644 "$SRC/systemd/lantern-return.desktop" /usr/share/applications/lantern-return.desktop
  fi

  # Keep the console from blanking the screen during long cutscenes.
  local cmdline=/boot/firmware/cmdline.txt
  [ -f "$cmdline" ] || cmdline=/boot/cmdline.txt
  if [ -f "$cmdline" ] && ! grep -q consoleblank "$cmdline"; then
    as_root sed -i '1 s/$/ consoleblank=0/' "$cmdline"
  fi
}

# ------------------------------------------------------------------ haptics
install_haptics() {
  # Optional: a failure is reported at the end, never stops the install.
  if as_root /usr/local/lib/lantern/lantern-haptics on "$SRC/lib/haptics-build.json"; then
    INSTALLED+=("DualSense wave haptics (Moonlight build $(cat /opt/moonlight-haptics/VERSION 2>/dev/null))")
    HAPTICS_NOTE=1
  else
    SKIPPED+=("DualSense haptics: couldn't add them (see the log). Try again later with: lantern haptics on")
  fi
}

update_haptics() {
  local want
  want="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["version"])' "$SRC/lib/haptics-build.json" 2>/dev/null || true)"
  [ -n "$want" ] && [ "$(cat /opt/moonlight-haptics/VERSION)" != "$want" ] || return 0
  echo "Updating the haptics build of Moonlight to $want" >&3
  as_root /usr/local/lib/lantern/lantern-haptics on "$SRC/lib/haptics-build.json" >>"$LOG" 2>&1 \
    || echo "  The haptics build couldn't be updated; the previous one stays. Try: lantern haptics on" >&3
}

setup_boot() {
  local has_desktop=0
  [ -e /etc/systemd/system/display-manager.service ] && has_desktop=1
  if [ ! -f "$DEST/.prev-target" ]; then
    systemctl get-default | as_root tee "$DEST/.prev-target" >/dev/null
  fi
  if [ "$AUTOSTART" = 1 ]; then
    as_root systemctl enable lantern-session
    as_root systemctl disable getty@tty1 || true
    if [ "$has_desktop" = 1 ]; then
      # The desktop stays installed; it just doesn't start at boot anymore.
      as_root systemctl set-default multi-user.target
      as_root install -m 644 "$SRC/systemd/lantern-return.desktop" /usr/share/applications/lantern-return.desktop
      DESKTOP_NOTE=1
    fi
  else
    SKIPPED+=("Starting at boot (--no-autostart). Start Lantern any time by typing: lantern")
  fi
}

# ------------------------------------------------------------------ run
if [ "$MODE" = full ]; then
  run_step "Installing system packages" install_packages
  INSTALLED+=("System packages (Chromium kiosk, Bluetooth, HDMI-CEC tools)")
  run_step "Installing Moonlight" install_moonlight
  run_step "Setting up Bluetooth for controllers" setup_bluetooth
  if [ "$XPADNEO" = 1 ]; then run_step "Installing the Xbox controller driver (xpadneo)" install_xpadneo; fi
  if [ "$TAILSCALE" = 1 ]; then run_step "Installing Tailscale" install_tailscale; fi
  run_step "Installing Lantern" install_lantern
  INSTALLED+=("Lantern $(cat "$SRC/VERSION")${COMMIT:+ (${COMMIT:0:7})}")
  if [ "$HAPTICS" = 1 ]; then run_step "Adding DualSense haptics" install_haptics; fi
  DESKTOP_NOTE=0
  run_step "Setting Lantern to start when the Pi turns on" setup_boot
else
  run_step "Checking packages" install_missing_packages
  run_step "Setting up Bluetooth for controllers" setup_bluetooth
  run_step "Installing Lantern files" install_lantern
  # Installs with haptics move to the build this version lists.
  if [ -f /opt/moonlight-haptics/VERSION ]; then update_haptics; fi
  echo "Restarting Lantern" >&3
  as_root systemctl restart lantern-api
  # Only bring the launcher back if it was showing (not if you're on the
  # desktop), and never in the middle of a game: then the new launcher simply
  # loads when the game ends.
  USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
  if [ "$(cat "$USER_HOME/.local/state/lantern/mode" 2>/dev/null)" = stream ]; then
    echo "A game is running; the launcher updates when it ends" >&3
  else
    as_root systemctl try-restart lantern-session
  fi
  echo "${amber}●${off} ${bold}Updated to $(cat "$SRC/VERSION")${COMMIT:+ (${COMMIT:0:7})}.${off}"
  exit 0
fi

# ------------------------------------------------------------------ summary
trap - ERR
echo
echo "${green}✓${off} ${bold}Lantern is installed.${off}"
for i in "${INSTALLED[@]}"; do echo "  ${green}•${off} $i"; done
if [ "${#SKIPPED[@]}" -gt 0 ]; then
  echo
  echo "  ${bold}Skipped${off}"
  for i in "${SKIPPED[@]}"; do echo "  ${amber}•${off} $i"; done
fi
echo
echo "  Next, on your gaming PC: install Sunshine (https://app.lizardbyte.dev/Sunshine)."
[ "$TAILSCALE" = 1 ] && echo "  For remote play, install Tailscale on that PC too, with the same account."
[ "${HAPTICS_NOTE:-0}" = 1 ] && echo "  For DualSense haptics, use Vibepollo 2.24.34 or newer on the PC, with its \"DualSense USB audio and haptics\" component."
[ "${DESKTOP_NOTE:-0}" = 1 ] && echo "  Your desktop is still here: Power menu → Switch to desktop."
echo "  Full log: $LOG"
echo

if [ "$REBOOT" = 0 ]; then
  echo "  Restart the Pi to start Lantern: sudo reboot"
  exit 0
fi
# Restart so the new groups and boot settings take effect. Any key cancels.
if [ -t 0 ]; then
  for i in $(seq 10 -1 1); do
    unit=seconds; [ "$i" = 1 ] && unit=second
    printf '\r  Restarting in %2d %s. Press any key to cancel. ' "$i" "$unit"
    if read -r -s -n 1 -t 1; then
      printf '\r%60s\r' ""
      echo "  Restart cancelled. Restart later with: sudo reboot"
      exit 0
    fi
  done
  echo
else
  echo "  Restarting in 10 seconds…"
  sleep 10
fi
as_root reboot
