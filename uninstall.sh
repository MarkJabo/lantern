#!/bin/bash
# Removes Lantern and restores the previous boot behaviour.
# Leaves Moonlight, Tailscale, xpadneo, your Moonlight pairings and your
# Lantern settings (~/.config/lantern) in place.
set -u
[ "$(id -u)" -eq 0 ] || exec sudo "$0" "$@"

systemctl stop lantern-update 2>/dev/null
systemctl disable --now lantern-session lantern-api 2>/dev/null
rm -f /etc/systemd/system/lantern-session.service /etc/systemd/system/lantern-api.service
systemctl daemon-reload
systemctl enable getty@tty1 2>/dev/null

if [ -f /opt/lantern/.prev-target ]; then
  systemctl set-default "$(cat /opt/lantern/.prev-target)"
fi

rm -f /etc/sudoers.d/lantern /usr/local/bin/lantern /usr/share/applications/lantern-return.desktop
rm -f /etc/udev/rules.d/60-lantern-uinput.rules /etc/systemd/journald.conf.d/50-lantern-persistent.conf
rm -f /etc/udev/rules.d/71-lantern-dualsense-handoff.rules
# DualSense haptics, if added: the haptics build of Moonlight and its WirePlumber rule.
rm -rf /opt/moonlight-haptics
rm -f /etc/wireplumber/wireplumber.conf.d/51-lantern-dualsense-audio-off.conf
# Built-in Bluetooth back on, if Lantern had switched to a USB adapter.
for cfg in /boot/firmware/config.txt /boot/config.txt; do
  [ -f "$cfg" ] && sed -i '/^# >>> lantern: built-in Bluetooth off/,/^# <<< lantern$/d' "$cfg"
done
rm -rf /usr/local/lib/lantern /opt/lantern /opt/lantern.prev /run/lantern /etc/lantern /var/lib/lantern
# Lantern holds Moonlight at a version after undoing a bad update; let apt update it again.
if apt-mark showhold 2>/dev/null | grep -qx moonlight-qt; then
  apt-mark unhold moonlight-qt >/dev/null || true
fi

echo "Lantern removed. Moonlight, Tailscale, controller drivers and your settings are still here."
echo "Reboot to return to your previous setup."
