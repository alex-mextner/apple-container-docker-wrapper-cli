#!/usr/bin/env bash
# =============================================================================
# install.sh — put the docker->container shim on PATH as `docker`.
# =============================================================================
#
# By default installs a symlink at /usr/local/bin/docker pointing at this repo's
# bin/docker, so the checked-out script IS the running binary (edit in place to
# update). If an existing `docker` (e.g. OrbStack / Docker Desktop) already lives
# at the target, it is backed up to <target>.pre-container-shim first — NEVER
# clobbered. Uninstall restores the backup.
#
# Usage:
#   ./install.sh                 # symlink to /usr/local/bin/docker (sudo if needed)
#   PREFIX=~/.local/bin ./install.sh   # install elsewhere (must be on PATH ahead of OrbStack)
#   ./install.sh --uninstall     # remove the symlink, restore any backup
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$SCRIPT_DIR/bin/docker"
PREFIX="${PREFIX:-/usr/local/bin}"
TARGET="$PREFIX/docker"
BACKUP="$TARGET.pre-container-shim"

err()  { printf '\033[0;31m[install]\033[0m %s\n' "$*" >&2; }
info() { printf '\033[0;34m[install]\033[0m %s\n' "$*"; }
ok()   { printf '\033[0;32m[install]\033[0m %s\n' "$*"; }

# Run a command, escalating to sudo only when the target dir is not writable.
maybe_sudo() {
  if [ -w "$PREFIX" ]; then "$@"; else sudo "$@"; fi
}

uninstall() {
  if [ -L "$TARGET" ] && [ "$(readlink "$TARGET")" = "$SRC" ]; then
    maybe_sudo rm -f "$TARGET"
    ok "Removed shim symlink $TARGET"
  else
    info "No shim symlink at $TARGET (nothing to remove)"
  fi
  if [ -e "$BACKUP" ]; then
    maybe_sudo mv "$BACKUP" "$TARGET"
    ok "Restored previous docker from $BACKUP"
  fi
  exit 0
}

[ "${1:-}" = "--uninstall" ] && uninstall

[ -f "$SRC" ] || { err "shim not found at $SRC"; exit 1; }
command -v container >/dev/null 2>&1 || \
  err "WARNING: Apple 'container' not found in PATH — install https://github.com/apple/container"
chmod +x "$SRC"

# Back up an existing real docker (regular file or foreign symlink) once.
if [ -e "$TARGET" ] || [ -L "$TARGET" ]; then
  if [ -L "$TARGET" ] && [ "$(readlink "$TARGET")" = "$SRC" ]; then
    ok "Shim already installed at $TARGET"
    exit 0
  fi
  if [ ! -e "$BACKUP" ]; then
    info "Backing up existing docker -> $BACKUP"
    maybe_sudo mv "$TARGET" "$BACKUP"
  else
    info "Backup already exists at $BACKUP — leaving it, removing current $TARGET"
    maybe_sudo rm -f "$TARGET"
  fi
fi

maybe_sudo ln -s "$SRC" "$TARGET"
ok "Installed: $TARGET -> $SRC"
info "Verify: docker --version   (should say 'build container-shim')"
info "Restore the previous docker any time with: $0 --uninstall"
