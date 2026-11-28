#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${2:-$ROOT}"

if [[ -f "$INSTALL_DIR/docker-compose.yml" || -f "$INSTALL_DIR/compose.yml" ]]; then
  command -v docker >/dev/null || { echo "未找到 Docker CLI。" >&2; exit 1; }
  cd "$INSTALL_DIR"
  docker compose pull
  docker compose up -d
  echo "升级完成。compose 文件、.env、local-data 数据卷和 data 文件夹均已保留。"
  exit 0
fi

TMP="$(mktemp -d "${TMPDIR:-/tmp}/bpq-update.XXXXXXXX")"
cleanup() {
  case "$TMP" in
    "${TMPDIR:-/tmp}"/bpq-update.*) rm -rf -- "$TMP" ;;
    *) echo "临时目录路径异常，未删除：$TMP" >&2 ;;
  esac
}
trap cleanup EXIT

ARCHIVE="${1:-}"
if [[ -z "$ARCHIVE" ]]; then
  command -v gh >/dev/null || { echo "请从 GitHub Releases 下载 fault-assistant-linux-x64.tar.gz，再运行：bash upgrade.sh <tar.gz-path> [install-dir]。" >&2; exit 1; }
  TAG="$(gh release view --repo fengyeyingxiyang/bpq --json tagName --jq .tagName)"
  gh release download "$TAG" --repo fengyeyingxiyang/bpq --pattern 'fault-assistant-linux-x64.tar.gz' --dir "$TMP"
  ARCHIVE="$TMP/fault-assistant-linux-x64.tar.gz"
fi
[[ -f "$ARCHIVE" ]] || { echo "找不到更新包：$ARCHIVE" >&2; exit 1; }

mkdir "$TMP/unpacked"
tar -xzf "$ARCHIVE" -C "$TMP/unpacked"
NEW_BIN="$(find "$TMP/unpacked" -type f -name fault-assistant -print -quit)"
[[ -n "$NEW_BIN" ]] || { echo "压缩包里没有 Linux fault-assistant 程序。" >&2; exit 1; }
TARGET="$INSTALL_DIR/fault-assistant"
[[ -f "$TARGET" ]] || { echo "当前目录没有 fault-assistant；请在现有安装目录运行此脚本。" >&2; exit 1; }

mkdir -p "$INSTALL_DIR/.update-backup"
STAMP="$(date +%Y%m%d-%H%M%S)"
cp -p "$TARGET" "$INSTALL_DIR/.update-backup/fault-assistant-$STAMP"
install -m 0755 "$NEW_BIN" "$TARGET.new"
mv -f "$TARGET.new" "$TARGET"
echo "程序文件已更新。请重启服务；.env、data、local 和 manuals 均已保留，旧程序在 .update-backup。"

