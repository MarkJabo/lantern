#!/bin/bash
# Lantern installer: turns a Raspberry Pi 5 into a Moonlight game-streaming box.
#
#   ./install.sh                 everything (recommended)
#   ./install.sh --no-tailscale  skip Tailscale
#   ./install.sh --no-xpadneo    skip the improved Xbox controller driver
#   ./install.sh --no-autostart  install, but don't boot into Lantern
#
# Run as your normal user (not with sudo). It asks for your password once.
set -euo pipefail

TAILSCALE=1; XPADNEO=1; AUTOSTART=1
for a in "$@"; do
  case "$a" in
    --no-tailscale) TAILSCALE=0 ;;
    --no-xpadneo) XPADNEO=0 ;;
    --no-autostart) AUTOSTART=0 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Unknown option: $a"; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/lantern
USER_NAME="$(id -un)"

amber=$'\e[38;5;215m'; dim=$'\e[2m'; bold=$'\e[1m'; red=$'\e[31m'; off=$'\e[0m'
step() { echo; echo "${amber}●${off} ${bold}$*${off}"; }
note() { echo "  ${dim}$*${off}"; }
warn() { echo "  ${red}!${off} $*"; }

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user, not with sudo: ./install.sh"; exit 1
fi
if [ "$(uname -m)" != "aarch64" ]; then
  echo "Lantern needs 64-bit Raspberry Pi OS (found $(uname -m))."; exit 1
fi
if ! grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then
  warn "This doesn't look like a Raspberry Pi 5 ($(tr -d '\0' </proc/device-tree/model 2>/dev/null || echo unknown)). Continuing anyway."
fi

echo "${amber}"
echo "   lantern"
echo "${off}${dim}   Moonlight game streaming for your TV${off}"
sudo -v
# keep sudo alive for the duration
while true; do sudo -n true; sleep 50; kill -0 "$$" || exit; done 2>/dev/null &

CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME:-bookworm}")"

# ------------------------------------------------------------------ packages
step "Installing system packages"
sudo apt-get update -qq
CHROMIUM=chromium
if apt-cache show chromium-browser >/dev/null 2>&1 && ! apt-cache show chromium >/dev/null 2>&1; then CHROMIUM=chromium-browser; fi
PKGS=(curl ca-certificates cage "$CHROMIUM" python3 bluez avahi-utils qrencode rfkill dkms git)
# Audio: Lite images ship without a sound server; Moonlight needs one for HDMI audio.
if ! dpkg -s pipewire-pulse >/dev/null 2>&1 && ! dpkg -s pulseaudio >/dev/null 2>&1; then
  PKGS+=(pipewire pipewire-pulse wireplumber)
fi
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${PKGS[@]}"
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fonts-inter >/dev/null 2>&1 || note "fonts-inter not available, using the system font"

# ------------------------------------------------------------------ moonlight
step "Installing Moonlight"
install_moonlight() {
  curl -1sLf 'https://dl.cloudsmith.io/public/moonlight-game-streaming/moonlight-qt/setup.deb.sh' \
    | sudo -E distro=raspbian codename="$1" bash >/dev/null
  sudo apt-get install -y -qq moonlight-qt
}
if command -v moonlight-qt >/dev/null; then
  note "Already installed, upgrading if needed"
  sudo apt-get install -y -qq --only-upgrade moonlight-qt || true
elif ! install_moonlight "$CODENAME"; then
  if [ "$CODENAME" != "bookworm" ]; then
    warn "No Moonlight package for '$CODENAME' yet. Trying the bookworm package."
    sudo rm -f /etc/apt/sources.list.d/moonlight-game-streaming-moonlight-qt.list
    install_moonlight bookworm || { warn "Moonlight install failed. See https://github.com/moonlight-stream/moonlight-docs/wiki"; exit 1; }
  else
    warn "Moonlight install failed."; exit 1
  fi
fi
QT_QPA_PLATFORM=offscreen moonlight-qt --version >/dev/null 2>&1 || warn "moonlight-qt is installed but didn't start cleanly; check 'moonlight-qt --version'"

# ------------------------------------------------------------------ bluetooth
step "Setting up Bluetooth for controllers"
sudo rfkill unblock bluetooth || true
# Upsert a few keys in /etc/bluetooth/main.conf without touching the rest.
sudo python3 - <<'PY'
import re, pathlib
p = pathlib.Path("/etc/bluetooth/main.conf")
text = p.read_text() if p.exists() else ""
want = {"General": {"FastConnectable": "true", "JustWorksRepairing": "always", "Privacy": "device"},
        "Policy": {"AutoEnable": "true", "ReconnectAttempts": "7"}}
lines = text.splitlines()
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
p.write_text("\n".join(lines) + "\n")
PY
# Some third-party pads (and older DualShocks) need this to connect.
if [ -f /etc/bluetooth/input.conf ]; then
  sudo sed -i 's/^#\?\s*ClassicBondedOnly\s*=.*/ClassicBondedOnly=false/' /etc/bluetooth/input.conf
fi
sudo systemctl enable --now bluetooth >/dev/null 2>&1 || true
sudo systemctl restart bluetooth || true
note "DualSense works out of the box with the built-in kernel driver"

if [ "$XPADNEO" = 1 ]; then
  step "Installing xpadneo (better Xbox controller support: rumble, correct buttons)"
  if dkms status 2>/dev/null | grep -q xpadneo; then
    note "Already installed"
  else
    HDR_OK=0
    sudo apt-get install -y -qq "linux-headers-$(uname -r)" >/dev/null 2>&1 && HDR_OK=1
    [ $HDR_OK = 0 ] && sudo apt-get install -y -qq linux-headers-rpi-2712 >/dev/null 2>&1 && HDR_OK=1
    if [ $HDR_OK = 1 ]; then
      TMP="$(mktemp -d)"
      if git clone -q --depth 1 https://github.com/atar-axis/xpadneo.git "$TMP/xpadneo" && \
         (cd "$TMP/xpadneo" && sudo ./install.sh >/dev/null); then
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
if [ "$TAILSCALE" = 1 ]; then
  step "Installing Tailscale"
  if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
  else
    note "Already installed"
  fi
  sudo systemctl enable --now tailscaled >/dev/null 2>&1 || true
  # Let Lantern manage Tailscale (sign in/out) without root.
  sudo tailscale set --operator="$USER_NAME" >/dev/null 2>&1 || note "You'll sign in to Tailscale from Lantern's Network tab"
fi

# ------------------------------------------------------------------ lantern
step "Installing Lantern"
sudo mkdir -p "$DEST" /usr/local/lib/lantern
sudo cp -r "$SRC/lib" "$SRC/ui" "$DEST/"
sudo cp "$SRC/uninstall.sh" "$DEST/"
sudo chmod 755 "$DEST/lib/lantern-session" "$DEST/lib/lantern-api.py" "$DEST/uninstall.sh"
sudo install -o root -g root -m 755 "$SRC/lib/lantern-priv" /usr/local/lib/lantern/lantern-priv
sudo install -o root -g root -m 755 "$SRC/lib/lantern" /usr/local/bin/lantern

SUDOERS="$(mktemp)"
echo "$USER_NAME ALL=(root) NOPASSWD: /usr/local/lib/lantern/lantern-priv" >"$SUDOERS"
if sudo visudo -cf "$SUDOERS" >/dev/null; then
  sudo install -o root -g root -m 440 "$SUDOERS" /etc/sudoers.d/lantern
else
  warn "sudoers rule failed validation; power and desktop buttons won't work"
fi
rm -f "$SUDOERS"

sudo usermod -aG input,video,render,audio,bluetooth "$USER_NAME"

for unit in lantern-api lantern-session; do
  sed "s/__USER__/$USER_NAME/" "$SRC/systemd/$unit.service" | sudo tee "/etc/systemd/system/$unit.service" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable lantern-api >/dev/null 2>&1
sudo loginctl enable-linger "$USER_NAME" || true

# Keep the console from blanking the screen during long cutscenes.
CMDLINE=/boot/firmware/cmdline.txt; [ -f "$CMDLINE" ] || CMDLINE=/boot/cmdline.txt
if [ -f "$CMDLINE" ] && ! grep -q consoleblank "$CMDLINE"; then
  sudo sed -i '1 s/$/ consoleblank=0/' "$CMDLINE"
fi

# ------------------------------------------------------------------ boot behaviour
HAS_DESKTOP=0
[ -e /etc/systemd/system/display-manager.service ] && HAS_DESKTOP=1
if [ ! -f "$DEST/.prev-target" ]; then
  systemctl get-default | sudo tee "$DEST/.prev-target" >/dev/null
fi

if [ "$AUTOSTART" = 1 ]; then
  step "Booting straight into Lantern"
  sudo systemctl enable lantern-session >/dev/null 2>&1
  sudo systemctl disable getty@tty1 >/dev/null 2>&1 || true
  if [ "$HAS_DESKTOP" = 1 ]; then
    # The desktop stays installed; it just doesn't start at boot anymore.
    sudo systemctl set-default multi-user.target >/dev/null
    sudo install -m 644 "$SRC/systemd/lantern-return.desktop" /usr/share/applications/lantern-return.desktop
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
read -r -p "  Reboot now? [Y/n] " yn
case "${yn:-y}" in [Yy]*) sudo reboot ;; esac
