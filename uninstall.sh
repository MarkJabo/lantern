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
rm -rf /usr/local/lib/lantern /opt/lantern /opt/lantern.prev /run/lantern

echo "Lantern removed. Moonlight, Tailscale, controller drivers and your settings are still here."
echo "Reboot to return to your previous setup."
