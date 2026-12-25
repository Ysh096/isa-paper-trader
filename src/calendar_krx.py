from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import holidays

KST = ZoneInfo("Asia/Seoul")

# 한국거래소(KRX) 연말 휴장일(12월 31일, 주말이면 직전 평일) 및 근로자의 날(5월 1일) 포함
def _krx_special_holidays(year: int) -> set[date]:
    special: set[date] = {date(year, 5, 1)}  # 근로자의 날 (KRX 휴장)
    # 12월 31일 연말 휴장 (주말인 경우 직전 금요일이 연말 휴장일)
    dec31 = date(year, 12, 31)
    if dec31.weekday() == 5:  # 토
        special.add(date(year, 12, 30))
    elif dec31.weekday() == 6:  # 일
        special.add(date(year, 12, 29))
    else:
        special.add(dec31)
    return special


def is_krx_trading_day(d: date) -> tuple[bool, str]:
    """KRX 개장일 여부와 휴장 사유 반환."""
    if d.weekday() >= 5:
        return False, "주말(토/일)"
    kr_holidays = holidays.country_holidays("KR", years=[d.year])
    if d in kr_holidays:
        return False, f"공휴일({kr_holidays.get(d)})"
    if d in _krx_special_holidays(d.year):
        if d.month == 5 and d.day == 1:
            return False, "근로자의 날(KRX 휴장)"
        return False, "연말 휴장일(KRX)"
    return True, "개장일"


def today_kst() -> date:
    return datetime.now(KST).date()


def last_krx_trading_day(ref: date | None = None) -> date:
    d = ref or today_kst()
    while not is_krx_trading_day(d)[0]:
        d -= timedelta(days=1)
    return d


def next_krx_trading_day(ref: date | None = None) -> date:
    d = (ref or today_kst()) + timedelta(days=1)
    while not is_krx_trading_day(d)[0]:
        d += timedelta(days=1)
    return d


def months_elapsed(start_iso: str, current: date) -> int:
    """16개월 시계열 내 몇 번째 달인지(1-indexed, 실제 경과 일수 30.4375일 기준) 계산."""
    s = date.fromisoformat(start_iso)
    delta_days = (current - s).days
    if delta_days < 0:
        return 1
    return max(1, int(delta_days // 30.4375) + 1)
