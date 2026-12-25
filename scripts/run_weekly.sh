#!/usr/bin/env bash
set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

cd "$PROJECT_DIR"
mkdir -p logs

DATE_STR="$(TZ=Asia/Seoul date +%Y-%m-%d)"
LOG_FILE="$PROJECT_DIR/logs/weekly-${DATE_STR}.log"

{
  echo "=== [$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')] AI Paper Trader Weekly Audit ==="
  /usr/bin/caffeinate -ims "$PROJECT_DIR/.venv/bin/python" -m src.cli run-weekly-audit
  find "$PROJECT_DIR/logs" -maxdepth 1 -name 'weekly-*.log' -mtime +180 -delete 2>/dev/null || true
  echo "=== [$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')] Done ==="
} >>"$LOG_FILE" 2>&1
