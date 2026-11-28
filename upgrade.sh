#!/usr/bin/env bash
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${2:-$ROOT}"
if [[ -f "$INSTALL_DIR/docker-compose.yml" || -f "$INSTALL_DIR/compose.yml" ]]; then
  command -v docker >/dev/null || { echo "未找到 Docker CLI。" >&2; exit 1; }
  cd "$INSTALL_DIR"
  docker compose pull && docker compose up -d
  echo "升级完成。compose 配置和数据卷均已保留。"
  exit 0
fi
ARCHIVE="${1:-}"
if [[ -z "$ARCHIVE" ]]; then
  command -v gh >/dev/null || { echo "请下载 fault-assistant-linux-x64.tar.gz，然后运行 bash upgrade.sh <tar.gz-path> [install-dir]。" >&2; exit 1; }
  TAG="$(gh release view --repo fengyeyingxiyang/bpq --json tagName --jq .tagName)"
  gh release download "$TAG" --repo fengyeyingxiyang/bpq --pattern 'fault-assistant-linux-x64.tar.gz' --dir "${TMPDIR:-/tmp}"
  ARCHIVE="${TMPDIR:-/tmp}/fault-assistant-linux-x64.tar.gz"
fi
[[ -f "$ARCHIVE" ]] || { echo "找不到更新包：$ARCHIVE" >&2; exit 1; }
TARGET="$INSTALL_DIR/fault-assistant"
TARGET_INTERNAL="$INSTALL_DIR/_internal"
[[ -f "$TARGET" ]] || { echo "当前安装目录没有 fault-assistant。" >&2; exit 1; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/bpq-migrate.XXXXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT
tar -xzf "$ARCHIVE" -C "$TMP"
NEW_BIN="$(find "$TMP" -type f -name fault-assistant -print -quit)"
[[ -n "$NEW_BIN" ]] || { echo "压缩包里没有 Linux fault-assistant 程序。" >&2; exit 1; }
NEW_INTERNAL="$(dirname "$NEW_BIN")/_internal"
[[ -d "$NEW_INTERNAL" ]] || { echo "压缩包不是新版 onedir 安装包（缺少 _internal）。" >&2; exit 1; }
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="$INSTALL_DIR/.update-backup/$STAMP"
mkdir -p "$BACKUP"
cp -a "$TARGET" "$BACKUP/fault-assistant"
[[ ! -d "$TARGET_INTERNAL" ]] || cp -a "$TARGET_INTERNAL" "$BACKUP/_internal"
LOG="$INSTALL_DIR/.ota-update.log"
printf '[%s] Full package migration started. Package=%s\n' "$(date '+%F %T')" "$ARCHIVE" >> "$LOG"
target_real="$(readlink -f "$TARGET")"
PIDS=()
while read -r pid; do
  [[ -n "$pid" ]] || continue
  process_real="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
  if [[ "$process_real" == "$target_real" ]]; then kill "$pid" 2>/dev/null || true; PIDS+=("$pid"); fi
done < <(pgrep -x fault-assistant || true)
for pid in "${PIDS[@]}"; do
  deadline=$((SECONDS + 30))
  while kill -0 "$pid" 2>/dev/null; do
    (( SECONDS < deadline )) || { echo "旧程序 PID=$pid 未能退出，请先由服务管理器停止。" >&2; exit 1; }
    sleep 0.3
  done
done
install -m 0755 "$NEW_BIN" "$TARGET.new"
mv -f "$TARGET.new" "$TARGET"
rm -rf "$TARGET_INTERNAL.new"
cp -a "$NEW_INTERNAL" "$TARGET_INTERNAL.new"
rm -rf "$TARGET_INTERNAL"
mv "$TARGET_INTERNAL.new" "$TARGET_INTERNAL"
NEW_ROOT="$(dirname "$NEW_BIN")"
for helper in upgrade.ps1 upgrade.sh ota_apply.ps1 ota_apply.sh; do
  src="$NEW_ROOT/$helper"; dst="$INSTALL_DIR/$helper"
  if [[ -f "$src" ]] && [[ "$(readlink -f "$src")" != "$(readlink -m "$dst")" ]]; then cp -f -- "$src" "$dst"; fi
done
nohup "$TARGET" </dev/null >> "$LOG" 2>&1 &
echo "迁移完成，已启动新版程序 PID=$!。 .env、data、local、manuals 均已保留。"
echo "旧程序备份：$BACKUP"
