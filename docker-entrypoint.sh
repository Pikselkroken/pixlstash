#!/bin/bash
set -e

# Platformdirs default config path (mirrors a regular Linux install):
# ~/.config/pixlstash/server-config.json
# Override by setting PIXLSTASH_CONFIG in the environment.
CONFIG_PATH="${PIXLSTASH_CONFIG:-${HOME}/.config/pixlstash/server-config.json}"
HOST="${PIXLSTASH_HOST:-0.0.0.0}"
PORT="${PIXLSTASH_PORT:-9537}"

export PIXLSTASH_IN_DOCKER=1

# PyTorch's inductor cache code calls getpass.getuser() at import time.
# If the container is started with --user <uid> and that uid has no /etc/passwd
# entry (e.g. the host user's UID), getpwuid() raises KeyError and the process
# crashes before it even starts.  Setting USER ensures getpass.getuser() returns
# a valid string without touching /etc/passwd.
export USER="${USER:-pixlstash}"

CONFIG_DIR="$(dirname "$CONFIG_PATH")"
mkdir -p "$CONFIG_DIR"

# PixlStash refuses to start when its *default* config directory is group/world-
# accessible (the hub holds credentials); a custom PIXLSTASH_CONFIG location is
# only required not to be group/world-writable.  mkdir under the default umask
# leaves 0755, and the demo image bakes the directory in at 0755, so tighten it
# on every start.
chmod 700 "$CONFIG_DIR" || echo "warning: could not chmod 700 $CONFIG_DIR - PixlStash may refuse to start" >&2

# Write a default config on first run with Docker-appropriate settings
# (host 0.0.0.0 so the server is reachable from outside the container).
# If the config already exists it is left untouched so user edits survive restarts.
# An empty one holds no edits: older images left one behind when the first run hit
# a full disk.
if [ ! -s "$CONFIG_PATH" ]; then
    echo "Creating default server config at $CONFIG_PATH"
    # Before the config exists, or the anonymous install ID is classed as an
    # upgrade rather than a new install. Never fatal: telemetry is optional.
    python -m pixlstash.telemetry "$CONFIG_PATH" || echo "warning: could not record the install ID" >&2
    # Default image_root mirrors what Server._init_server_config uses:
    # os.path.join(config_dir, "images")
    DEFAULT_IMAGE_ROOT="$(dirname "$CONFIG_PATH")/images"
    IMAGE_ROOT="${PIXLSTASH_IMAGE_ROOT:-$DEFAULT_IMAGE_ROOT}"
    mkdir -p -m 700 "$IMAGE_ROOT"
    # Written beside it and moved into place, so a start that is cut short never
    # leaves a part of the file under its real name.
    cat > "$CONFIG_PATH.tmp" <<EOF
{
  "host": "$HOST",
  "port": $PORT,
  "log_level": "info",
  "log_file": null,
  "require_ssl": false,
  "cookie_samesite": "Lax",
  "cookie_secure": false,
  "image_root": "$IMAGE_ROOT",
  "default_device": "auto",
  "min_free_disk_gb": 1.0,
  "min_free_vram_mb": 1024.0,
  "cors_origins": [],
  "watch_folders": []
}
EOF
    mv "$CONFIG_PATH.tmp" "$CONFIG_PATH"
fi

exec python -m pixlstash.app --server-config "$CONFIG_PATH" "$@"
