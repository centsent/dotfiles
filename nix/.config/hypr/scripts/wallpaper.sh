#!/bin/bash

directory=~/Wallpapers
log_file=/tmp/wallpaper.log
lock_file="${XDG_RUNTIME_DIR:-/tmp}/hypr-wallpaper.lock"
interval=600
# This script loops for the lifetime of the session, so the log needs a cap.
max_log_bytes=262144
keep_log_lines=200

apply_random_wallpaper() {
  local random_background
  if random_background=$(select_random_wallpaper); then
    if awww img "$random_background" --transition-type grow --transition-fps 60 --transition-duration 1; then
      log "Successfully set wallpaper: $random_background"
      return 0
    else
      log "Error: Failed to set wallpaper: $random_background"
      return 1
    fi
  else
    log "Error: Failed to select random wallpaper"
    return 1
  fi
}

log() {
  if [ -f "$log_file" ] &&
    [ "$(stat -c %s "$log_file" 2>/dev/null || echo 0)" -gt "$max_log_bytes" ]; then
    tail -n "$keep_log_lines" "$log_file" >"$log_file.tmp" &&
      mv "$log_file.tmp" "$log_file"
  fi
  echo "$(date): $1" >>"$log_file"
}

check_dependencies() {
  if ! command -v awww &>/dev/null; then
    log "error: awww command not found"
    exit 1
  fi

  if ! command -v find &>/dev/null; then
    log "error: find command not found"
    exit 1
  fi

  if ! command -v shuf &>/dev/null; then
    log "error: shuf command not found"
    exit 1
  fi
}

wait_for_awww() {
  local retries=30
  local count=0

  while ! awww query &>/dev/null; do
    if [ $count -ge $retries ]; then
      log "error: awww daemon failed to initialize"
      exit 1
    fi
    log "Waiting for awww daemon to initialize ($count/$retries)"
    sleep 2
    ((count++))
  done
}

select_random_wallpaper() {
  local wallpaper

  if [ ! -d "$directory" ]; then
    log "error: directory $directory does not exist"
    return 1
  fi

  wallpaper=$(find "$directory" -type f \( -iname "*.jpg" -o -iname "*.png" -o -iname "*.jpeg" \) | shuf -n 1)

  if [ -z "$wallpaper" ] || [ ! -f "$wallpaper" ]; then
    log "warning: no valid wallpapers found in $directory"
    return 1
  fi

  echo "$wallpaper"
  return 0
}

main() {
  local mode="${1:-loop}"

  check_dependencies
  wait_for_awww

  if [ ! -d "$directory" ]; then
    log "error: directory $directory does not exist"
    exit 1
  fi

  if [ "$mode" = "--once" ]; then
    log "applying single random wallpaper"
    apply_random_wallpaper
    exit $?
  fi

  exec 9>"$lock_file"
  if ! flock -n 9; then
    log "wallpaper loop already running (lock: $lock_file); applying once instead"
    apply_random_wallpaper
    exit $?
  fi

  log "Starting wallpaper change loop, interval: $interval seconds"

  while true; do
    apply_random_wallpaper || true
    log "Waiting $interval seconds before changing wallpaper"
    sleep "$interval"
  done
}

main "$@"
