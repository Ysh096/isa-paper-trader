from __future__ import annotations

from datetime import date, datetime
import argparse
import json
import os
import shutil
import sys

import uvicorn

from .calendar_krx import today_kst
from .config import DATA_DIR, ensure_dirs, get_db_path, get_lessons_path
from .db import Database
from .engine.backtest import run_deterministic_backtest
from .engine.ledger import PaperLedger
from .reporting.notifier import send_telegram_message
from .reporting.pages_publisher import publish_to_github_pages
from .runner import execute_daily_cycle, execute_weekly_cycle


def main(argv: list[str] | None = None) -> int:
    ensure_dirs()
    parser = argparse.ArgumentParser(prog="ai-paper-trader", description="16개월 Fact-First AI 페이퍼 트레이딩 시스템")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_daily = sub.add_parser("run-daily", help="일일 시황 수집 · AI 인과분석 · 가상 매매 · 텔레그램 발송")
    p_daily.add_argument("--date", type=str, default=None, help="실행 기준일 (YYYY-MM-DD, 기본 오늘 KST)")
    p_daily.add_argument("--as-of", type=str, default=None, help="시세 컷오프 날짜 (리플레이용 YYYY-MM-DD)")
    p_daily.add_argument("--mode", choices=["daily", "replay", "dry_run"], default="daily")
    p_daily.add_argument("--no-telegram", action="store_true", help="텔레그램 발송 생략")
    p_daily.add_argument("--no-pages", action="store_true", help="GitHub Pages 자동 푸시 생략")
    p_daily.add_argument("--skip-web-news", action="store_true", help="웹 뉴스 수집 생략 (시세 팩트만)")
    p_daily.add_argument("--force-trade", action="store_true", help="휴장일에도 강제 가상 체결 (리허설 전용)")
    p_daily.add_argument("--force-rerun", action="store_true", help="당일 이미 체결이 있어도 강제 재실행")

    p_week = sub.add_parser("run-weekly-audit", help="주간 자가 복기 실행 및 lessons.json 갱신")
    p_week.add_argument("--date", type=str, default=None, help="복기 기준일 (YYYY-MM-DD)")
    p_week.add_argument("--no-telegram", action="store_true")
    p_week.add_argument("--no-pages", action="store_true")

    sub.add_parser("status", help="현재 계좌 · 포지션 · 최근 실행 요약 출력")

    p_reset = sub.add_parser("reset-day1", help="리허설 데이터 초기화 후 Day 1 깨끗한 3,000만 원 상태로 리셋")
    p_reset.add_argument("--yes", action="store_true", help="확인 없이 즉시 초기화")

    p_serve = sub.add_parser("serve", help="로컬 웹 대시보드 서버 실행")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    p_bt = sub.add_parser("backtest", help="과거 N개월 실제 시세 기반 국면·리스크 락 워크포워드 백테스트")
    p_bt.add_argument("--months", type=int, default=12)
    p_bt.add_argument("--rebalance-days", type=int, default=5)

    p_pub = sub.add_parser("publish-pages", help="docs/ 정적 대시보드 스냅샷 생성 및 GitHub Pages 푸시")
    p_pub.add_argument("--no-push", action="store_true", help="git push 없이 로컬 docs/만 생성")

    p_tg = sub.add_parser("test-telegram", help="텔레그램 연결 테스트 메시지 발송")
    p_tg.add_argument("--text", default="✅ <b>AI Paper Trader</b> 텔레그램 알림 연동 테스트 성공! (초기 3,000만 원 · 중개형 ISA · 16개월 운용 준비 완료)")

    args = parser.parse_args(argv)

    if args.cmd == "run-daily":
        if args.mode == "replay" and not os.getenv("TRADER_DB_PATH"):
            print("오류: --mode replay는 실운영 DB 보호를 위해 TRADER_DB_PATH 환경변수 지정이 필수입니다.", file=sys.stderr)
            return 2
        rdate = date.fromisoformat(args.date) if args.date else today_kst()
        as_of = date.fromisoformat(args.as_of) if args.as_of else None
        res = execute_daily_cycle(
            run_date=rdate,
            mode=args.mode,
            as_of=as_of,
            notify_telegram=not args.no_telegram,
            publish_pages=(args.mode == "daily" and not args.no_pages),
            skip_web_news=args.skip_web_news,
            force_trade_on_holiday=args.force_trade,
            force_rerun=args.force_rerun,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "run-weekly-audit":
        adate = date.fromisoformat(args.date) if args.date else today_kst()
        res = execute_weekly_cycle(
            audit_date=adate,
            notify_telegram=not args.no_telegram,
            publish_pages=not args.no_pages,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "status":
        db = Database()
        ledger = PaperLedger(db)
        state = ledger.ensure_initialized()
        positions = ledger.get_positions()
        last_nav = db.fetch_one("SELECT * FROM daily_nav ORDER BY nav_date DESC LIMIT 1")
        last_run = db.fetch_one("SELECT * FROM runs ORDER BY created_at DESC LIMIT 1")
        print(
            json.dumps(
                {
                    "account": state,
                    "positions": list(positions.values()),
                    "latest_nav": last_nav,
                    "latest_run": last_run,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "reset-day1":
        if not args.yes:
            print("정말 초기화하려면 --yes 플래그를 붙여주세요.")
            return 1
        db_path = get_db_path()
        backup_path = None
        if db_path.exists():
            bdir = DATA_DIR / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            backup_path = bdir / f"pre-reset-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
            shutil.copy2(db_path, backup_path)
            os.chmod(backup_path, 0o600)
        db = Database()
        db.reset_all_paper_data()
        lp = get_lessons_path()
        if lp.exists():
            lp.unlink()
        ledger = PaperLedger(db)
        state = ledger.ensure_initialized()
        print(json.dumps({"reset": "OK", "backup": str(backup_path) if backup_path else None, "account": state}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "serve":
        uvicorn.run("src.web.app:app", host=args.host, port=args.port, reload=False, access_log=False)
        return 0

    if args.cmd == "backtest":
        res = run_deterministic_backtest(months=args.months, rebalance_every_n_days=args.rebalance_days)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "publish-pages":
        ok, msg = publish_to_github_pages(label=today_kst().isoformat(), push=not args.no_push)
        print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))
        return 0 if ok else 1

    if args.cmd == "test-telegram":
        ok, msg = send_telegram_message(args.text)
        print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False))
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
