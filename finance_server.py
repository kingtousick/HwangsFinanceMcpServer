"""Finance MCP Server — 로컬 실행 금융 시세 조회 (FastMCP, stdio).

소스 우선순위(환경 적응형 강등):
  국내 지수/종목/ETF : 네이버 polling → KRX MDC → Playwright
  미국 주식/지수      : Yahoo chart(query1 → query2)
  USD/KRW 환율        : Yahoo(KRW=X) → EXIM(키) → 네이버
  크립토 KRW/USD      : CoinGecko → 업비트(KRW, 도달 시)

모든 Tool은 정규화 dict(§5)를 반환하며, 전 소스 실패 시 {error, source:"fallback"}.
로그는 stderr만 사용(stdout은 MCP 전용).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Awaitable, Callable

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from core.cache import cached
from core.schema import err_item, fail, now_kst_iso
from sources import (naver, yahoo, coingecko, upbit, exim, playwright_fb, molit,
                     kapt, g2b, fiscal, kr_notice, kr_progress,
                     dart, ecos, naver_valuation, portfolio, realty_index,
                     yahoo_valuation, sec_metrics, fred)
from sources.region_codes import resolve_region
from sources.rail_lines import resolve_line

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,  # stdout 오염 금지
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("finance-mcp")

# httpx INFO 로그는 요청 URL 전체(API 키 포함)를 stderr에 남기므로 억제
logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = FastMCP("finance")


async def _cascade(name: str, *fetchers: Callable[[], Awaitable[dict]]) -> dict:
    """소스 순서대로 시도, 첫 성공을 반환. 전부 실패 시 fail()."""
    last_exc: Exception | None = None
    for fetch in fetchers:
        try:
            return await fetch()
        except Exception as e:  # noqa: BLE001 - 다음 소스로 강등
            last_exc = e
            logger.warning("source failed for %s: %s", name, e)
    return fail(name, last_exc or "all sources failed")


# ---------------------------------------------------------------- 국내 지수


@mcp.tool()
async def get_kospi() -> dict:
    """KOSPI 지수 실시간(정규화). 1순위 네이버 polling, 실패 시 Playwright 강등."""
    async def fetch():
        return await _cascade(
            "KOSPI",
            lambda: naver.get_index("KOSPI"),
            lambda: playwright_fb.get_index("KOSPI"),
        )
    return await cached("kospi", fetch)


@mcp.tool()
async def get_kosdaq() -> dict:
    """KOSDAQ 지수 실시간(정규화). 1순위 네이버 polling."""
    async def fetch():
        return await _cascade(
            "KOSDAQ",
            lambda: naver.get_index("KOSDAQ"),
            lambda: playwright_fb.get_index("KOSDAQ"),
        )
    return await cached("kosdaq", fetch)


# ---------------------------------------------------------------- 환율


@mcp.tool()
async def get_exchange_rate(pair: str = "USD/KRW") -> dict:
    """환율 조회. 예: 'USD/KRW'. 1순위 Yahoo(KRW=X), EXIM(키)·네이버 폴백.

    현재 Yahoo 'KRW=X'(USD/KRW)만 1급 지원. 다른 통화쌍은 Yahoo 심볼 규칙을 따른다.
    """
    base, _, quote = pair.partition("/")
    base = base.upper() or "USD"

    if base == "USD":
        symbol = "KRW=X"
    else:
        symbol = f"{base}KRW=X"

    async def fetch():
        return await _cascade(
            pair,
            lambda: yahoo.get_quote(symbol, name=pair),
            lambda: exim.get_rate(base),
        )
    return await cached(f"fx:{pair}", fetch)


# ---------------------------------------------------------------- 주식/지수


@mcp.tool()
async def get_stock_price(ticker: str) -> dict:
    """국내/해외 주식·지수 시세.

    티커 형식:
      - 국내 6자리 코드(예: '005930') → 네이버
      - Yahoo 심볼(예: '^GSPC', '^IXIC', '^SOX', 'AAPL') → Yahoo
    """
    is_domestic = ticker.isdigit() and len(ticker) == 6

    async def fetch():
        if is_domestic:
            return await _cascade(ticker, lambda: naver.get_stock(ticker))
        return await _cascade(ticker, lambda: yahoo.get_quote(ticker))
    return await cached(f"stock:{ticker}", fetch)


@mcp.tool()
async def get_etf_price(code: str) -> dict:
    """KRX ETF 시세. code는 6자리 코드(예: '381180' TIGER 미국필라델피아반도체나스닥).

    1순위 네이버 polling(국내 종목과 동일 엔드포인트).
    """
    async def fetch():
        return await _cascade(code, lambda: naver.get_stock(code))
    return await cached(f"etf:{code}", fetch)


# ---------------------------------------------------------------- 시계열

_TTL_HISTORY = 300.0  # 일/주/월봉은 장중에도 자주 안 바뀜


@mcp.tool()
async def get_price_history(ticker: str, period: str = "1y",
                            interval: str | None = None) -> dict:
    """주식·지수·환율·크립토 과거 시세 시계열 + 수익률/변동성/MDD. 키 불필요.

    ticker: 국내 6자리('005930') 또는 Yahoo 심볼('^GSPC', 'KRW=X', 'BTC-USD').
    period: '5d','1mo','3mo','6mo','ytd','1y'(기본),'2y','5y','10y','max'.
    interval: '1d'/'1wk'/'1mo'. 미지정 시 period에 맞춰 자동 선택.
    현재가만 필요하면 get_stock_price를 쓴다(응답이 훨씬 짧다).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   주식·지수·환율의 과거 시세 시계열 + 수익률/변동성/MDD. 키 불필요.
    #
    #   ticker: 국내 6자리 코드('005930') → 네이버 일별시세, 실패 시 Yahoo(.KS/.KQ) 강등.
    #           Yahoo 심볼('^GSPC', 'AAPL', 'KRW=X') → Yahoo chart.
    #           크립토도 Yahoo 심볼로 조회 가능('BTC-USD', 'ETH-USD').
    #   period: '5d','1mo','3mo','6mo','ytd','1y','2y','5y','10y','max'(기본 '1y').
    #   interval: '1d'(일봉)/'1wk'(주봉)/'1mo'(월봉). 미지정 시 period에 맞춰 자동
    #             선택(1y→주봉 등)해 관측 수를 50~120점으로 유지한다.
    #   반환: {name, symbol, period, interval, currency, count,
    #         points:[{date, open, high, low, close, volume}],
    #         stats:{start_value, end_value, change_pct(기간수익률),
    #                high/low(+시점), pct_from_high, max_drawdown_pct,
    #                volatility_pct(연율화)}, week52_high/low(야후), source}.
    #   국내 종목은 points에 foreign_ratio(외국인소진율)가 함께 온다.
    #   현재가만 필요하면 get_stock_price를 쓴다(응답이 훨씬 짧다).
    is_domestic = ticker.isdigit() and len(ticker) == 6
    iv = interval or yahoo.auto_interval(period)

    async def fetch():
        if is_domestic:
            return await _cascade(
                f"시계열:{ticker}",
                lambda: naver.get_history(ticker, period, iv),
                lambda: yahoo.get_history(f"{ticker}.KS", period, iv, name=ticker),
                lambda: yahoo.get_history(f"{ticker}.KQ", period, iv, name=ticker),
            )
        return await _cascade(
            f"시계열:{ticker}",
            lambda: yahoo.get_history(ticker, period, iv),
        )
    return await cached(f"hist:{ticker}:{period}:{iv}", fetch, _TTL_HISTORY)


# ---------------------------------------------------------------- 크립토


@mcp.tool()
async def get_crypto(symbol: str = "BTC", quote: str = "KRW") -> dict:
    """크립토 시세. 1순위 CoinGecko(KRW·USD 직접), KRW은 업비트 폴백(도달 시).

    symbol 예: 'BTC', 'ETH'. quote: 'KRW' 또는 'USD'.
    """
    q = quote.upper()

    async def fetch():
        fetchers = [lambda: coingecko.get_price(symbol, q)]
        if q == "KRW":
            fetchers.append(lambda: upbit.get_price(symbol))
        return await _cascade(symbol.upper(), *fetchers)
    return await cached(f"crypto:{symbol.upper()}:{q}", fetch)


# ---------------------------------------------------------------- 부동산 실거래가

# 단지 기본정보(세대수·동수·사용승인일)는 준공 후 사실상 불변이라 7일 캐시.
_TTL_KAPT = 7 * 86400.0


def _normalize_ym(deal_ym: str) -> str:
    """'2026-04', '2026.04', '202604' → '202604'."""
    return deal_ym.replace("-", "").replace(".", "").replace("/", "").strip()


@mcp.tool()
async def get_apt_trade(region: str, deal_ym: str, rows: int = 50) -> dict:
    """아파트 매매 실거래가(국토부). MOLIT_API_KEY 필요.

    region: 지역명 또는 5자리 시군구코드('강남구', '수원 영통구', '11680'). 모호하면 시도 포함('서울 중구').
    deal_ym: 계약 년월 'YYYYMM'/'YYYY-MM'.
    금액은 만원, 평당가는 전용면적 기준(시장 평당가보다 높게 나옴).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   아파트 매매 실거래가(국토교통부 공공데이터포털). MOLIT_API_KEY 필요.
    #
    #   region: 지역명 또는 5자리 시군구 법정동코드. 자동 변환 지원 —
    #           '강남구', '서울 강남구', '수원 영통구', '세종', '11680' 모두 가능.
    #           모호하면(예: '중구') 시도를 함께 지정('서울 중구').
    #   deal_ym: 계약 년월. 'YYYYMM'/'YYYY-MM' 모두 허용(예: '202406', '2024-06').
    #   반환: {name, region_code, deal_ym, count, items:[{apt, deal_amount(만원),
    #         area(전용㎡), pyeong(전용 평수), price_per_pyeong(전용 평당가 만원/평),
    #         floor, build_year, dong, jibun, date}], source}.
    #   평당가는 전용면적 기준(공급면적 기준 시장 평당가보다 높게 나옴).
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"아파트매매:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"아파트매매:{code}:{ym}",
            lambda: molit.apt_trade(code, ym, rows),
        )
    return await cached(f"apt_trade:{code}:{ym}:{rows}", fetch)


@mcp.tool()
async def get_apt_trade_summary(region: str, deal_ym: str, months: int = 1,
                                rows: int = 1000) -> dict:
    """아파트 매매 실거래가를 단지별 평균 평당가로 집계(+세대수·회전율). MOLIT_API_KEY 필요.

    region/deal_ym: get_apt_trade와 동일. months: 기준월 포함 직전 N개월 합산(기본 1, 최대 12) — 거래가 적으면 3~6.
    평당가는 전용면적 기준. 세대수 필드는 매칭 실패 시 None, households_shared=True면 turnover_rate 과소평가.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   아파트 매매 실거래가를 단지별 평균 평당가로 집계. MOLIT_API_KEY 필요.
    #
    #   region: 지역명 또는 5자리 코드(get_apt_trade와 동일). deal_ym: 기준월 'YYYYMM'/'YYYY-MM'.
    #   months: 기준월 포함 직전 N개월을 합산(기본 1, 최대 12). 거래가 적은 지역/단지의
    #           평균을 안정적으로 내려면 months=3~6 사용.
    #   거래를 (법정동, 단지)별로 묶어 평균 평당가 내림차순으로 반환.
    #   반환: {name, region_code, deal_ym, months, period, complex_count, deal_count,
    #         households_matched, households_pending, items:[{apt, dong, count,
    #                 avg_price_per_pyeong, min_price_per_pyeong, max_price_per_pyeong,
    #                 avg_deal_amount, avg_pyeong, households(세대수), dong_count(동수),
    #                 use_date(사용승인일), turnover_rate(기간 거래건수÷세대수 %),
    #                 households_shared}], source}.
    #   평당가는 전용면적 기준. 세대수 계열 필드는 K-apt API(공동주택 단지목록·기본정보
    #   활용신청 필요)로 보강하며, 미신청/미등록/이름 매칭 실패 시 None이다(실측 매칭률
    #   약 50% — K-apt가 여러 차수를 한 단지로 통합 등록한 경우가 많다).
    #   households_shared=True면 통합 등록 단지라 turnover_rate가 과소평가된 값이다.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"단지별평당가:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        res = await _cascade(
            f"단지별평당가:{code}:{ym}:{months}",
            lambda: molit.apt_trade_summary(code, ym, rows, months),
        )
        if "error" not in res:
            # 세대수는 부가 지표 — 실패해도 실거래 집계는 그대로 반환한다.
            await kapt.attach_households(code, res)
        return res
    return await cached(f"apt_trade_summary:{code}:{ym}:{months}:{rows}", fetch)


@mcp.tool()
async def get_apt_complex_info(region: str, complex_name: str) -> dict:
    """아파트 단지 기본정보(세대수·동수·사용승인일 등, K-apt). DATA_GO_KR_API_KEY 또는 MOLIT_API_KEY 필요.

    region: get_apt_trade와 동일. complex_name: 단지명(표기 차이 자동 흡수).
    이름이 애매하면 matched=None, candidates에 후보. 오피스텔·소규모 단지는 조회 불가.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   아파트 단지 기본정보(세대수·동수·사용승인일 등). K-apt 공동주택 API.
    #   DATA_GO_KR_API_KEY(또는 MOLIT_API_KEY) 필요 +
    #   '공동주택 단지 목록제공 서비스'·'공동주택 기본 정보제공 서비스' 활용신청 필요.
    #
    #   region: 지역명 또는 5자리 시군구 법정동코드(get_apt_trade와 동일 자동 변환).
    #   complex_name: 단지명. 공백/괄호/'제N단지'/'아파트' 표기 차이는 자동 흡수.
    #   반환: {name, region_code, query, matched:{kapt_code, name, dong, households(세대수),
    #         dong_count, ho_count, use_date, top_floor, total_area, priv_area, sale_type,
    #         heat_type, hall_type, builder, addr, road_addr, area_band}, candidates, source}.
    #   이름이 애매하면 matched=None이고 candidates에 후보 단지명이 담긴다.
    #   의무관리대상 공동주택만 등록돼 오피스텔·소규모 단지는 조회되지 않는다.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"단지정보:{region}", e)

    async def fetch():
        return await _cascade(
            f"단지정보:{code}:{complex_name}",
            lambda: kapt.complex_info(code, complex_name),
        )
    # 세대수는 준공 후 불변 — 메모리/디스크 캐시를 길게 잡는다.
    return await cached(f"apt_complex:{code}:{kapt.norm_name(complex_name)}",
                        fetch, ttl=_TTL_KAPT, disk=True)


@mcp.tool()
async def get_apt_rent(region: str, deal_ym: str, rows: int = 50) -> dict:
    """아파트 전월세 실거래가(국토부). MOLIT_API_KEY 필요.

    region/deal_ym: get_apt_trade와 동일.
    금액은 만원, monthly_rent=0이면 전세. deposit_per_pyeong은 전용면적 기준 보증금만 반영.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   아파트 전월세 실거래가(국토교통부 공공데이터포털). MOLIT_API_KEY 필요.
    #
    #   region: 지역명 또는 5자리 코드(자동 변환, get_apt_trade와 동일).
    #   deal_ym: 'YYYYMM'/'YYYY-MM'.
    #   반환 items: {apt, deposit(보증금 만원), monthly_rent(월세 만원, 0이면 전세),
    #               area(전용㎡), pyeong(전용 평수), deposit_per_pyeong(전용 보증금 평당가
    #               만원/평; 월세는 보증금만 반영), floor, build_year, dong, jibun, date}.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"아파트전월세:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"아파트전월세:{code}:{ym}",
            lambda: molit.apt_rent(code, ym, rows),
        )
    return await cached(f"apt_rent:{code}:{ym}:{rows}", fetch)


@mcp.tool()
async def get_jeonse_ratio(region: str, deal_ym: str, months: int = 1,
                           rows: int = 1000) -> dict:
    """단지별 전세가율(전세 보증금 평당가 ÷ 매매 평당가 × 100) 집계. MOLIT_API_KEY 필요.

    region/deal_ym: get_apt_trade와 동일. months: 직전 N개월 합산(기본 1, 최대 12) — 표본을 늘리려면 3~6.
    매매·전세가 모두 있는 단지만 산출(월세 제외).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   단지별 전세가율 집계(전세가율 = 전세 보증금 평당가 ÷ 매매 평당가 × 100).
    #   MOLIT_API_KEY 필요(매매·전월세 API 둘 다 활용신청 필요).
    #
    #   region: 지역명 또는 5자리 코드. deal_ym: 기준월 'YYYYMM'/'YYYY-MM'.
    #   months: 매칭 표본을 늘리려면 기준월 포함 직전 N개월을 합산(기본 1, 최대 12).
    #           단일 월은 매매·전세가 같은 달에 모두 난 단지만 매칭돼 표본이 적으므로
    #           months=3~6을 쓰면 매칭 단지가 늘어난다.
    #   매매·전세(월세 제외)가 모두 있는 단지만 산출, 전세가율 내림차순.
    #   반환: {name, region_code, deal_ym, months, period, matched_complex_count,
    #         avg_jeonse_ratio, items:[{apt, dong, jeonse_ratio(%), sale_price_per_pyeong,
    #         jeonse_deposit_per_pyeong, jeonse_count}], source}.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"전세가율:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"전세가율:{code}:{ym}:{months}",
            lambda: molit.jeonse_ratio_summary(code, ym, rows, months),
        )
    return await cached(f"jeonse_ratio:{code}:{ym}:{months}:{rows}", fetch)


# ---------------------------------------------------------------- 오피스텔


@mcp.tool()
async def get_offi_trade(region: str, deal_ym: str, rows: int = 50) -> dict:
    """오피스텔 매매 실거래가(국토부). MOLIT_API_KEY 필요(오피스텔 매매 API 별도 신청, 미신청 시 403).

    region/deal_ym: get_apt_trade와 동일. 금액은 만원, 평당가는 전용면적 기준.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   오피스텔 매매 실거래가(국토교통부 공공데이터포털). MOLIT_API_KEY 필요
    #   (오피스텔 매매 API 별도 활용신청 필요 — 미신청 시 403).
    #
    #   region: 지역명 또는 5자리 시군구 법정동코드(get_apt_trade와 동일 자동 변환).
    #   deal_ym: 계약 년월 'YYYYMM'/'YYYY-MM'.
    #   반환 items: {apt(오피스텔명), deal_amount(만원), area(전용㎡), pyeong(전용 평수),
    #               price_per_pyeong(전용 평당가 만원/평), floor, build_year, dong, jibun, date}.
    #   평당가는 전용면적 기준.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"오피스텔매매:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"오피스텔매매:{code}:{ym}",
            lambda: molit.offi_trade(code, ym, rows),
        )
    return await cached(f"offi_trade:{code}:{ym}:{rows}", fetch)


@mcp.tool()
async def get_offi_trade_summary(region: str, deal_ym: str, months: int = 1,
                                 rows: int = 1000) -> dict:
    """오피스텔 매매 실거래가를 건물별 평균 평당가로 집계. MOLIT_API_KEY 필요.

    region/deal_ym: get_apt_trade와 동일. months: 직전 N개월 합산(기본 1, 최대 12) — 거래가 적으면 3~6.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   오피스텔 매매 실거래가를 단지(건물)별 평균 평당가로 집계. MOLIT_API_KEY 필요.
    #
    #   region: 지역명 또는 5자리 코드. deal_ym: 기준월 'YYYYMM'/'YYYY-MM'.
    #   months: 기준월 포함 직전 N개월 합산(기본 1, 최대 12). 거래가 적은 오피스텔은
    #           months=3~6으로 표본을 늘린다.
    #   반환: {name, region_code, deal_ym, months, period, complex_count, deal_count,
    #         items:[{apt(오피스텔명), dong, count, avg_price_per_pyeong,
    #                 min/max_price_per_pyeong, avg_deal_amount, avg_pyeong}], source}.
    #   포트폴리오 오피스텔 평가(get_portfolio_snapshot의 apt type)에도 활용 가능.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"오피스텔단지평당가:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"오피스텔단지평당가:{code}:{ym}:{months}",
            lambda: molit.offi_trade_summary(code, ym, rows, months),
        )
    return await cached(f"offi_trade_summary:{code}:{ym}:{months}:{rows}", fetch)


@mcp.tool()
async def get_offi_rent(region: str, deal_ym: str, rows: int = 50) -> dict:
    """오피스텔 전월세 실거래가(국토부). MOLIT_API_KEY 필요(오피스텔 전월세 API 별도 신청).

    region/deal_ym: get_apt_trade와 동일. 금액은 만원, monthly_rent=0이면 전세.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   오피스텔 전월세 실거래가(국토교통부 공공데이터포털). MOLIT_API_KEY 필요
    #   (오피스텔 전월세 API 별도 활용신청 필요).
    #
    #   region: 지역명 또는 5자리 코드. deal_ym: 'YYYYMM'/'YYYY-MM'.
    #   반환 items: {apt(오피스텔명), deposit(보증금 만원), monthly_rent(월세 만원, 0이면 전세),
    #               area(전용㎡), pyeong, deposit_per_pyeong(전용 보증금 평당가 만원/평),
    #               floor, build_year, dong, jibun, date}.
    try:
        code = resolve_region(region)
    except ValueError as e:
        return fail(f"오피스텔전월세:{region}", e)
    ym = _normalize_ym(deal_ym)

    async def fetch():
        return await _cascade(
            f"오피스텔전월세:{code}:{ym}",
            lambda: molit.offi_rent(code, ym, rows),
        )
    return await cached(f"offi_rent:{code}:{ym}:{rows}", fetch)


# ------------------------------------------------ 공사현황(철도/광역교통)

# 변화가 느린 데이터라 TTL을 길게: 입찰 30분, 고시/공정률 6시간, 예산 1일.
_TTL_BIDS = 1800.0
_TTL_NOTICE = 21600.0
_TTL_PROGRESS = 21600.0
_TTL_BUDGET = 86400.0


@mcp.tool()
async def get_construction_bids(query: str, biz: str = "공사", days: int = 30,
                                rows: int = 50, agency: str | None = None) -> dict:
    """철도/광역교통 발주·착공 신호 — 나라장터 입찰공고. DATA_GO_KR_API_KEY 또는 MOLIT_API_KEY 필요.

    query: 노선 별칭('GTX-A', '9호선 연장') 또는 공고명 키워드. biz: '공사'(기본)/'용역'/'물품'. days: 직전 N일.
    agency: 발주기관 필터(예: '서울교통공사') — 도로 노선번호 노이즈 제거용.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   철도/광역교통 발주·착공 신호 — 조달청 나라장터 입찰공고.
    #   DATA_GO_KR_API_KEY(또는 MOLIT_API_KEY) 필요 + '나라장터 입찰공고정보서비스' 활용신청.
    #
    #   query: 노선 프리셋 별칭('GTX-A', '신안산선', '7호선 청라연장', '9호선 연장' 등) 또는
    #          자유 키워드(공고명 부분일치). 프리셋이면 여러 표기를 함께 검색해 누락을 줄인다.
    #   biz: '공사'(기본)/'용역'(설계·감리)/'물품'. days: 직전 N일(기본 30). rows: 최대 건수.
    #   agency: 발주/수요기관 필터(예: '서울교통공사'). 숫자 노선명('9호선')이 도로 노선번호
    #           (국도79호선 등)에 걸리는 노이즈 제거용. 미지정 시 프리셋의 기관 힌트를 쓴다.
    #   반환: {name, biz, keywords, agencies, period, count, bids:[{공고명, 공고번호, 차수,
    #         공고일, 입찰마감, 개찰일, 추정가격(원), 배정예산(원), 발주기관, 수요기관,
    #         지역제한, url}], source}. 입찰공고가 뜨면 착공이 임박했다는 1차 신호.
    line = resolve_line(query)
    agencies = [agency] if agency else line.get("agencies")

    async def fetch():
        return await _cascade(
            f"입찰공고:{line['line']}",
            lambda: g2b.search_bids(line["keywords"], biz, days, rows, agencies),
        )
    key = f"bids:{line['line']}:{biz}:{days}:{rows}:{agency or ''}"
    return await cached(key, fetch, _TTL_BIDS)


@mcp.tool()
async def get_project_budget(query: str, year: int | None = None,
                             rows: int = 100) -> dict:
    """철도/광역교통 예타·재정 신호 — 열린재정 재정사업 예산·집행. OPEN_FISCAL_API_KEY 필요.

    query: 노선 별칭 또는 사업명 키워드. year: 회계연도 필터(미지정 시 전체).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   철도/광역교통 예타·재정 신호 — 열린재정 재정사업 예산·집행 시계열.
    #   OPEN_FISCAL_API_KEY 필요(openfiscaldata.go.kr 발급).
    #
    #   query: 노선 프리셋 별칭 또는 사업명 키워드. year: 특정 회계연도 필터(미지정 시 전체).
    #   반환: {name, keywords, year, count, projects:[{사업명, 연도, 예산액, 집행액, 부처}],
    #         source}. 예산이 잡히고 집행이 늘면 '진짜 돈이 가는' 신호.
    #   주의: 열린재정 API명/검색 파라미터는 환경변수(OPEN_FISCAL_API_NAME/OPEN_FISCAL_KW_PARAM)로
    #         실제 값에 맞춰야 한다(sources/fiscal.py 참고).
    line = resolve_line(query)
    # 열린재정은 '세부사업명'(예: 수도권광역급행철도B노선)으로 검색한다. 대중 노선명
    # (GTX-B 등)과 표기가 달라, 프리셋의 budget_keywords가 있으면 그걸 우선 사용한다.
    budget_kws = line.get("budget_keywords") or line["keywords"]

    async def fetch():
        return await _cascade(
            f"재정사업:{line['line']}",
            lambda: fiscal.search_budget(budget_kws, year, rows),
        )
    return await cached(f"budget:{line['line']}:{year}:{rows}", fetch, _TTL_BUDGET)


@mcp.tool()
async def get_rail_notices(query: str, kind: str = "기본") -> dict:
    """철도 고시·인허가 신호 — 국가철도공단 관보고시. KRNA_NOTICE_URL_* 환경변수 필요.

    query: 노선 별칭 또는 사업명 키워드.
    kind: '기본'(관보고시)/'계획'(기본계획 고시)/'세목'(용지 세목 — 편입 필지·면적).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   철도 고시·인허가 신호 — 국가철도공단 관보고시(공공데이터포털 파일데이터).
    #   파일 다운로드 URL 환경변수 필요(KRNA_NOTICE_URL_BASIC 등, sources/kr_notice.py 참고).
    #
    #   query: 노선 프리셋 별칭 또는 사업명 키워드. kind: '기본'(관보고시 기본정보)/
    #          '계획'(기본계획 고시)/'세목'(용지 세목 — 지번별 토지 편입 내역).
    #   반환: {name, kind, keywords, total_records, count, notices:[{고시명, 고시번호,
    #         고시일, 사업명, 종류}], source}. 기본계획/실시계획 고시는 법적 확정 신호.
    #   '세목'은 노선 고시를 경유해 각 고시번호에 딸린 필지를 조인, notices에 용지세목
    #   {필지수, 총편입면적_㎡, 지역본부, 구분}을 붙인다(수용 대상 토지 = 부동산 직접 신호).
    line = resolve_line(query)
    # 고시 원문은 사업 구간명 표기라 대중 노선명과 다르다(GTX-A→'삼성~동탄 광역급행철도').
    # 프리셋의 고시 전용 별칭(notice_keywords)을 검색 키워드에 덧붙여 누락을 막는다.
    notice_kws = line["keywords"] + line.get("notice_keywords", [])

    async def fetch():
        return await _cascade(
            f"관보고시:{line['line']}",
            lambda: kr_notice.search_notices(notice_kws, kind),
        )
    return await cached(f"notice:{line['line']}:{kind}", fetch, _TTL_NOTICE)


@mcp.tool()
async def get_rail_progress(query: str) -> dict:
    """철도 공정률 — 국가철도공단 주요사업현황(HTML 스크래핑, Playwright 필요, 불안정).

    query: 노선 별칭 또는 사업명 키워드. 페이지 구조 변경·Playwright 미설치 시 error 반환.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   철도 진행현황·공정률 — 국가철도공단 주요사업현황(HTML 스크래핑, Playwright 필요).
    #
    #   query: 노선 프리셋 별칭 또는 사업명 키워드. 프리셋이면 광역/일반 구분 페이지를 좁혀
    #          조회한다. 공식 API가 없어 HTML을 렌더링·정규식 추출하므로 **불안정**하다
    #          (페이지 구조 변경/Playwright 미설치 시 error 반환).
    #   반환: {name, keywords, count, progress:[{사업명(컨텍스트 추정), 공정률_pct, 기준월}],
    #         source, note}.
    line = resolve_line(query)

    async def fetch():
        return await _cascade(
            f"공정률:{line['line']}",
            lambda: kr_progress.get_progress(line["keywords"], line.get("kric_m")),
        )
    return await cached(f"progress:{line['line']}", fetch, _TTL_PROGRESS)


@mcp.tool()
async def get_rail_project_status(query: str) -> dict:
    """한 노선/사업의 공사현황 통합 스냅샷 — 예산·발주·고시·공정률을 병렬 조회.

    query: 노선 프리셋 별칭('GTX-A' 등) 또는 사업명 키워드.
    예산(열린재정)·발주(나라장터)·고시(관보고시)·공정률(국가철도공단)을 한 번에 모은다.
    개별 소스 실패는 해당 섹션 error로만 표기하고 나머지는 정상 반환한다(부분 성공 허용).
    반환: {query, line, preset, budget, bids, notices, progress}.
    """
    line = resolve_line(query)
    tasks = {
        "budget": get_project_budget(query),
        "bids": get_construction_bids(query),
        "notices": get_rail_notices(query),
        "progress": get_rail_progress(query),
    }
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    out: dict = {"query": query, "line": line["line"], "preset": line["preset"]}
    for key, res in zip(tasks.keys(), results):
        out[key] = fail(key, res) if isinstance(res, Exception) else res
    return out


# ------------------------------------------------ 주식 심화(DART·밸류에이션)

_TTL_VALUATION = 120.0     # 재무지표는 실시간성보다 안정성
_TTL_DISCLOSURE = 21600.0  # 공시 목록 6시간
_TTL_MACRO = 21600.0       # 거시지표 6시간(정책금리/월간 지표)


@mcp.tool()
async def search_stock_code(name: str, limit: int = 10) -> dict:
    """종목명으로 6자리 종목코드 검색(DART 상장사 인덱스). DART_API_KEY 필요.

    name: 종목명 부분일치(예: '삼성전자'). 첫 호출은 수 초 걸릴 수 있다.
    corp_code는 get_dart_disclosures에 사용 가능.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   종목명으로 6자리 종목코드 검색(DART 상장회사 인덱스). DART_API_KEY 필요.
    #
    #   name: 종목명 부분일치(예: '삼성전자', '에코프로'). 완전일치를 최상위로 정렬.
    #   최초 호출 시 DART 전체 상장사 목록(ZIP, 수 MB)을 받아 24시간 캐시하므로
    #   첫 호출만 수 초 걸릴 수 있다.
    #   반환: {query, count, items:[{name, stock_code, corp_code}], source}.
    #   corp_code는 DART 고유번호(get_dart_disclosures에서 사용 가능).
    async def fetch():
        return await _cascade(f"종목검색:{name}",
                              lambda: dart.search(name, limit))
    return await cached(f"stock_search:{name}:{limit}", fetch, _TTL_DISCLOSURE)


@mcp.tool()
async def get_dart_disclosures(query: str, days: int = 90, rows: int = 20) -> dict:
    """종목의 최근 DART 전자공시 목록 — 리스크 신호(유상증자·CB·감사보고서 등). DART_API_KEY 필요.

    query: 종목명 / 6자리 종목코드 / 8자리 corp_code. 종목명이 여럿과 일치하면 후보를 안내하고 실패(코드로 재시도).
    days: 직전 N일(기본 90). rows: 최대 건수(기본 20, 최대 100).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   종목의 최근 DART 전자공시 목록 — 보유 종목 리스크 신호. DART_API_KEY 필요.
    #
    #   query: 종목명('삼성전자') / 6자리 종목코드('005930') / 8자리 DART corp_code.
    #          종목명이 여러 종목과 일치하면 후보를 안내하고 실패한다(코드로 재시도).
    #   days: 오늘 기준 직전 N일(기본 90). rows: 최대 건수(기본 20, 최대 100).
    #   반환: {name, corp_code, stock_code, period, total_count, count,
    #         disclosures:[{제목, 접수일, 제출인, 시장, 비고, 접수번호, url}], source}.
    #   유상증자·전환사채·감사보고서·최대주주변경 등 제목에서 리스크 신호를 읽는다.
    async def fetch():
        return await _cascade(f"공시:{query}",
                              lambda: dart.disclosures(query, days, rows))
    return await cached(f"dart_list:{query}:{days}:{rows}", fetch, _TTL_DISCLOSURE)


@mcp.tool()
async def get_stock_valuation(ticker: str) -> dict:
    """국내 종목 밸류에이션 — PER/PBR/EPS/BPS/배당수익률/시가총액(억원). 키 불필요.

    ticker: 6자리 종목코드('005930'). 해외는 get_global_valuation. 적자 기업은 per가 None일 수 있다.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   국내 종목 밸류에이션 — PER/PBR/EPS/BPS/배당수익률/시가총액(억원). 키 불필요.
    #
    #   ticker: 6자리 종목코드(예: '005930'). 1순위 네이버 모바일 통합 API,
    #   실패 시 네이버 PC 종목페이지 정적 HTML 파싱으로 강등.
    #   반환: {code, name, market_cap_eok(억원), per, pbr, eps, bps,
    #         dividend_yield_pct, close_price, currency, timestamp, source}.
    #   적자 기업은 per가 None일 수 있다. 시세는 get_stock_price를 함께 사용.
    async def fetch():
        return await _cascade(
            f"밸류에이션:{ticker}",
            lambda: naver_valuation.from_mobile_api(ticker),
            lambda: naver_valuation.from_pc_html(ticker),
        )
    return await cached(f"valuation:{ticker}", fetch, _TTL_VALUATION)


# ------------------------------------------- 해외(미국) 종목 밸류에이션

_TTL_GVALUATION = 900.0   # 해외 밸류에이션 15분
_TTL_PARTIAL = 60.0       # 부분실패 응답은 60초만 캐시(재시도 폭주 방지)

# compare_valuation 기본 비교축. v4 지침 §4-1 [R] 4축 비교와 맞춘 순서.
_COMPARE_METRICS = ("per", "pbr", "psr", "peg", "market_cap", "roe_pct")
_MAX_COMPARE = 10
# 국내 소스(네이버)가 제공하지 않는 지표. 임의 계산하지 않고 null로 둔다.
_KR_UNAVAILABLE = ("psr", "peg", "roe_pct", "ev_ebitda", "forward_pe",
                   "enterprise_value", "revenue_ttm", "fcf_ttm",
                   "gross_margin_pct", "operating_margin_pct", "net_margin_pct",
                   "pct_from_52wk_high")


@mcp.tool()
async def get_global_valuation(ticker: str) -> dict:
    """해외(미국) 종목 밸류에이션 — PER/PBR/PSR/PEG/EV-EBITDA/마진/ROE. 키 불필요.

    ticker: Yahoo 심볼('NVDA', 'BRK-B'). 국내 6자리 코드는 get_stock_valuation.
    적자 기업은 trailing_pe/peg가 null인 것이 정상. 금액 필드는 currency 단위 절대금액. 부분 실패는 errors[] 참고.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   해외(미국) 종목 밸류에이션 — PER/PBR/PSR/PEG/EV-EBITDA/마진/ROE. 키 불필요.
    #
    #   ticker: Yahoo 심볼(예: 'NVDA', 'AVGO', 'BRK-B'). 국내 6자리 코드는
    #           get_stock_valuation을 쓴다. get_stock_valuation의 해외판이다.
    #   1순위 Yahoo quoteSummary(crumb 인증), 실패 시 chart v8로 강등해 이름·통화·
    #   52주 고저만 채우고 펀더멘털은 null + errors[]로 알린다(부분 성공, 예외 없음).
    #   **적자 기업은 trailing_pe/peg가 null인 것이 정상**이며 오류가 아니다.
    #   반환: {symbol, name, currency, exchange, market_cap, enterprise_value,
    #         trailing_pe, forward_pe, pbr, psr, peg, ev_ebitda, roe_pct,
    #         gross_margin_pct, operating_margin_pct, net_margin_pct,
    #         dividend_yield_pct, eps_ttm, revenue_ttm, fcf_ttm, price,
    #         week52_high, week52_low, pct_from_52wk_high,
    #         timestamp, source, data_kind, errors:[{field, reason, source}]}.
    #   market_cap/enterprise_value/revenue_ttm/fcf_ttm은 currency 단위 절대금액이다.
    sym = (ticker or "").strip().upper()

    async def fetch():
        return await yahoo_valuation.valuation(sym)
    return await cached(f"gval:{sym}", fetch, _TTL_GVALUATION,
                        ttl_partial=_TTL_PARTIAL)


def _valuation_row(ticker: str, res, metrics: list[str]) -> dict:
    """국내/해외 밸류에이션 응답을 공통 지표명으로 흡수한 비교표 1행."""
    row = {"ticker": ticker, "name": None, "currency": None,
           "source": None, "errors": []}
    for m in metrics:
        row[m] = None

    if isinstance(res, Exception):
        row["errors"].append(err_item("_row", res, "compare_valuation"))
        return row
    if not isinstance(res, dict):
        row["errors"].append(err_item("_row", f"예상치 못한 응답: {type(res)}",
                                      "compare_valuation"))
        return row

    row["name"] = res.get("name")
    row["source"] = res.get("source")
    row["errors"].extend(res.get("errors") or [])
    if res.get("error"):
        row["errors"].append(err_item("_row", res["error"],
                                      res.get("source") or "unknown"))

    is_domestic = "market_cap_eok" in res or "code" in res
    if is_domestic:
        row["currency"] = res.get("currency") or "KRW"
        cap_eok = res.get("market_cap_eok")
        common = {
            "per": res.get("per"),
            "pbr": res.get("pbr"),
            "eps": res.get("eps"),
            "bps": res.get("bps"),
            "dividend_yield_pct": res.get("dividend_yield_pct"),
            "price": res.get("close_price"),
            # 억원 → 원. 통화 단위를 행마다 다르게 두지 않기 위해 절대금액으로 통일.
            "market_cap": (cap_eok * 1e8) if isinstance(cap_eok, (int, float)) else None,
        }
        for m in metrics:
            if m in _KR_UNAVAILABLE:
                row["errors"].append(err_item(
                    m, "국내 소스(네이버)가 제공하지 않는 지표 — 임의 계산하지 않음",
                    res.get("source") or "naver"))
            else:
                row[m] = common.get(m)
    else:
        row["currency"] = res.get("currency")
        common = dict(res)
        common["per"] = res.get("trailing_pe")
        common["eps"] = res.get("eps_ttm")
        for m in metrics:
            row[m] = common.get(m)
    return row


@mcp.tool()
async def compare_valuation(tickers: list[str], metrics: list[str] | None = None,
                            normalize_krw: bool = False) -> dict:
    """국내·해외 종목 밸류에이션 횡단 비교표(최대 10종목).

    tickers: 6자리 숫자는 국내, 그 외는 Yahoo 심볼. 혼용 가능(['NVDA', '000660']).
    metrics: 기본 per,pbr,psr,peg,market_cap,roe_pct. get_global_valuation 응답 필드명(ev_ebitda 등)도 가능. 국내는 psr/peg/roe_pct/마진이 null.
    normalize_krw: True면 *_krw 원화 환산 필드 추가.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   국내·해외 종목 밸류에이션 **횡단 비교표**(최대 10종목, 병렬 조회).
    #
    #   tickers: 6자리 숫자면 국내(네이버), 그 외는 Yahoo 심볼로 자동 라우팅한다.
    #            혼용 가능(예: ['NVDA', '000660', 'AVGO']).
    #   metrics: 비교할 지표. 기본 ['per','pbr','psr','peg','market_cap','roe_pct'].
    #            그 밖에 eps, dividend_yield_pct, ev_ebitda, forward_pe, price,
    #            gross_margin_pct, operating_margin_pct, net_margin_pct,
    #            enterprise_value, revenue_ttm, fcf_ttm, pct_from_52wk_high 사용 가능.
    #            **국내 종목은 psr/peg/roe_pct/마진을 제공하지 않아 null**이며
    #            그 사유가 행 errors에 남는다(임의 계산하지 않음).
    #   normalize_krw: True면 통화가 섞였을 때 market_cap/enterprise_value의 원화
    #            환산값을 `*_krw` **추가 필드**로만 붙인다. 원래 통화 값과 currency는
    #            그대로 두고, PER 같은 비율 지표는 환산하지 않는다.
    #   개별 종목 실패는 그 행의 errors로만 남기고 나머지 행은 정상 반환한다(예외 없음).
    #   반환: {rows:[{ticker, name, currency, source, errors, <metrics...>}],
    #         as_of, count, requested, dropped, missing_count, usd_krw, note}.
    #   통화가 섞이면 market_cap 절대비교가 왜곡되므로 currency를 행마다 확인할 것.
    raw = [str(t).strip() for t in (tickers or []) if str(t).strip()]
    syms, dropped = raw[:_MAX_COMPARE], raw[_MAX_COMPARE:]
    mets = [str(m).strip() for m in (metrics or _COMPARE_METRICS) if str(m).strip()]

    tasks = [get_stock_valuation(t) if (t.isdigit() and len(t) == 6)
             else get_global_valuation(t) for t in syms]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    rows = [_valuation_row(t, r, mets) for t, r in zip(syms, results)]

    usd_krw = None
    if normalize_krw and any(r.get("currency") not in (None, "KRW") for r in rows):
        fx = await get_exchange_rate("USD/KRW")
        usd_krw = fx.get("value") if isinstance(fx, dict) else None
        for r in rows:
            cur = r.get("currency")
            for field in ("market_cap", "enterprise_value"):
                v = r.get(field)
                if v is None:
                    continue
                if cur == "KRW":
                    r[f"{field}_krw"] = v
                elif cur == "USD" and usd_krw:
                    r[f"{field}_krw"] = round(v * usd_krw, 0)
                else:
                    r[f"{field}_krw"] = None
                    r["errors"].append(err_item(
                        f"{field}_krw",
                        f"{cur}→KRW 환율을 제공하지 않음(USD만 지원)", "exchange"))

    missing = sum(1 for r in rows for m in mets if r.get(m) is None)
    return {
        "rows": rows,
        "as_of": now_kst_iso(),
        "count": len(rows),
        "requested": mets,
        "dropped": dropped,
        "missing_count": missing,
        "usd_krw": usd_krw,
        "note": "통화가 다르면 market_cap 절대비교가 왜곡된다. currency를 행마다 확인할 것.",
        "source": "compare_valuation",
    }


# ------------------------------------ 미국 펀더멘털(SEC EDGAR XBRL)

_TTL_SEC = 86400.0   # 공시 자료는 하루 단위로만 바뀐다


@mcp.tool()
async def get_implied_useful_life(ticker: str, years: int = 3) -> dict:
    """감가상각 내용연수 역산(총 유형자산 ÷ 연환산 감가상각비) — 회계정책 변경에 따른 이익 품질 감시. SEC_USER_AGENT 필요.

    ticker: 미국 티커('AMZN'). years: 비교할 최근 회계연도 수(기본 3).
    flag: 'extended'(연장)/'shortened'(단축)/'stable'/'insufficient_data'. D&A에 무형자산 상각이 섞일 수 있다(note 참고).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   감가상각 **내용연수 역산** — 총 유형자산 ÷ 연환산 감가상각비. SEC_USER_AGENT 필요.
    #
    #   내용연수를 늘리면 연간 감가상각비가 줄어 이익이 늘어난다. 하이퍼스케일러의
    #   AI capex 사이클에서 회계정책 변경은 이익 품질을 크게 흔들므로 방향 전환을
    #   감시한다. 10-Q 서술형 각주는 XBRL로 잡히지 않아 역산 프록시로 대체한다.
    #
    #   ticker: 미국 상장사 티커(예: 'AMZN', 'META', 'MSFT', 'GOOGL').
    #   years: 비교할 최근 회계연도 수(기본 3).
    #   Gross PP&E 미공시 기업은 Net + 감가상각누계액으로 복원하고(gross_source로 표시),
    #   그것도 없으면 그 연도를 건너뛴다. **추정치로 채우지 않는다.**
    #   flag: |delta_years| >= 0.3 이면 'extended'(연장)/'shortened'(단축),
    #         미만은 'stable', 비교 불가면 'insufficient_data'.
    #   반환: {ticker, cik, entity_name,
    #         series:[{fy, fp, end, gross_ppe, gross_source, dda_annualized,
    #                  dda_basis, implied_life_years, filed, restated}],
    #         latest_life, prior_life, delta_years, flag, dda_tag,
    #         direct_useful_life, note, timestamp, source, data_kind, errors}.
    #   ※ 분모 D&A는 현금흐름표 항목이라 무형자산 상각이 섞일 수 있다(note 참고).
    #     회사가 직접 태깅한 내용연수가 있으면 direct_useful_life로 함께 준다.
    t = (ticker or "").strip().upper()

    async def fetch():
        return await sec_metrics.implied_useful_life(t, years)
    return await cached(f"sec_life:{t}:{years}", fetch, _TTL_SEC,
                        ttl_partial=_TTL_PARTIAL)


@mcp.tool()
async def get_capex_series(ticker: str, quarters: int = 8) -> dict:
    """분기별 CAPEX 실제 집행액(가이던스 아님)·영업현금흐름·FCF·매출대비 비중. SEC_USER_AGENT 필요.

    ticker: 미국 티커('GOOGL'). quarters: 최근 분기 수(기본 8).
    분기 단독값은 누적(YTD) 차분으로 산출(*_derived=true). 금액은 공시 통화 절대금액.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   분기별 **CAPEX 실제 집행액**·영업현금흐름·FCF·매출대비 비중. SEC_USER_AGENT 필요.
    #
    #   가이던스가 아니라 현금흐름표에 찍힌 실제 집행액이다. AI capex 사이클에서
    #   발표치와 집행치의 괴리를 잡는 데 쓴다.
    #
    #   ticker: 미국 상장사 티커(예: 'GOOGL', 'MSFT', 'AMZN', 'META').
    #   quarters: 최근 분기 수(기본 8).
    #   미국 현금흐름표는 분기 단독이 아니라 **누적(YTD)** 공시가 일반적이라 분기
    #   단독값은 누적 차분으로 산출하고 capex_derived/ocf_derived=true로 표시한다.
    #   4분기는 연간−3분기누적. 앞 분기 누적이 없으면 값을 만들지 않는다(추정 금지).
    #   반환: {ticker, cik, entity_name, tags:{capex, ocf, revenue},
    #         series:[{fy, fp, start, end, capex, ocf, fcf, revenue,
    #                  capex_to_revenue_pct, capex_derived, ocf_derived,
    #                  revenue_derived, filed, restated}],
    #         yoy_capex_pct, ttm_capex, ttm_basis, note,
    #         timestamp, source, data_kind, errors}.
    #   금액 단위는 공시 통화(미국 기업은 USD)의 절대금액이다.
    t = (ticker or "").strip().upper()

    async def fetch():
        return await sec_metrics.capex_series(t, quarters)
    return await cached(f"sec_capex:{t}:{quarters}", fetch, _TTL_SEC,
                        ttl_partial=_TTL_PARTIAL)


@mcp.tool()
async def get_sec_fundamentals(ticker: str, concepts: list[str],
                               years: int = 3) -> dict:
    """SEC EDGAR XBRL 원자료 — us-gaap 태그별 시계열. SEC_USER_AGENT 필요. 정형 지표는 get_sec_annual_metrics를 먼저 쓸 것.

    ticker: 미국 티커. concepts: us-gaap 태그명 리스트(['Revenues', 'NetIncomeLoss']). years: 최근 N개 회계연도(기본 3).
    fy/fp는 '보고서' 라벨이므로 기간 판단은 반드시 start/end로.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   SEC EDGAR XBRL **원자료** — us-gaap 태그별 보고 시계열. SEC_USER_AGENT 필요.
    #
    #   전용 툴(get_capex_series/get_implied_useful_life)로 안 되는 항목을 직접 팔 때 쓴다.
    #   ticker: 미국 상장사 티커. concepts: us-gaap 태그명 리스트
    #           (예: ['Revenues', 'NetIncomeLoss', 'ResearchAndDevelopmentExpense']).
    #   years: 최근 N개 회계연도(기본 3).
    #   동일 기간에 여러 제출본이 있으면 filed 최신본을 채택하고, 값이 바뀌었거나
    #   수정신고(10-K/A 등)면 restated=true로 표시한다.
    #   ※ **fy/fp는 SEC 원본 라벨이라 '그 사실의 기간'이 아니라 '그 사실이 실린
    #     보고서'의 회계연도/분기다.** 전년 동기 비교치도 당해 보고서 라벨로 오므로
    #     기간 판단은 반드시 start/end를 쓸 것.
    #   반환: {ticker, cik, entity_name,
    #         results:[{concept, unit, series:[{fy, fp, form, start, end, val,
    #                   filed, accn, restated}]}],
    #         note, timestamp, source, data_kind:'filing', errors}.
    #   ※ 태그가 여러 항목에 걸쳐 있고 회사마다 태그가 다르므로, 정형 지표가
    #     필요하면 이 툴 대신 get_sec_annual_metrics를 쓸 것(폴백·연간 추출 포함).
    t = (ticker or "").strip().upper()

    async def fetch():
        return await sec_metrics.fundamentals(t, concepts, years)
    key = f"sec_fund:{t}:{','.join(concepts or [])}:{years}"
    return await cached(key, fetch, _TTL_SEC, ttl_partial=_TTL_PARTIAL)


@mcp.tool()
async def get_sec_annual_metrics(ticker: str, years: int = 5) -> dict:
    """미국 상장사 연간 핵심지표(매출·이익·현금흐름·부채·ROE/ROIC·주식수). SEC_USER_AGENT 필요.

    us-gaap 태그 불필요 — 여러 종목 스크리닝은 get_sec_fundamentals 대신 이것.
    ticker: 미국 티커('ADBE'). years: 최근 N개 회계연도(기본 5).
    *_derived/*_adjusted/equity_negative 플래그가 true면 유도·보정값. shares_*는 금액이 아니라 주식 수.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   미국 상장사 **연간 핵심지표 한 판** — 수익력·재무구조·주주환원. SEC_USER_AGENT 필요.
    #
    #   get_sec_fundamentals와 달리 **us-gaap 태그를 몰라도 된다.** 항목마다 태그 후보를
    #   우선순위대로 시도하고(회사별 태그 편차 흡수) 실제 채택된 태그를 tags{}로 준다.
    #   여러 종목을 스크리닝할 때 원자료 대신 이 툴을 쓰면 응답이 10분의 1로 줄어든다.
    #
    #   ticker: 미국 상장사 티커(예: 'ADBE', 'AAPL', 'ORLY').
    #   years: 최근 N개 회계연도(기본 5).
    #
    #   연간값은 **기간 길이 350~380일인 사실만** 채택한다(form 라벨이 아니라 실제
    #   기간 기준). 6개월 누적·3개월 단독이 같은 배열에 섞여 오는 문제를 서버가
    #   걸러낸 결과라 그대로 합산해도 이중계상이 없다.
    #
    #   유도 필드(공시값이 없을 때만 만들고 플래그로 표시한다. 추정·보간은 없다):
    #     liabilities   — 미공시 기업은 assets − equity로 복원(liabilities_derived=true)
    #     debt_total    — 장기 + 유동성 장기부채 합
    #     net_debt      — debt_total − cash
    #     ebitda        — operating_income + dda
    #     fcf           — ocf − capex
    #     retained      — net_income − dividends − buybacks
    #     effective_tax_rate_pct — income_tax ÷ pretax_income (세전이익 양수일 때만)
    #     nopat / roic_pct       — 영업이익×(1−실효세율) ÷ (net_debt + equity)
    #                              투하자본이 0 이하면 만들지 않는다
    #
    #   ※ shares_diluted(기간 가중평균)와 shares_outstanding(회계연도 종료 시점)은
    #     **금액이 아니라 주식 수**다(unit 필드는 금액 항목의 통화다).
    #     주식분할이 있으면 SEC 원자료에 분할 전/후 값이 둘 다 남아 시계열이 끊긴다.
    #     같은 연도에 공존하는 두 값의 비율(=관측된 분할 비율)로 옛 연도를 최신 기준에
    #     맞추고 shares_split_adjusted=true로 표시한다. 실측 ORLY(15:1 분할)는 보정
    #     전 3년 증가율이 +1,217%로 나왔고 보정 후 −12.16%다.
    #   ※ roe_pct가 null이고 equity_negative=true면 자기자본이 음수라 ROE가 의미를
    #     갖지 못한다는 뜻이다(자사주 매입 누적 등). roic_pct로 대체 판단할 것.
    #
    #   ※ dividend_status='not_tagged'는 배당 태그 후보가 **전부** 미공시라는 뜻으로
    #     무배당 기업일 가능성이 높다. 이 경우 dividends는 null로 두되 retained는
    #     배당 0으로 계산하고 retained_assumes_no_dividend=true로 표시한다.
    #   반환: {ticker, cik, entity_name, unit, tags{}, dividend_status, roe_avg_pct,
    #         roic_avg_pct, shares_growth_3y_pct,
    #         series:[{fy, end, revenue, operating_income, net_income, dda, ocf, capex,
    #                  dividends, buybacks, rnd, pretax_income, income_tax,
    #                  shares_diluted, shares_outstanding,
    #                  assets, liabilities, equity, cash, debt_total, net_debt,
    #                  invested_capital, ebitda, fcf, nopat, retained,
    #                  shareholder_returns, roe_pct, roic_pct, effective_tax_rate_pct,
    #                  operating_margin_pct, rnd_to_revenue_pct, net_debt_to_ebitda,
    #                  liabilities_derived, retained_assumes_no_dividend,
    #                  equity_negative, shares_split_adjusted, restated}],
    #         note, timestamp, source, data_kind:'filing', errors}.
    #   roe_avg_pct/roic_avg_pct는 최근 3개 회계연도의 단순평균,
    #   shares_growth_3y_pct는 3개 회계연도 전 대비 희석주식수 증가율이다(주주 희석 판정용).
    t = (ticker or "").strip().upper()

    async def fetch():
        return await sec_metrics.annual_metrics(t, years)
    return await cached(f"sec_annual:{t}:{years}", fetch, _TTL_SEC,
                        ttl_partial=_TTL_PARTIAL)


@mcp.tool()
async def get_rpo_backlog(ticker: str, quarters: int = 8) -> dict:
    """잔여 이행의무(RPO) 수주잔고 시계열 — 클라우드·구독형 계약 백로그. SEC_USER_AGENT 필요.

    ticker: 미국 티커('MSFT'). quarters: 최근 분기 수(기본 8).
    미공시 기업이 많다 — 없으면 disclosed=false. ambiguous=true면 같은 시점 다중 값 중 최신 1건만 채택한 것.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   잔여 이행의무(RPO) **수주잔고** 시계열 — 클라우드·구독형 계약 백로그.
    #   SEC_USER_AGENT 필요.
    #
    #   ticker: 미국 상장사 티커(예: 'MSFT', 'GOOGL', 'ORCL').
    #   quarters: 최근 분기 수(기본 8).
    #   us-gaap:RevenueRemainingPerformanceObligation 기준이며 **미공시 기업이 많다** —
    #   없으면 disclosed=false, series=[] 로 반환한다(추정하지 않는다).
    #   ※ RPO는 세그먼트 축이 붙은 다중 사실로 오는 일이 잦은데 companyconcept는 축을
    #     주지 않는다. 같은 시점에 값이 여럿이면 합산하지 않고 filed 최신 1건만
    #     채택하며 ambiguous=true로 표시한다.
    #   반환: {ticker, cik, entity_name, disclosed, unit,
    #         series:[{end, val, form, filed, restated, ambiguous}],
    #         percentage, qoq_pct, yoy_pct, note,
    #         timestamp, source, data_kind, errors}.
    t = (ticker or "").strip().upper()

    async def fetch():
        return await sec_metrics.rpo_backlog(t, quarters)
    return await cached(f"sec_rpo:{t}:{quarters}", fetch, _TTL_SEC,
                        ttl_partial=_TTL_PARTIAL)


# ------------------------------------------ 미국 신용스프레드·금리(FRED)

_TTL_FRED = 21600.0   # FRED 일별 갱신 → 6시간


@mcp.tool()
async def get_credit_spreads(series: list[str] | None = None,
                             period: str = "1y") -> dict:
    """미국 신용스프레드·금리곡선(FRED) — 위험선호 국면 판단, capex 사이클 선행지표. 키 불필요.

    series: FRED 시리즈 ID. 기본 IG OAS·하이일드 OAS·BBB OAS·국채 10년(DGS10)·10Y-2Y(T10Y2Y).
    period: '1mo','3mo','6mo','1y'(기본),'2y','5y'.
    절대 레벨이 아니라 percentile_1y/5y로 판단. change_1m/3m은 절대차(%p).
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   미국 신용스프레드·금리곡선(FRED) — 위험선호 국면 판단. 키 불필요.
    #
    #   회사채 스프레드(OAS) 확대는 자금조달 비용 상승 → 설비투자 축소로 이어져
    #   **AI capex 사이클에 선행**한다. get_capex_series(실제 집행액)와 함께 읽는다.
    #
    #   series: FRED 시리즈 ID. 기본 5종 —
    #           'BAMLC0A0CM'(IG 회사채 OAS), 'BAMLH0A0HYM2'(하이일드 OAS),
    #           'BAMLC0A4CBBB'(BBB OAS), 'DGS10'(국채 10년), 'T10Y2Y'(10Y-2Y).
    #   period: 반환할 points 기간 — '1mo','3mo','6mo','1y'(기본),'2y','5y'.
    #           **백분위는 period와 무관하게 항상 1년/5년 기준**으로 계산한다.
    #   관측이 많으면 주간·월간으로 자동 축약한다(interval 필드 참고).
    #   개별 시리즈 실패는 그 행의 error로만 남긴다(부분 성공, 예외 없음).
    #   반환: {as_of, period, count,
    #         series:[{id, name, unit, latest, latest_date, change_1m, change_3m,
    #                  percentile_1y, percentile_5y, interval, count,
    #                  points:[{date, value}]}],
    #         note, timestamp, source:'FRED', data_kind:'prev_close', errors}.
    #   ※ **절대 레벨만으로는 판단할 수 없다.** percentile_1y/5y와 함께 읽을 것.
    #     change_1m/3m은 비율(%)이 아니라 절대차(%p)다.
    ids = [str(s).strip().upper() for s in (series or fred.DEFAULT_IDS)
           if str(s).strip()]

    async def fetch():
        return await fred.spreads(ids, period)
    return await cached(f"fred:{','.join(ids)}:{period}", fetch, _TTL_FRED,
                        ttl_partial=_TTL_PARTIAL)


# ---------------------------------------------------------------- 거시경제


@mcp.tool()
async def get_macro_indicators(keywords: list[str] | None = None) -> dict:
    """한국은행 ECOS 100대 통계지표 — 거시경제 스냅샷. ECOS_API_KEY 필요.

    keywords: 지표명/분류명 부분일치 필터. 미지정 시 기본 관심지표(기준금리·국고채·물가·M2·가계신용·환율·성장), []면 100개 전체.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   한국은행 ECOS 100대 통계지표 — 거시경제 스냅샷. ECOS_API_KEY 필요.
    #
    #   keywords: 지표명/분류명 부분일치 필터. 미지정 시 기본 관심지표
    #   (기준금리/국고채/CD/콜금리/소비자물가/M2/가계신용/원달러/경제성장).
    #   빈 리스트([])를 주면 100개 전체 반환.
    #   반환: {name, keywords, total_available, count,
    #         indicators:[{분류, 지표명, 값, 단위, 기준시점}], source}.
    #   부동산(금리·가계신용)과 주식(성장·물가) 판단의 공통 기초 지표.
    async def fetch():
        return await _cascade("거시지표",
                              lambda: ecos.key_statistics(keywords))
    kw_key = ",".join(keywords) if keywords else ("_all" if keywords == [] else "_default")
    return await cached(f"macro:{kw_key}", fetch, _TTL_MACRO)


@mcp.tool()
async def get_macro_series(indicator: str = "기준금리", periods: int = 36) -> dict:
    """거시지표 시계열(한국은행 ECOS). ECOS_API_KEY 필요. 최신값 스냅샷은 get_macro_indicators.

    indicator: '기준금리','콜금리','CD금리','국고채3년','국고채10년','소비자물가','M2','가계신용' 또는 '통계표코드/항목코드/주기'('722Y001/0101000/M').
    periods: 관측 수(기본 36). 금리는 changes(%p), 지수·잔액은 changes_pct(%)로 읽는다.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   거시지표 **시계열**(한국은행 ECOS 통계표). ECOS_API_KEY 필요.
    #
    #   indicator: 프리셋 이름 — '기준금리', '콜금리', 'CD금리', '국고채3년',
    #              '국고채10년', '소비자물가', 'M2', '가계신용'.
    #              프리셋에 없으면 '통계표코드/항목코드/주기'로 직접 지정
    #              (예: '722Y001/0101000/M'). 주기는 M(월)/Q(분기)/D(일)/A(년).
    #   periods: 조회할 관측 수(월 계열이면 개월 수, 기본 36).
    #   반환: {name, stat_code, item_code, cycle, unit, count,
    #         points:[{time, value}], stats:{start_value, end_value, change,
    #         change_pct, high/low(+시점)}, changes/changes_pct:{'3개월','6개월','12개월'},
    #         source}.
    #   금리(연%)는 changes(절대 %p)로, 지수·잔액은 changes_pct(%)로 읽는다
    #   (기준금리 2.50→2.75는 '+10%'가 아니라 '+0.25%p').
    #   최신값 여러 개를 한눈에 보려면 get_macro_indicators(스냅샷)를 쓴다.
    async def fetch():
        return await _cascade(f"거시시계열:{indicator}",
                              lambda: ecos.series(indicator, periods))
    return await cached(f"macro_series:{indicator}:{periods}", fetch, _TTL_MACRO)


@mcp.tool()
async def get_realty_price_index(region: str = "전국", kind: str = "매매",
                                 house_type: str = "아파트", months: int = 36,
                                 source: str = "부동산원") -> dict:
    """주택 매매·전세 가격지수 시계열(ECOS 중계) — 시장 방향 판단용. ECOS_API_KEY 필요.

    region: 시도 단위('전국','수도권','지방','서울','경기' 등 시도명, '5대광역시'). 시군구는 지수 없음 — 실거래 tool 사용.
    kind: '매매'/'전세'. house_type: '아파트'/'종합'/'연립다세대'/'단독주택'.
    source: '부동산원'(기본) 또는 'kb'(전국·서울만). 두 지수 수치는 직접 비교 금지.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   주택 매매·전세 **가격지수 시계열**(ECOS 중계). ECOS_API_KEY 필요.
    #
    #   실거래가(get_apt_trade_summary)는 단지·평형 편차가 커서 시장 방향을 보기
    #   어렵다. 지수와 함께 봐야 해석이 된다.
    #
    #   region: 시도 단위 — '전국','수도권','지방','서울','경기','인천','부산',
    #           '대구','광주','대전','울산','세종','강원','충북','충남','전북',
    #           '전남','경북','경남','제주','5대광역시','6대광역시','8개도','9개도'.
    #           **시군구(강남구 등)는 지수가 없다** — 실거래 tool을 쓴다.
    #   kind: '매매'(기본) 또는 '전세'. house_type: '아파트'(기본)/'종합'/
    #         '연립다세대'/'단독주택'.
    #   source: '부동산원'(기본, 지역 세분·공표 지연 있음) 또는 'kb'(전국·서울만,
    #           최신월 반영이 빠름). 기준월이 달라 두 지수의 수치를 직접 비교하면 안 된다.
    #   반환: {name, region, kind, house_type, org, unit(기준월=100), count,
    #         points:[{time, value}], stats, changes/changes_pct:{'3개월','6개월','12개월'},
    #         note, source}.
    async def fetch():
        return await _cascade(
            f"주택가격지수:{region}:{kind}",
            lambda: realty_index.price_index(region, kind, house_type, months, source),
        )
    key = f"realty_idx:{region}:{kind}:{house_type}:{months}:{source}"
    return await cached(key, fetch, _TTL_MACRO)


# ---------------------------------------------------------------- 포트폴리오


@mcp.tool()
async def get_portfolio_snapshot(path: str | None = None) -> dict:
    """로컬 보유자산 파일 기반 포트폴리오 평가·손익·자산배분 스냅샷.

    path: 포트폴리오 파일(JSON/YAML). 미지정 시 PORTFOLIO_FILE_PATH → './portfolio.json'. 스키마는 README 참고.
    USD 자산은 원화 환산, apt는 단지평균 평당가 기반 추정치. 개별 시세 실패는 price_error로 남는다.
    """
    # 상세(도구 설명에서 제외 — 대화마다 실리는 토큰 절약):
    #   로컬 보유자산 파일 기반 포트폴리오 평가·손익·자산배분 스냅샷.
    #
    #   path: 포트폴리오 파일 경로(JSON, .yml/.yaml은 PyYAML 필요). 미지정 시
    #         PORTFOLIO_FILE_PATH 환경변수 → './portfolio.json' 순. 스키마는 README 참고
    #         (holdings:[{type: stock|etf|crypto|apt, ticker/region, quantity,
    #          avg_price, ...}], cash:{KRW,USD}).
    #   종목별 시세는 기존 tool(네이버/야후/코인게코/국토부)로 병렬 조회하며, 개별 실패는
    #   해당 보유분의 price_error로만 남기고 나머지는 계속 평가한다(부분 성공).
    #   USD 자산이 있으면 환율을 1회 조회해 원화 환산. apt는 최근 N개월 단지평균
    #   평당가 기반 추정치(정확한 시세 아님).
    #   반환: {as_of, usd_krw, holdings(평가액·손익·수익률), cash_value_krw,
    #         allocation_pct(자산군별 %), totals, errors, source}.
    try:
        data, abspath = portfolio.load_file(path)
    except Exception as e:  # noqa: BLE001 - 파일 문제는 안내 메시지로
        return fail("포트폴리오", e)

    fetchers = {
        "stock": get_stock_price,
        "etf": get_etf_price,
        "crypto": get_crypto,
        "apt": lambda region, ym, months: get_apt_trade_summary(region, ym, months),
        "fx": lambda: get_exchange_rate("USD/KRW"),
    }
    try:
        snap = await portfolio.snapshot(data, fetchers)
    except Exception as e:  # noqa: BLE001
        return fail("포트폴리오", e)
    snap["file"] = abspath
    return snap


# ---------------------------------------------------------------- 스냅샷


@mcp.tool()
async def get_market_snapshot() -> dict:
    """데일리 리포트용 핵심 지표 일괄 조회.

    KOSPI·KOSDAQ·USD/KRW·S&P500(^GSPC)·나스닥(^IXIC)·SOX(^SOX)·BTC·ETH를
    병렬 조회해 정규화 리스트로 반환. 일부 실패해도 가능한 것만 채운다.
    """
    tasks = {
        "KOSPI": get_kospi(),
        "KOSDAQ": get_kosdaq(),
        "USD/KRW": get_exchange_rate("USD/KRW"),
        "S&P500": get_stock_price("^GSPC"),
        "NASDAQ": get_stock_price("^IXIC"),
        "SOX": get_stock_price("^SOX"),
        "BTC": get_crypto("BTC", "KRW"),
        "ETH": get_crypto("ETH", "KRW"),
    }
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    items = []
    for key, res in zip(tasks.keys(), results):
        if isinstance(res, Exception):
            items.append(fail(key, res))
        else:
            items.append(res)
    return {"snapshot": items, "count": len(items)}


if __name__ == "__main__":
    mcp.run()
