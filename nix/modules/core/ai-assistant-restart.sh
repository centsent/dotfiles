#!/usr/bin/env bash
# Reload the running AI Hub (ai-telegram-assistant.service) so it serves the code just synced.
#
# The venv holds ai_hub as an editable install of ~/workspace/ai-hub/src: new code is on
# disk at once, but the running process keeps the routes it imported at startup, so new
# hub API routes answer 404 until the service restarts.
#
# Usage: ai-assistant-restart <venv-dir>
#   AI_ASSISTANT_NO_RESTART=1     skip (e.g. syncing while debugging the live service)
#   AI_ASSISTANT_FORCE_RESTART=1  restart even while agent runs are in progress
# Exit codes: 0 restarted or nothing to do, 1 synced code fails to import (service kept),
#             75 agent runs in progress (rerun when they finish, or force).
set -euo pipefail

SERVICE="ai-telegram-assistant.service"
VENV_DIR="${1:?usage: ai-assistant-restart <venv-dir>}"
ENV_FILE="${AI_ASSISTANT_ENV_FILE:-$HOME/.config/ai-assistant/env}"
NAME="ai-assistant-restart"

if [ "${AI_ASSISTANT_NO_RESTART:-0}" = "1" ]; then
  echo "$NAME: skipped (AI_ASSISTANT_NO_RESTART=1); restart $SERVICE yourself to load the new code"
  exit 0
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "$NAME: no systemd on this machine; restart ai-assistant-run yourself to load the new code"
  exit 0
fi

if ! systemctl --user is-active --quiet "$SERVICE"; then
  echo "$NAME: $SERVICE is not running; nothing to reload (start it with: systemctl --user enable --now $SERVICE)"
  exit 0
fi

# Never replace a working hub with code that cannot start.
if ! "$VENV_DIR/bin/python" -c 'import ai_hub.ai_assistant, ai_hub.web.hub_api'; then
  echo "$NAME: the synced code fails to import (see above); kept the running $SERVICE. Fix it, then rerun ai-assistant-sync." >&2
  exit 1
fi

# Read one KEY=value from the env file without sourcing it; strips surrounding quotes.
env_value() {
  [ -r "$ENV_FILE" ] || return 0
  sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | sed -e "s/^['\"]//" -e "s/['\"]$//"
}

if [ "${AI_ASSISTANT_FORCE_RESTART:-0}" != "1" ]; then
  port="$(env_value AI_HUB_WEB_PORT)"
  token="$(env_value AI_HUB_WEB_TOKEN)"
  # The token goes to curl on stdin (-H @-), never in argv where `ps` would show it.
  if status_json="$(
    if [ -n "$token" ]; then printf 'Authorization: Bearer %s\n' "$token"; fi |
      curl -sf --max-time 5 -H @- "http://127.0.0.1:${port:-8425}/api/v1/waybar/status"
  )"; then
    runs="$(printf '%s' "$status_json" |
      "$VENV_DIR/bin/python" -c 'import json, sys; print(int(json.load(sys.stdin).get("active_runs") or 0))' 2>/dev/null ||
      echo 0)"
    if [ "$runs" -gt 0 ]; then
      echo "$NAME: $runs runs in progress on the hub; a restart would cancel them. Rerun ai-assistant-restart when they finish, or set AI_ASSISTANT_FORCE_RESTART=1." >&2
      exit 75
    fi
  fi
  # If the hub cannot be asked, it is down, or it rejects the token because the env file
  # (the service's own) changed after it started. Either way restarting is the fix.
fi

systemctl --user restart "$SERVICE"
echo "$NAME: restarted $SERVICE; it now serves the synced code"
