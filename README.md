# AI Paper Trader (16개월 Fact-First 적응형 페이퍼 트레이딩 시스템)

2026년 12월 28일부터 2028년 4월 28일까지(16개월) 중개형 ISA(초기 가상 자본 **3,000만 원**)를 기준으로 매일 자동 시황·업황을 수집하고, **근본 원인(Fact-First) + 4대 시장 국면 전환 + 주간 자가 복기**로 가상 매매를 수행하는 무인 시스템입니다.

## 핵심 설계

1. **계좌 & 유니버스 (중개형 ISA · KRX 상장 ETF 18종 · 한국 개별주 제외)**
   - **미국 · 글로벌 메인 엔진 (70-80%):** S&P500, 나스닥100, 미국테크TOP10(빅테크), 미국필라델피아반도체(SOX), 미국AI전력핵심인프라, 미국나스닥100레버리지(2x), 금현물, WTI원유, 구리실물, 미국30년국채, CD금리액티브(파킹)
   - **한국 수출 주도 섹터 (0-25% 선별 · 합산 30% 상한):** KODEX 반도체, SOL 조선TOP3플러스, PLUS K방산, KODEX AI전력핵심설비, KODEX 레버리지(제한적), KODEX 200선물인버스2X(`RISK_OFF` 전용)
   - **벤치마크:** S&P500 70% + PLUS 고배당주 30% (매일 수익률·알파·MDD 비교)
   - **분배금:** 분배락일 기준으로 전일 보유 수량만큼 현금 입금(ISA 손익통산 포함), 벤치마크는 당일 종가로 재투자
   - **ISA 세금/비용 모델:** 위탁수수료 0.005%, 슬리피지 0.08%, 손익통산 + 200만 원 비과세 + 초과분 9.9% 분리과세 추정 반영

2. **Fact-First 인과분석 파이프라인 (Gemini 메인 · Claude 비상 폴백)**
   - 매일 시세/지표(yfinance 일봉 + 네이버 금융 무지연 실시간 KRX ETF 시세 병합), 7대 섹터 근본 업황(빅테크 AI CAPEX, 반도체 D램·낸드·SOX, 조선 신조선가·BDI·수주, AI 전력망·변압기, 원유·구리·금, 방산, 거시·금리), 주도주 레이더 TOP 7, 유명 투자자·리더 발언(Druckenmiller, Howard Marks, Ray Dalio, Buffett, Ackman, Burry, Cathie Wood, Jensen Huang, Elon Musk, Tom Lee, Gundlach) 수집
   - **URL 환각 검증 게이트:** 수집된 실제 URL 목록에 없는 뉴스/발언은 코드 레벨에서 즉시 폐기
   - **근거 락 & 정치 노이즈 필터:** 모든 팩트를 `hard_data`(실측·업황) / `enacted_policy`(발효 정책) / `political_rhetoric`(구두 발언·엄포) 3등급으로 분류. 신규 위험자산 매수는 구두 발언을 제외한 검증 팩트 최소 2개(그중 `hard_data` 최소 1개 필수) + 확신도 0.62 이상 필수이며, 구두 발언만 근거로 한 AI 패닉 매도도 코드 레벨에서 차단. 최근 4거래일 시황 진단을 함께 제공해 말 바꾸기 노이즈를 판별
   - **LLM 우선순위:** `agy` CLI (`gemini-4-neon-high` → `gemini-4-carbon-high`) → `GEMINI_API_KEY` → 모든 Gemini 실패 시에만 `claude` CLI 비상 폴백

3. **16개월 적응형 구조 & 하드코딩 리스크 락 (`config/risk_locks.yaml`)**
   - **4대 시장 국면 자동 판정:** `RISK_ON`, `ROTATION`, `COMMODITY`, `RISK_OFF`
   - **16개월 글라이드패스:** 1-12개월 수익 추구 → 13-14개월 레버리지 상한 50% 축소 → 15-16개월 레버리지 0% 원금 방어
   - **하드코딩 리스크 락 (AI 수정 불가):** 미수 금지(현금 3% 버퍼), 하드 손절(-7.5% / 레버리지 -10%), 트레일링 스탑(+12% 도달 후 -6%/-8%), MDD 서킷브레이커(-8% 경고 / -13% 락다운 / -18% 위험자산 50% 강제 축소)
   - **주간 자가 복기:** 매주 일요일 21:00 매매 성과·Thesis 복기 → `data/lessons.json` 자동 갱신

4. **무인 실행 & 관측성**
   - **macOS `launchd`:** 평일 15:05 KST 자동 실행(KRX 정규장 LP 호가 마감 15:20 전 실시간 시세로 판단 후, AI 분석 완료 직후 15:08-15:10 재조회 실시간가로 체결 · 휴장일 자동 감지·주문 보류) + 일요일 21:00 주간 복기 + 로컬 웹 대시보드 상시 구동
   - **공개 웹 대시보드 (GitHub Pages):** 매일 실행 직후 정적 JSON 스냅샷 자동 배포 → 폰 텔레그램에서 24시간 열람 가능
   - **텔레그램 알림:** 매일 매매 결과·계좌 현황·국면·주도주 TOP 3 자동 발송 (`.env` 설정)
   - **로컬 웹 대시보드:** `http://127.0.0.1:8765`

## 주요 명령어

```bash
# 프로젝트 루트 디렉토리에서 실행

# 현재 계좌/포지션/최근 실행 상태 확인
.venv/bin/python -m src.cli status

# 수동 일일 실행 (오늘 기준)
.venv/bin/python -m src.cli run-daily

# 특정 거래일 리플레이 드라이런 (원장 반영 안 함, 텔레그램 미발송)
.venv/bin/python -m src.cli run-daily --date 2026-12-24 --as-of 2026-12-24 --mode dry_run --no-telegram

# 주간 자가 복기 수동 실행
.venv/bin/python -m src.cli run-weekly-audit

# 로컬 웹 대시보드 수동 실행
.venv/bin/python -m src.cli serve --port 8765

# 16개월 자동 스케줄러(launchd) 설치 / 해제
bash scripts/install_launchd.sh
bash scripts/install_launchd.sh uninstall

# 테스트 스위트 실행
.venv/bin/pytest -v
```
