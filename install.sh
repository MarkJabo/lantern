#!/bin/bash
# Lantern installer: turns a Raspberry Pi 5 into a Moonlight game-streaming box.
#
#   ./install.sh                 everything (recommended)
#   ./install.sh --no-tailscale  skip Tailscale
#   ./install.sh --no-xpadneo    skip the improved Xbox controller driver
#   ./install.sh --no-autostart  install, but don't boot into Lantern
#   ./install.sh --update        quick update of an existing install: files,
#                                services and config only (plus any newly
#                                required packages), then restart Lantern
#
# Run as your normal user (not with sudo). It asks for your password once.
# Safe to run again at any time.
set -euo pipefail

TAILSCALE=1; XPADNEO=1; AUTOSTART=1; MODE=full
for a in "$@"; do
  case "$a" in
    --no-tailscale) TAILSCALE=0 ;;
    --no-xpadneo) XPADNEO=0 ;;
    --no-autostart) AUTOSTART=0 ;;
    --update) MODE=update ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "Unknown option: $a"; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/lantern

amber=$'\e[38;5;215m'; dim=$'\e[2m'; bold=$'\e[1m'; red=$'\e[31m'; off=$'\e[0m'
if [ ! -t 1 ]; then amber=""; dim=""; bold=""; red=""; off=""; fi
step() { echo; echo "${amber}●${off} ${bold}$*${off}"; }
note() { echo "  ${dim}$*${off}"; }
warn() { echo "  ${red}!${off} $*"; }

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
if [ "$(uname -m)" != "aarch64" ]; then
  echo "Lantern needs 64-bit Raspberry Pi OS (found $(uname -m))."; exit 1
fi

if [ "$MODE" = full ]; then
  if ! grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then
    warn "This doesn't look like a Raspberry Pi 5 ($(tr -d '\0' </proc/device-tree/model 2>/dev/null || echo unknown)). Continuing anyway."
  fi
  echo "${amber}"
  echo "   lantern"
  echo "${off}${dim}   Moonlight game streaming for your TV${off}"
fi
if [ "$(id -u)" -ne 0 ]; then
  # `sudo -v` asks for a password even with NOPASSWD rules (verifypw=all), so
  # only fall back to it when sudo actually needs one.
  sudo -n true 2>/dev/null || sudo -v
  # keep sudo alive for the duration
  while true; do sudo -n true; sleep 50; kill -0 "$$" || exit; done 2>/dev/null &
fi

# shellcheck source=/dev/null
CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME:-bookworm}")"

# ------------------------------------------------------------------ packages
# python3-dbus + python3-gi: the Bluetooth pairing agent. python3-evdev: the
# controller input bridge. Keep this list in sync with what lantern-api imports.
CHROMIUM=chromium
if ! dpkg -s chromium >/dev/null 2>&1 && dpkg -s chromium-browser >/dev/null 2>&1; then
  CHROMIUM=chromium-browser
fi
PKGS=(curl ca-certificates cage "$CHROMIUM" python3 python3-dbus python3-gi python3-evdev
      bluez avahi-utils qrencode rfkill dkms git)

if [ "$MODE" = full ]; then
  step "Installing system packages"
  as_root apt-get update -qq
  if apt-cache show chromium-browser >/dev/null 2>&1 && ! apt-cache show chromium >/dev/null 2>&1; then
    CHROMIUM=chromium-browser; PKGS[3]=chromium-browser
  fi
  # Audio: Lite images ship without a sound server; Moonlight needs one for HDMI audio.
  if ! dpkg -s pipewire-pulse >/dev/null 2>&1 && ! dpkg -s pulseaudio >/dev/null 2>&1; then
    PKGS+=(pipewire pipewire-pulse wireplumber)
  fi
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${PKGS[@]}"
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fonts-inter >/dev/null 2>&1 || note "fonts-inter not available, using the system font"
else
  # Updates only touch apt when a new version needs a package that isn't there yet.
  MISSING=()
  for p in "${PKGS[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || MISSING+=("$p")
  done
  if [ "${#MISSING[@]}" -gt 0 ]; then
    step "Installing new dependencies: ${MISSING[*]}"
    as_root apt-get update -qq
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${MISSING[@]}"
  fi
fi

# ------------------------------------------------------------------ moonlight
if [ "$MODE" = full ]; then
  step "Installing Moonlight"
  install_moonlight() {
    curl -1sLf 'https://dl.cloudsmith.io/public/moonlight-game-streaming/moonlight-qt/setup.deb.sh' \
      | as_root env distro=raspbian codename="$1" bash >/dev/null
    as_root apt-get install -y -qq moonlight-qt
  }
  if command -v moonlight-qt >/dev/null; then
    note "Already installed, upgrading if needed"
    as_root apt-get install -y -qq --only-upgrade moonlight-qt || true
  elif ! install_moonlight "$CODENAME"; then
    if [ "$CODENAME" != "bookworm" ]; then
      warn "No Moonlight package for '$CODENAME' yet. Trying the bookworm package."
      as_root rm -f /etc/apt/sources.list.d/moonlight-game-streaming-moonlight-qt.list
      install_moonlight bookworm || { warn "Moonlight install failed. See https://github.com/moonlight-stream/moonlight-docs/wiki"; exit 1; }
    else
      warn "Moonlight install failed."; exit 1
    fi
  fi
  QT_QPA_PLATFORM=offscreen moonlight-qt --version >/dev/null 2>&1 || warn "moonlight-qt is installed but didn't start cleanly; check 'moonlight-qt --version'"
fi

# ------------------------------------------------------------------ bluetooth
step "Setting up Bluetooth for controllers"
as_root rfkill unblock bluetooth || true
# Upsert / remove a few keys in BlueZ's config without touching the rest.
# Prints "changed" if a file was rewritten, so we only restart bluetoothd
# (which drops connected controllers) when something actually changed.
BT_CHANGED="$(as_root python3 - <<'PY'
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

changed = edit("/etc/bluetooth/main.conf",
               {"General": {"FastConnectable": "true", "JustWorksRepairing": "always"},
                "Policy": {"AutoEnable": "true", "ReconnectAttempts": "7"}},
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
as_root systemctl enable bluetooth >/dev/null 2>&1 || true
if [ "$BT_CHANGED" = changed ]; then
  as_root systemctl restart bluetooth || true
  note "Bluetooth settings updated"
else
  as_root systemctl start bluetooth >/dev/null 2>&1 || true
fi
note "DualSense works out of the box with the built-in kernel driver"

if [ "$MODE" = full ] && [ "$XPADNEO" = 1 ]; then
  step "Installing xpadneo (better Xbox controller support: rumble, correct buttons)"
  if dkms status 2>/dev/null | grep -q xpadneo; then
    note "Already installed"
  else
    HDR_OK=0
    as_root apt-get install -y -qq "linux-headers-$(uname -r)" >/dev/null 2>&1 && HDR_OK=1
    [ $HDR_OK = 0 ] && as_root apt-get install -y -qq linux-headers-rpi-2712 >/dev/null 2>&1 && HDR_OK=1
    if [ $HDR_OK = 1 ]; then
      TMP="$(mktemp -d)"
      if git clone -q --depth 1 https://github.com/atar-axis/xpadneo.git "$TMP/xpadneo" && \
         (cd "$TMP/xpadneo" && as_root ./install.sh >/dev/null); then
        note "xpadneo installed"
      else
        warn "xpadneo didn't build. Xbox controllers still work with the stock driver, just without rumble."
      fi
      rm -rf "$TMP"
    else
      warn "No kernel headers for $(uname -r); skipping xpadneo. Xbox controllers still work with the stock driver."
    fi
  fi
fi

# ------------------------------------------------------------------ tailscale
if [ "$MODE" = full ] && [ "$TAILSCALE" = 1 ]; then
  step "Installing Tailscale"
  if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
  else
    note "Already installed"
  fi
  as_root systemctl enable --now tailscaled >/dev/null 2>&1 || true
  # Let Lantern manage Tailscale (sign in/out) without root.
  as_root tailscale set --operator="$USER_NAME" >/dev/null 2>&1 || note "You'll sign in to Tailscale from Lantern's Network tab"
fi

# ------------------------------------------------------------------ lantern
step "Installing Lantern files"
as_root mkdir -p "$DEST" /usr/local/lib/lantern
# Replace the code wholesale so files removed upstream don't linger.
as_root rm -rf "$DEST/lib" "$DEST/ui"
as_root cp -r "$SRC/lib" "$SRC/ui" "$DEST/"
as_root cp "$SRC/uninstall.sh" "$SRC/VERSION" "$DEST/"
as_root chmod 755 "$DEST/lib/lantern-session" "$DEST/lib/lantern-api.py" "$DEST/uninstall.sh"
as_root install -o root -g root -m 755 "$SRC/lib/lantern-priv" /usr/local/lib/lantern/lantern-priv
as_root install -o root -g root -m 755 "$SRC/lib/lantern" /usr/local/bin/lantern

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
note "Version $(cat "$SRC/VERSION")${COMMIT:+ (${COMMIT:0:7})}"

SUDOERS="$(mktemp)"
echo "$USER_NAME ALL=(root) NOPASSWD: /usr/local/lib/lantern/lantern-priv" >"$SUDOERS"
if as_root visudo -cf "$SUDOERS" >/dev/null; then
  as_root install -o root -g root -m 440 "$SUDOERS" /etc/sudoers.d/lantern
else
  warn "sudoers rule failed validation; power and desktop buttons won't work"
fi
rm -f "$SUDOERS"

# input: the controller bridge reads /dev/input. bluetooth: BlueZ over D-Bus.
as_root usermod -aG input,video,render,audio,bluetooth "$USER_NAME"

for unit in lantern-api lantern-session; do
  sed "s/__USER__/$USER_NAME/" "$SRC/systemd/$unit.service" | as_root tee "/etc/systemd/system/$unit.service" >/dev/null
done
as_root systemctl daemon-reload
as_root systemctl enable lantern-api >/dev/null 2>&1
as_root loginctl enable-linger "$USER_NAME" || true
if [ -f /usr/share/applications/lantern-return.desktop ]; then
  as_root install -m 644 "$SRC/systemd/lantern-return.desktop" /usr/share/applications/lantern-return.desktop
fi

# Keep the console from blanking the screen during long cutscenes.
CMDLINE=/boot/firmware/cmdline.txt; [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
if [ -f "$CMDLINE" ] && ! grep -q consoleblank "$CMDLINE"; then
  as_root sed -i '1 s/$/ consoleblank=0/' "$CMDLINE"
fi

if [ "$MODE" = update ]; then
  step "Restarting Lantern"
  as_root systemctl restart lantern-api
  # Only bring the launcher back if it was showing (not if you're on the desktop).
  as_root systemctl try-restart lantern-session
  echo
  echo "${amber}●${off} ${bold}Updated to $(cat "$SRC/VERSION")${COMMIT:+ (${COMMIT:0:7})}.${off}"
  exit 0
fi

# ------------------------------------------------------------------ boot behaviour
HAS_DESKTOP=0
[ -e /etc/systemd/system/display-manager.service ] && HAS_DESKTOP=1
if [ ! -f "$DEST/.prev-target" ]; then
  systemctl get-default | as_root tee "$DEST/.prev-target" >/dev/null
fi

if [ "$AUTOSTART" = 1 ]; then
  step "Booting straight into Lantern"
  as_root systemctl enable lantern-session >/dev/null 2>&1
  as_root systemctl disable getty@tty1 >/dev/null 2>&1 || true
  if [ "$HAS_DESKTOP" = 1 ]; then
    # The desktop stays installed; it just doesn't start at boot anymore.
    as_root systemctl set-default multi-user.target >/dev/null
    as_root install -m 644 "$SRC/systemd/lantern-return.desktop" /usr/share/applications/lantern-return.desktop
    note "Your desktop is still here: Power menu → Switch to desktop"
  fi
else
  note "Autostart skipped. Start Lantern any time by typing: lantern"
fi

echo
echo "${amber}●${off} ${bold}Done.${off}"
echo
echo "  On your gaming PC: install Sunshine (https://app.lizardbyte.dev/Sunshine)."
[ "$TAILSCALE" = 1 ] && echo "  For remote play, install Tailscale on that PC too and use the same account."
echo "  Reboot now and Lantern will open on your TV."
echo
if [ -t 0 ]; then
  read -r -p "  Reboot now? [Y/n] " yn
  case "${yn:-y}" in [Yy]*) sudo reboot ;; esac
fi
