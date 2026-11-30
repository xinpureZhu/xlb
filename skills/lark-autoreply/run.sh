#!/bin/bash
# Personal-account Feishu autoreply daemon launcher (launchd / manual).
set -uo pipefail

export HOME="/Users/xinpure"
export PATH="/Users/xinpure/.local/share/fnm/aliases/default/bin:/Users/xinpure/.local/bin:/Users/xinpure/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

ROOT="/Users/xinpure/Project/xlb"
CONFIG="${LARK_AUTOREPLY_CONFIG:-$HOME/.config/lark-autoreply/config.json}"
STATE="${LARK_AUTOREPLY_STATE:-$HOME/.local/state/lark-autoreply/state.json}"
LOCK="$HOME/.local/state/lark-autoreply/.lock"

mkdir -p "$HOME/Library/Logs/xlb" "$(dirname "$STATE")" "$(dirname "$LOCK")"
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -d "$LOCK" ]; then
    echo "[skip] autoreply daemon already running ($LOCK)"
    exit 0
  fi
  echo "[error] cannot create lock: $LOCK"
  exit 1
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

if [ ! -f "$CONFIG" ]; then
  echo "[error] config not found: $CONFIG (copy skills/lark-autoreply/config.example.json)"
  exit 1
fi

cd "$ROOT" || exit 1
echo "[start] $(date '+%F %T') config=$CONFIG"
exec python3 skills/lark-autoreply/scripts/autoreply.py --config "$CONFIG" --state "$STATE" "$@"