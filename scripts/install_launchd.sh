#!/usr/bin/env bash
set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LAUNCH_DIR="$HOME/Library/LaunchAgents"
DAILY_PLIST="$LAUNCH_DIR/com.ai-paper-trader.daily.plist"
WEEKLY_PLIST="$LAUNCH_DIR/com.ai-paper-trader.weekly.plist"
DASH_PLIST="$LAUNCH_DIR/com.ai-paper-trader.dashboard.plist"
UID_NUM="$(id -u)"

mkdir -p "$LAUNCH_DIR" "$PROJECT_DIR/logs" "$PROJECT_DIR/data"
chmod 700 "$PROJECT_DIR/data" "$PROJECT_DIR/logs"
chmod +x "$PROJECT_DIR/scripts/run_daily.sh" "$PROJECT_DIR/scripts/run_weekly.sh"

# 구버전 라벨이 남아 있다면 안전하게 정리
for legacy in "$LAUNCH_DIR"/com.*.ai-paper-trader.*.plist; do
  [ -e "$legacy" ] || continue
  launchctl bootout "gui/$UID_NUM" "$legacy" 2>/dev/null || true
  rm -f "$legacy"
done

if [[ "${1:-install}" == "uninstall" ]]; then
  for p in "$DAILY_PLIST" "$WEEKLY_PLIST" "$DASH_PLIST"; do
    launchctl bootout "gui/$UID_NUM" "$p" 2>/dev/null || true
    rm -f "$p"
  done
  echo "Uninstalled AI Paper Trader LaunchAgents."
  exit 0
fi

# 1) 매일 평일(월-금) 15:45 KST 자동 실행 (KRX 15:30 공식 종가 + 미국 직전장 마감 모두 확정 후 실행 → 가격 왜곡/미리보기 편향 0)
cat >"$DAILY_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.ai-paper-trader.daily</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${PROJECT_DIR}/scripts/run_daily.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR}</string>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>45</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>15</integer><key>Minute</key><integer>45</integer></dict>
  </array>
  <key>StandardOutPath</key>
  <string>${PROJECT_DIR}/logs/launchd-daily.out.log</string>
  <key>StandardErrorPath</key>
  <string>${PROJECT_DIR}/logs/launchd-daily.err.log</string>
</dict>
</plist>
EOF

# 2) 매주 일요일 21:00 KST 주간 자가 복기
cat >"$WEEKLY_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.ai-paper-trader.weekly</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${PROJECT_DIR}/scripts/run_weekly.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR}</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key><integer>0</integer>
    <key>Hour</key><integer>21</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>${PROJECT_DIR}/logs/launchd-weekly.out.log</string>
  <key>StandardErrorPath</key>
  <string>${PROJECT_DIR}/logs/launchd-weekly.err.log</string>
</dict>
</plist>
EOF

# 3) 로컬 웹 대시보드 상시 실행 (http://127.0.0.1:8765)
cat >"$DASH_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.ai-paper-trader.dashboard</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PROJECT_DIR}/.venv/bin/python</string>
    <string>-m</string>
    <string>src.cli</string>
    <string>serve</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>8765</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${PROJECT_DIR}/logs/launchd-dashboard.out.log</string>
  <key>StandardErrorPath</key>
  <string>${PROJECT_DIR}/logs/launchd-dashboard.err.log</string>
</dict>
</plist>
EOF

for p in "$DAILY_PLIST" "$WEEKLY_PLIST" "$DASH_PLIST"; do
  launchctl bootout "gui/$UID_NUM" "$p" 2>/dev/null || true
  launchctl bootstrap "gui/$UID_NUM" "$p"
done

echo "Installed & started LaunchAgents:"
echo "  - Daily (Mon-Fri 15:45 KST): $DAILY_PLIST"
echo "  - Weekly Audit (Sun 21:00 KST): $WEEKLY_PLIST"
echo "  - Dashboard (http://127.0.0.1:8765): $DASH_PLIST"
