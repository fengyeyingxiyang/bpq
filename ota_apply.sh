#!/usr/bin/env bash
set -Eeuo pipefail
PACKAGE="${1:?package path required}"
INSTALL_DIR="${2:?install dir required}"
PARENT_PID="${3:?parent pid required}"
PORT="${4:-8080}"
VERSION="${5:?version required}"
TARGET="$INSTALL_DIR/fault-assistant"
LOG="$INSTALL_DIR/.ota-update.log"
WORK=""
BACKUP_ROOT=""
NEW_PID=""
SWAPPED=0
CHANGED=()
DELETED=()
TOUCHED=()

rotate_log() {
  local path="$1" size=0
  [[ -f "$path" ]] || return 0
  size="$(wc -c < "$path" 2>/dev/null || echo 0)"
  (( size >= 1048576 )) || return 0
  rm -f -- "$path.2"
  [[ ! -f "$path.1" ]] || mv -f -- "$path.1" "$path.2"
  mv -f -- "$path" "$path.1"
}
log() {
  mkdir -p "$INSTALL_DIR" 2>/dev/null || true
  rotate_log "$LOG"
  printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG" 2>/dev/null || true
}
keep_recent_backups() {
  local base="$INSTALL_DIR/.update-backup" name
  [[ -d "$base" ]] || return 0
  while IFS= read -r name; do
    [[ -n "$name" ]] || continue
    rm -rf -- "$base/$name" || log "Backup retention warning: could not remove $name"
  done < <(find "$base" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | LC_ALL=C sort -r | tail -n +4)
}
remove_legacy_release_files() {
  local name
  for name in "版本.txt" "使用说明.txt" "upgrade.ps1" "ota_apply.ps1"; do
    if [[ -f "$INSTALL_DIR/$name" ]]; then
      rm -f -- "$INSTALL_DIR/$name" && log "Removed obsolete release file: $name"
    fi
  done
}
safe_rel() {
  local rel="$1" part
  [[ -n "$rel" && "$rel" != /* && "$rel" != *\\* && "$rel" != *:* ]] || return 1
  [[ "$rel" == "fault-assistant" || "$rel" == _internal/* ]] || return 1
  IFS='/' read -r -a parts <<< "$rel"
  for part in "${parts[@]}"; do [[ -n "$part" && "$part" != "." && "$part" != ".." ]] || return 1; done
}
rollback() {
  local rel src dst
  [[ -n "$BACKUP_ROOT" ]] || return 0
  for rel in "${TOUCHED[@]}"; do
    src="$BACKUP_ROOT/$rel"
    dst="$INSTALL_DIR/$rel"
    if [[ -f "$src" ]]; then
      mkdir -p "$(dirname "$dst")"
      cp -a -- "$src" "$dst"
    else
      rm -f -- "$dst"
    fi
  done
}
finish() {
  local status=$?
  trap - EXIT
  if (( status != 0 )); then
    log "OTA failed (exit=$status)."
    if (( SWAPPED )); then
      [[ -z "$NEW_PID" ]] || kill "$NEW_PID" 2>/dev/null || true
      rollback || log "Rollback failed."
      if [[ -x "$TARGET" ]]; then nohup "$TARGET" </dev/null >> "$LOG" 2>&1 & log "Previous executable restarted (PID $!)."; fi
    elif [[ -x "$TARGET" ]] && ! kill -0 "$PARENT_PID" 2>/dev/null; then
      nohup "$TARGET" </dev/null >> "$LOG" 2>&1 & log "Existing executable restarted (PID $!)."
    fi
  fi
  [[ -z "$WORK" ]] || rm -rf -- "$WORK"
  exit "$status"
}
trap finish EXIT

log "Linux updater entered. PID=$$ ParentPid=$PARENT_PID Package=$PACKAGE InstallDir=$INSTALL_DIR"
[[ -f "$PACKAGE" && -x "$TARGET" ]] || { log "Package or installed executable is missing."; exit 1; }
command -v tar >/dev/null
command -v sha256sum >/dev/null
WORK="$(mktemp -d "${TMPDIR:-/tmp}/bpq-ota.XXXXXXXX")"
tar -tzf "$PACKAGE" > "$WORK/archive.list"
# Only regular files are allowed. A tar symlink/hardlink in payload/ could redirect
# extraction outside WORK before the later path and checksum checks run.
if ! tar -tvzf "$PACKAGE" | awk 'substr($0, 1, 1) != "-" { exit 1 }'; then
  log "OTA archive contains a non-regular entry; refusing extraction."
  exit 1
fi
while IFS= read -r member; do
  case "$member" in
    manifest.json|files.sha256|delete.list|ota_apply.sh) ;;
    payload/*)
      rel="${member#payload/}"
      safe_rel "$rel" || { log "Unsafe archive path: $member"; exit 1; }
      ;;
    *) log "Unexpected archive member: $member"; exit 1 ;;
  esac
done < "$WORK/archive.list"
tar -xzf "$PACKAGE" -C "$WORK" --no-same-owner
[[ -f "$WORK/manifest.json" && -f "$WORK/files.sha256" && -f "$WORK/delete.list" ]] || { log "OTA metadata missing."; exit 1; }
grep -Fq '"format": "bpq-ota-v2"' "$WORK/manifest.json" || { log "Unsupported OTA format."; exit 1; }
grep -Fq '"app_id": "bpq"' "$WORK/manifest.json" || { log "Wrong app id."; exit 1; }
grep -Fq '"platform": "linux-x64"' "$WORK/manifest.json" || { log "Wrong platform."; exit 1; }
grep -Fq "\"version\": \"$VERSION\"" "$WORK/manifest.json" || { log "Version mismatch."; exit 1; }
expected_helper="$(grep -o '"helper_sha256": "[0-9a-f]*"' "$WORK/manifest.json" | head -n1 | cut -d '"' -f4)"
actual_helper="$(sha256sum "$0" | awk '{print $1}')"
[[ -n "$expected_helper" && "$expected_helper" == "$actual_helper" ]] || { log "Updater helper SHA256 mismatch."; exit 1; }
if [[ -s "$WORK/files.sha256" ]]; then
  (cd "$WORK" && sha256sum -c files.sha256) || { log "Payload SHA256 validation failed."; exit 1; }
fi
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  rel="${line#*  payload/}"
  safe_rel "$rel" || { log "Invalid checksum manifest path: $line"; exit 1; }
  CHANGED+=("$rel")
done < "$WORK/files.sha256"
while IFS= read -r rel; do
  [[ -z "$rel" ]] && continue
  safe_rel "$rel" || { log "Unsafe delete path: $rel"; exit 1; }
  for prior in "${CHANGED[@]}"; do [[ "$prior" != "$rel" ]] || { log "Path is both changed and deleted: $rel"; exit 1; }; done
  DELETED+=("$rel")
done < "$WORK/delete.list"

full_update="$(grep -F '"full_update": true' "$WORK/manifest.json" || true)"
if [[ -z "$full_update" ]]; then
  BUILD_INFO="$INSTALL_DIR/_internal/app/build_info.json"
  [[ -f "$BUILD_INFO" ]] || { log "This delta requires an onedir base. Install the complete onedir package once first."; exit 1; }
  expected_base="$(grep -o '"base_commit": "[^"]*"' "$WORK/manifest.json" | head -n1 | cut -d '"' -f4)"
  current_base="$(grep -o '"commit": "[^"]*"' "$BUILD_INFO" | head -n1 | cut -d '"' -f4)"
  [[ -n "$expected_base" && "$current_base" == "$expected_base" ]] || { log "Base commit mismatch (installed=$current_base required=$expected_base)."; exit 1; }
fi

parent_is_running() {
  kill -0 "$PARENT_PID" 2>/dev/null || return 1
  # An orphaned zombie is no longer serving HTTP, even though kill -0 still sees its PID.
  local state
  state="$(ps -o stat= -p "$PARENT_PID" 2>/dev/null | awk '{print substr($1, 1, 1)}' || true)"
  [[ "$state" != "Z" && "$state" != "X" ]]
}
deadline=$((SECONDS + 120))
while parent_is_running; do
  (( SECONDS < deadline )) || { log "Old process did not exit in 120 seconds (state=$(ps -o stat= -p "$PARENT_PID" 2>/dev/null || echo unknown))."; exit 1; }
  sleep 0.3
done
log "Old process stopped or entered zombie state. Inspecting OTA archive."
TOUCHED=("${CHANGED[@]}" "${DELETED[@]}")
BACKUP_ROOT="$INSTALL_DIR/.update-backup/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_ROOT"
for rel in "${TOUCHED[@]}"; do
  src="$INSTALL_DIR/$rel"
  if [[ -f "$src" ]]; then mkdir -p "$BACKUP_ROOT/$(dirname "$rel")"; cp -a -- "$src" "$BACKUP_ROOT/$rel"; fi
done
SWAPPED=1
for rel in "${CHANGED[@]}"; do
  src="$WORK/payload/$rel"
  dst="$INSTALL_DIR/$rel"
  [[ -f "$src" ]] || { log "Payload file missing: $rel"; exit 1; }
  mkdir -p "$(dirname "$dst")"
  cp -a -- "$src" "$dst.new"
  mv -f -- "$dst.new" "$dst"
done
for rel in "${DELETED[@]}"; do rm -f -- "$INSTALL_DIR/$rel"; done
log "Applied changed=${#CHANGED[@]} deleted=${#DELETED[@]}. Starting updated program."
nohup "$TARGET" </dev/null >> "$LOG" 2>&1 &
NEW_PID=$!
health_ok() {
  local status line="" body="" fd
  exec {fd}<>"/dev/tcp/127.0.0.1/$PORT" || return 1
  printf 'GET /api/health HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n' >&"$fd"
  IFS= read -r -t 3 status <&"$fd" || { exec {fd}>&-; return 1; }
  [[ "$status" == *" 200 "* ]] || { exec {fd}>&-; return 1; }
  while IFS= read -r -t 1 line <&"$fd"; do [[ -z "${line//$'\r'/}" ]] && break; done
  # HTTP JSON responses may end without a newline; read must retain the final partial line at EOF.
  while IFS= read -r -t 1 line <&"$fd" || [[ -n "$line" ]]; do body+="$line"; done
  exec {fd}>&-
  printf '%s' "$body" | grep -Eq '"ok"[[:space:]]*:[[:space:]]*true' || return 1
  local actual_version
  actual_version="$(printf '%s\n' "$body" | sed -nE 's/.*"version"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' | head -n1)"
  [[ "$actual_version" == "$VERSION" ]]
}
deadline=$((SECONDS + 120))
healthy=0
while (( SECONDS < deadline )); do
  kill -0 "$NEW_PID" 2>/dev/null || break
  if health_ok; then healthy=1; break; fi
  sleep 2
done
(( healthy == 1 )) || { log "New program startup/health check failed."; exit 1; }
log "OTA $VERSION succeeded. Backup: $BACKUP_ROOT"
keep_recent_backups
log "Backup retention completed; the newest 3 successful update backups are kept."
remove_legacy_release_files
