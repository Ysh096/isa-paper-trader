#!/usr/bin/env bash
set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"

cd "$PROJECT_DIR"
mkdir -p logs logs/unsent data/backups

DATE_STR="$(TZ=Asia/Seoul date +%Y-%m-%d)"
LOG_FILE="$PROJECT_DIR/logs/daily-${DATE_STR}.log"

wait_for_network() {
  local tries=0
  while [ "$tries" -lt 36 ]; do
    if curl -sf --max-time 5 https://query1.finance.yahoo.com >/dev/null 2>&1 || curl -sf --max-time 5 https://api.telegram.org >/dev/null 2>&1; then
      return 0
    fi
    tries=$((tries + 1))
    sleep 5
  done
  return 1
}

{
  echo "=== [$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')] AI Paper Trader Daily Run ==="
  if ! wait_for_network; then
    echo "WARN: Network readiness check timed out after 180s; proceeding with fail-safe gates."
  fi

  # SQLite 일일 안전 백업 (최근 30개 유지)
  if [ -f "$PROJECT_DIR/data/trader.db" ] && command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$PROJECT_DIR/data/trader.db" ".backup '$PROJECT_DIR/data/backups/trader-${DATE_STR}.db'" || true
    chmod 600 "$PROJECT_DIR/data/backups/trader-${DATE_STR}.db" 2>/dev/null || true
    find "$PROJECT_DIR/data/backups" -name 'trader-*.db' -mtime +30 -delete 2>/dev/null || true
  fi

  # 잠자기 방지 + 일일 파이프라인 실행
  /usr/bin/caffeinate -ims "$PROJECT_DIR/.venv/bin/python" -m src.cli run-daily

  # 90일 초과 로그 정리 & 30일 초과 raw_cache 압축
  find "$PROJECT_DIR/logs" -maxdepth 1 -name 'daily-*.log' -mtime +90 -delete 2>/dev/null || true
  find "$PROJECT_DIR/data/raw_cache" -name '*.json' -mtime +30 -exec gzip -f {} \; 2>/dev/null || true
  echo "=== [$(TZ=Asia/Seoul date '+%Y-%m-%d %H:%M:%S KST')] Done ==="
} >>"$LOG_FILE" 2>&1
