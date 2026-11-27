#!/bin/bash
# One-line installer:
#   curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
# Pass options after `bash -s --`, e.g.  ... | bash -s -- --no-tailscale
set -euo pipefail
TMP="$(mktemp -d)"
echo "Downloading Lantern…"
curl -fsSL https://github.com/MarkJabo/lantern/archive/refs/heads/main.tar.gz | tar -xz -C "$TMP"
cd "$TMP/lantern-main"
chmod +x install.sh uninstall.sh lib/*
# Reattach the keyboard so the installer can ask for your password.
exec ./install.sh "$@" </dev/tty
