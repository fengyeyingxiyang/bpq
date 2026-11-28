#!/usr/bin/env bash
set -Eeuo pipefail
PACKAGE="${1:?package path required}"
INSTALL_DIR="${2:?install dir required}"
PARENT_PID="${3:?parent pid required}"
PORT="${4:-8080}"
VERSION="${5:?version required}"
EXPECTED_SHA="${6:?sha256 required}"
TARGET="$INSTALL_DIR/fault-assistant"
LOG="$INSTALL_DIR/.ota-update.log"
BACKUP_DIR="$INSTALL_DIR/.update-backup"
BACKUP=""
NEW_PID=""
TMP=""

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }
finish() {
  local status=$?
  trap - EXIT
  if (( status != 0 )); then
    if [[ -n "$BACKUP" && -f "$BACKUP" ]]; then
      log "OTA failed; restoring previous executable."
      if [[ -n "$NEW_PID" ]]; then kill "$NEW_PID" 2>/dev/null || true; fi
      cp -p -- "$BACKUP" "$TARGET"
      nohup "$TARGET" </dev/null >> "$LOG" 2>&1 &
      log "Previous executable restored and restarted."
    elif ! kill -0 "$PARENT_PID" 2>/dev/null && [[ -f "$TARGET" ]]; then
      log "OTA failed before replacement; restarting the existing executable."
      nohup "$TARGET" </dev/null >> "$LOG" 2>&1 &
    fi
  fi
  [[ -z "$TMP" ]] || rm -rf -- "$TMP"
  exit "$status"
}
trap finish EXIT

log "OTA helper started for version $VERSION; waiting for process $PARENT_PID."
deadline=$((SECONDS + 90))
while kill -0 "$PARENT_PID" 2>/dev/null; do
  (( SECONDS < deadline )) || { log "Old process did not exit in 90 seconds."; exit 1; }
  sleep 0.3
done
[[ -f "$PACKAGE" ]] || { log "OTA package is missing."; exit 1; }
[[ -f "$TARGET" ]] || { log "Installed executable was not found."; exit 1; }
command -v tar >/dev/null
command -v sha256sum >/dev/null

entries="$(tar -tzf "$PACKAGE")"
expected=$'manifest.json\nfault-assistant\nota_apply.sh'
[[ "$(printf '%s\n' "$entries" | LC_ALL=C sort)" == "$(printf '%s\n' "$expected" | LC_ALL=C sort)" ]] || {
  log "OTA archive file list is invalid."; exit 1;
}
TMP="$(mktemp -d "${TMPDIR:-/tmp}/bpq-ota.XXXXXXXX")"
tar -xOzf "$PACKAGE" fault-assistant > "$TMP/fault-assistant"
actual_sha="$(sha256sum "$TMP/fault-assistant" | awk '{print $1}')"
[[ "$actual_sha" == "$EXPECTED_SHA" ]] || { log "OTA executable SHA256 mismatch."; exit 1; }
[[ -s "$TMP/fault-assistant" ]] || { log "OTA executable is empty."; exit 1; }
chmod 0755 "$TMP/fault-assistant"

mkdir -p "$BACKUP_DIR"
stamp="$(date +%Y%m%d-%H%M%S)"
BACKUP="$BACKUP_DIR/fault-assistant-$stamp"
cp -p -- "$TARGET" "$BACKUP"
install -m 0755 "$TMP/fault-assistant" "$TARGET.new"
mv -f -- "$TARGET.new" "$TARGET"
log "New executable installed; starting health check."
nohup "$TARGET" </dev/null >> "$LOG" 2>&1 &
NEW_PID=$!

health_ok() {
  local status line body="" fd
  exec {fd}<>"/dev/tcp/127.0.0.1/$PORT" || return 1
  printf 'GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n' >&"$fd"
  IFS= read -r -t 3 status <&"$fd" || { exec {fd}>&-; return 1; }
  [[ "$status" == *" 200 "* ]] || { exec {fd}>&-; return 1; }
  while IFS= read -r -t 1 line <&"$fd"; do [[ -z "${line//$'\r'/}" ]] && break; done
  while IFS= read -r -t 1 line <&"$fd"; do body+="$line"; done
  exec {fd}>&-
  [[ "$body" == *"\"version\":\"$VERSION\""* ]]
}
deadline=$((SECONDS + 90))
healthy=0
while (( SECONDS < deadline )); do
  if ! kill -0 "$NEW_PID" 2>/dev/null; then break; fi
  if health_ok; then healthy=1; break; fi
  sleep 2
done
(( healthy == 1 )) || { log "Updated program health check failed; rolling back."; exit 1; }
log "OTA upgrade to $VERSION succeeded. Backup: $BACKUP"
