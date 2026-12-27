#!/bin/bash
# One-line installer:
#   curl -fsSL https://raw.githubusercontent.com/MarkJabo/lantern/main/get.sh | bash
# Installs the newest Lantern release. Pass options after `bash -s --`, e.g.
#   ... | bash -s -- --no-tailscale
# Already installed? The same line updates it (files and services only).
# To force a full reinstall, pass any option, e.g. `bash -s -- --full`.
# Unreleased work instead of the newest release: `bash -s -- --channel main`
# (the Pi then keeps following that branch; `lantern channel stable` goes back).
set -euo pipefail
REPO="MarkJabo/lantern"
TMP="$(mktemp -d)"

CHANNEL=stable
CHOSEN=""
ARGS=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --channel) CHANNEL="${2:-}"; CHOSEN=1; shift 2 || { echo "--channel needs a name" >&2; exit 2; } ;;
    --channel=*) CHANNEL="${1#--channel=}"; CHOSEN=1; shift ;;
    *) ARGS+=("$1"); shift ;;
  esac
done
[[ "$CHANNEL" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$ && "$CHANNEL" != *..* ]] \
  || { echo "Not a channel: $CHANNEL" >&2; exit 2; }

if [ "$CHANNEL" = stable ]; then
  echo "Finding the newest Lantern release…"
  # /releases/latest redirects to the newest published release (never a
  # draft or pre-release), and isn't subject to the API's rate limit.
  URL="$(curl -fsSL -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest" 2>/dev/null || true)"
  TAG="${URL##*/releases/tag/}"
  if ! [[ "$URL" == */releases/tag/* && "$TAG" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "Couldn't find a Lantern release on GitHub. Check the internet connection and try again." >&2
    exit 1
  fi
  REF="$TAG"
  SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/$REPO/commits/$TAG" 2>/dev/null || true)"
  [[ "$SHA" =~ ^[0-9a-f]{40}$ ]] && REF="$SHA" || SHA=""
  echo "Downloading Lantern $TAG…"
else
  SHA="$(curl -fsSL -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/$REPO/commits/$CHANNEL" 2>/dev/null || true)"
  [[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "Couldn't find branch $CHANNEL on GitHub." >&2; exit 1; }
  REF="$SHA"
  echo "Downloading Lantern from $CHANNEL (${SHA:0:7})…"
fi
curl -fsSL "https://github.com/$REPO/archive/$REF.tar.gz" | tar -xz -C "$TMP"
cd "$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n1)"
chmod +x install.sh uninstall.sh lib/lantern lib/lantern-priv lib/lantern-session lib/lantern-api.py
export LANTERN_COMMIT="$SHA"
# Only an explicit --channel changes which versions the Pi follows from now on.
[ -n "$CHOSEN" ] && export LANTERN_CHANNEL="$CHANNEL"

FULL=0
for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ "$a" = "--full" ] && FULL=1; done
REST=()
for a in "${ARGS[@]+"${ARGS[@]}"}"; do [ "$a" = "--full" ] || REST+=("$a"); done
if [ "${#ARGS[@]}" -eq 0 ] && [ "$FULL" = 0 ] && [ -d /opt/lantern/lib ] && [ -f /etc/systemd/system/lantern-api.service ]; then
  echo "Lantern is already installed; updating it."
  exec ./install.sh --update </dev/tty
fi
# Reattach the keyboard so the installer can ask for your password.
exec ./install.sh "${REST[@]+"${REST[@]}"}" </dev/tty
