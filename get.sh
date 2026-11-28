#!/bin/bash
# One-line installer:
#   curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
# Pass options after `bash -s --`, e.g.  ... | bash -s -- --no-tailscale
# Already installed? The same line updates it (files and services only).
# To force a full reinstall, pass any option, e.g. `bash -s -- --full`.
set -euo pipefail
REPO="MarkJabo/lantern"
TMP="$(mktemp -d)"
echo "Downloading Lantern…"
SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/$REPO/commits/main" 2>/dev/null || true)"
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || SHA=main
curl -fsSL "https://github.com/$REPO/archive/$SHA.tar.gz" | tar -xz -C "$TMP"
cd "$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n1)"
chmod +x install.sh uninstall.sh lib/lantern lib/lantern-priv lib/lantern-session lib/lantern-api.py
export LANTERN_COMMIT="$SHA"

ARGS=()
for a in "$@"; do [ "$a" = "--full" ] || ARGS+=("$a"); done
if [ "$#" -eq 0 ] && [ -d /opt/lantern/lib ] && [ -f /etc/systemd/system/lantern-api.service ]; then
  echo "Lantern is already installed; updating it."
  exec ./install.sh --update </dev/tty
fi
# Reattach the keyboard so the installer can ask for your password.
exec ./install.sh "${ARGS[@]}" </dev/tty
