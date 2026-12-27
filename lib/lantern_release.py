#!/usr/bin/env python3
"""Which Lantern version an install should be on.

Every install follows a channel:
  stable    (the default) the newest published GitHub release, tagged vX.Y.Z.
            Drafts and pre-releases are never picked.
  <branch>  that branch's newest commit, e.g. `main` for unreleased work.
            Only set on the Pi itself, with `lantern channel <branch>`.

The channel is kept in /etc/lantern/channel (root-owned; no file = stable).
Used by lantern-priv (as root, to install) and lantern-api (to say whether an
update is available), so both always agree.

    python3 -I lantern_release.py resolve   ->  KEY=value lines for the shell
"""
import json
import os
import re
import subprocess
import sys
import urllib.request

REPO = "MarkJabo/lantern"
CHANNEL_FILE = os.environ.get("LANTERN_CHANNEL_FILE", "/etc/lantern/channel")
STABLE = "stable"
UA = {"User-Agent": "lantern-updater"}
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")          # a release: plain X.Y.Z only
VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?$")


def valid_channel(name):
    return name == STABLE or (bool(BRANCH_RE.match(name)) and ".." not in name and not name.endswith((".", "/")))


def read_channel(path=None):
    try:
        with open(path or CHANNEL_FILE) as f:
            name = f.read().strip()
    except OSError:
        return STABLE
    return name if name and valid_channel(name) else STABLE


def version_key(v):
    """Sortable key for "1.2.3", "v1.2.3" or "1.2.3-dev" (a pre-release sorts
    below its plain version, as in semver); None for anything else."""
    m = VER_RE.match((v or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0 if m.group(4) else 1)


def is_newer(candidate, installed):
    """True only when both are X.Y.Z versions and the candidate is higher."""
    c, i = version_key(candidate), version_key(installed)
    return bool(c and i and c > i)


# ------------------------------------------------------------------ network
def _get(url, accept=None, timeout=10):
    headers = dict(UA)
    if accept:
        headers["Accept"] = accept
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read(200_000).decode(errors="replace"), r.geturl()


def _ls_remote(ref):
    try:
        out = subprocess.run(["git", "ls-remote", f"https://github.com/{REPO}.git", ref, ref + "^{}"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    shas = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        shas[name] = sha
    # An annotated tag's own object isn't a commit; ^{} is the commit it points at.
    sha = shas.get(ref + "^{}") or shas.get(ref)
    return sha if sha and SHA_RE.match(sha) else None


def commit_of(ref, git_ref):
    try:
        sha, _ = _get(f"https://api.github.com/repos/{REPO}/commits/{ref}", "application/vnd.github.sha")
        sha = sha.strip()
        if SHA_RE.match(sha):
            return sha
    except Exception:
        pass
    return _ls_remote(git_ref)


def latest_release_tag():
    """The newest published release's tag, or None. The API first; the
    /releases/latest redirect (no API rate limit) when that fails."""
    try:
        body, _ = _get(f"https://api.github.com/repos/{REPO}/releases/latest", "application/vnd.github+json")
        tag = json.loads(body).get("tag_name", "")
        if TAG_RE.match(tag or ""):
            return tag
    except Exception:
        pass
    try:
        _, final = _get(f"https://github.com/{REPO}/releases/latest")
        m = re.search(r"/releases/tag/([^/?#]+)$", final)
        if m and TAG_RE.match(m.group(1)):
            return m.group(1)
    except Exception:
        pass
    return None


OFFLINE = "Couldn't reach GitHub. Check the internet connection."


def github_reachable():
    try:
        _get("https://github.com/", timeout=8)
        return True
    except Exception:
        return False


def resolve(channel=None):
    """{"channel", "ref", "commit", "version", "error"} for the channel's newest version.
    ref is what to download (a tag or a commit); commit may be None for a tag."""
    channel = channel or read_channel()
    out = {"channel": channel, "ref": None, "commit": None, "version": None, "error": None}
    if channel == STABLE:
        tag = latest_release_tag()
        if not tag:
            out["error"] = ("Couldn't find a Lantern release on GitHub" if github_reachable() else OFFLINE)
            return out
        out["version"] = tag.lstrip("v")
        out["commit"] = commit_of(tag, f"refs/tags/{tag}")
        out["ref"] = out["commit"] or tag
        return out
    sha = commit_of(channel, f"refs/heads/{channel}")
    if not sha:
        out["error"] = f"Couldn't find branch {channel} on GitHub" if github_reachable() else OFFLINE
        return out
    out["commit"] = out["ref"] = sha
    try:
        body, _ = _get(f"https://raw.githubusercontent.com/{REPO}/{sha}/VERSION")
        out["version"] = body.strip()[:32] or None
    except Exception:
        pass
    return out


def update_available(installed_version, installed_commit, latest):
    """Stable: only a higher release version (never back down from a newer build,
    e.g. after following main). A branch: any different commit."""
    if latest.get("error"):
        return False
    if latest.get("channel", STABLE) == STABLE:
        if latest.get("commit") and latest["commit"] == installed_commit:
            return False  # already that exact release, whatever its VERSION file says
        return is_newer(latest.get("version"), installed_version)
    return bool(latest.get("commit") and latest["commit"] != installed_commit)


def main(argv):
    if argv[1:2] == ["resolve"]:
        # resolve [INSTALLED_VERSION INSTALLED_COMMIT]: also says whether it's an update.
        r = resolve()
        if len(argv) >= 4:
            r["available"] = "1" if update_available(argv[2], argv[3], r) else "0"
        for k in ("channel", "ref", "commit", "version", "error", "available"):
            if k not in r:
                continue
            # Safe for `read` by construction (never eval'd): only these characters go out.
            v = re.sub(r"[^A-Za-z0-9._/ ,()'-]", "", str(r[k] or ""))
            print(f"{k.upper()}={v}")
        return 0 if not r["error"] else 1
    if argv[1:2] == ["valid"] and len(argv) == 3:
        return 0 if valid_channel(argv[2]) else 1
    print("usage: lantern_release.py resolve | valid <channel>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
