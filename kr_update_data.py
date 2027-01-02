# -*- coding: utf-8 -*-
import datetime
import io
import os
import re
import sqlite3
import sys
import time
import requests
import yfinance as yf
import FinanceDataReader as fdr
import numpy as np
import OpenDartReader
import pandas as pd

from kr_financials import (
    DB_NAME,
    assign_smr_grades,
    collect_smr_metrics_for_universe,
    get_dart_api_key,
    init_financials_table,
    needs_financial_update,
    select_rotation_targets,
    sync_symbol_financials,
    update_fetch_meta,
)

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
if DART_API_KEY:
    os.environ["DART_API_KEY"] = DART_API_KEY

# 조용한 실패 방지: 정상 실행 시 약 2,400여 종목이 수집된다. 이보다 지나치게 적으면 실패로 처리한다.
MIN_EXPECTED_STOCKS = 500

# 시장 수급(매집일/분산일/스톨링) 대상 대표 지수: index_code -> (야후 티커 후보들, 앞에서부터 시도)
MARKET_INDEX_TARGETS = {
    "KOSPI": ["^KS11", "KOSPI"],
    "KOSDAQ": ["^KQ11", "KSQ"],
}

# my-stock/update_data.py의 market_index_daily와 동일한 컬럼 구성 (PRIMARY KEY: index_code, Date)
MARKET_INDEX_DAILY_COLUMNS = [
    "index_code",
    "Date",
    "Close",
    "Volume",
    "PrevClose",
    "PrevVolume",
    "PctChange",
    "IsAccumulation",
    "IsDistribution",
    "IsStalling",
]

MARKET_INDEX_DAILY_DDL = """
    CREATE TABLE market_index_daily (
        index_code TEXT,
        Date TEXT,
        Close REAL,
        Volume REAL,
        PrevClose REAL,
        PrevVolume REAL,
        PctChange REAL,
        IsAccumulation INTEGER,
        IsDistribution INTEGER,
        IsStalling INTEGER,
        PRIMARY KEY (index_code, Date)
    )
"""

# GitHub 파일 100MB 제한으로 푸시가 거부되기 전에 막는 DB 크기 가드 기준 (워크플로 단계와 동일)
DB_SIZE_WARN_BYTES = 75 * 1024 * 1024
DB_SIZE_STOP_BYTES = 90 * 1024 * 1024

# 시세 폴백: fdr(KRX)가 차단될 때 사용하는 네이버 금융 일봉 차트 API
NAVER_FCHART_URL = (
    "https://fchart.stock.naver.com/sise.nhn?symbol={ticker}&timeframe=day&count={count}&requestType=0"
)
NAVER_USER_AGENT = "Mozilla/5.0"
NAVER_FETCH_TIMEOUT = 10
# fdr.DataReader가 초반에 연속 몇 종목 실패하면 실행 전체를 네이버 폴백으로 전환할지
FDR_CONSECUTIVE_FAIL_LIMIT = 5

# 업종 매핑 보호: KIND가 차단(403 등)돼도 직전 DB 업종 캐시를 유지해 '기타업종' 덮어쓰기를 막는다.
INVALID_INDUSTRY_LABELS = {"", "기타업종", "none", "nan", "null"}
DEFAULT_INDUSTRY_LABEL = "기타업종"
# KIND/DB 캐시의 유효 업종 매핑이 후보 종목의 이 비율 미만이면 "충분하지 않음"으로 본다.
MIN_VALID_INDUSTRY_RATIO = 0.5


def _valid_industry_mask(series: pd.Series) -> pd.Series:
    """실제 업종 라벨만 True ('기타업종'/빈값/NULL 제외)."""
    s = series.astype("object")
    cleaned = s.where(s.notna(), "").astype(str).str.strip()
    return ~cleaned.str.lower().isin(INVALID_INDUSTRY_LABELS)


def _min_valid_industry_count(n_total: int) -> int:
    """유효 업종 매핑이 '충분'하다고 볼 최소 종목 수 (후보의 절반, 최소 1)."""
    if n_total <= 0:
        return 1
    return max(1, int(np.ceil(n_total * MIN_VALID_INDUSTRY_RATIO)))


def _load_db_industry_cache(conn) -> dict:
    """기존 DB repo_results에 저장된 symbol -> industry 캐시 (유효 업종만)."""
    try:
        df_cache = pd.read_sql("SELECT symbol, industry FROM repo_results", conn)
    except Exception:
        return {}
    if df_cache.empty or "industry" not in df_cache.columns:
        return {}
    df_cache["symbol"] = df_cache["symbol"].astype(str).str.strip().str.zfill(6)
    mask = _valid_industry_mask(df_cache["industry"])
    if not mask.any():
        return {}
    valid = df_cache.loc[mask].copy()
    valid["industry"] = valid["industry"].astype(str).str.strip()
    return valid.drop_duplicates("symbol", keep="last").set_index("symbol")["industry"].to_dict()


def _fetch_naver_chart_xml(ticker: str, count: int = 420, session: requests.Session = None) -> str:
    """네이버 금융 fchart 일봉 XML을 EUC-KR로 디코딩해 반환한다(일시 오류 시 1회 재시도)."""
    symbol = str(ticker).strip().zfill(6)
    url = NAVER_FCHART_URL.format(ticker=symbol, count=int(count))
    headers = {"User-Agent": NAVER_USER_AGENT}
    getter = session.get if session is not None else requests.get
    last_exc = None
    for attempt in range(2):
        try:
            res = getter(url, headers=headers, timeout=NAVER_FETCH_TIMEOUT)
            res.raise_for_status()
            return res.content.decode("euc-kr", errors="replace")
        except Exception as e:
            last_exc = e
            if attempt == 0:
                time.sleep(0.3)
    raise last_exc


def _parse_naver_ohlcv_xml(text: str) -> pd.DataFrame:
    """`<item data="YYYYMMDD|O|H|L|C|V" />` 목록을 DatetimeIndex OHLCV DataFrame으로 변환한다."""
    rows = []
    for item in re.findall(r'<item[^>]*\bdata="([^"]+)"', text or ""):
        parts = item.strip().split("|")
        if len(parts) < 6:
            continue
        rows.append(parts[:6])
    cols = ["Open", "High", "Low", "Close", "Volume"]
    if not rows:
        return pd.DataFrame(columns=cols)

    df = pd.DataFrame(rows, columns=["Date"] + cols)
    df["Date"] = pd.to_datetime(df["Date"], format="%Y%m%d", errors="coerce")
    for col in cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["Date"] + cols)
    df = df[df["Close"] > 0]
    df = df.set_index("Date").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df[cols].astype(float)


def fetch_naver_ohlcv(
    ticker: str,
    start_date=None,
    end_date=None,
    count: int = 420,
    session: requests.Session = None,
) -> pd.DataFrame:
    """네이버 금융(fchart) 일봉 OHLCV를 받아 DatetimeIndex 오름차순 DataFrame으로 반환한다.

    - count=420이면 약 1.7년치(240거래일 이상 확보, 기존 start_date=today-480일과 대응).
    - start_date/end_date는 양끝 포함(inclusive)으로 날짜 범위를 필터링한다.
    - Close <= 0(비정상/결측) 행은 제외한다.
    """
    text = _fetch_naver_chart_xml(ticker, count=count, session=session)
    df = _parse_naver_ohlcv_xml(text)
    if df.empty:
        return df
    if start_date is not None:
        df = df[df.index >= pd.Timestamp(start_date)]
    if end_date is not None:
        df = df[df.index <= pd.Timestamp(end_date)]
    return df.sort_index()


def init_database():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS repo_results (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            price REAL,
            rs_score INTEGER,
            industry_rs_score INTEGER,
            smr_grade TEXT,
            ad_grade TEXT,
            adv_50 REAL,
            industry TEXT,
            price_date TEXT,
            date_ok INTEGER,
            ma_50 REAL,
            ma_150 REAL,
            ma_200 REAL,
            ma_200_up INTEGER,
            high_52w REAL,
            low_52w REAL,
            tt_score INTEGER,
            tt_pass INTEGER,
            atr_ratio REAL,
            vol_dry_ratio REAL,
            vcp_ready INTEGER
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS rs_history (
            symbol TEXT,
            date TEXT,
            rs_score INTEGER,
            industry_rs_score INTEGER,
            PRIMARY KEY (symbol, date)
        )
        """
    )
    init_financials_table(conn)
    conn.commit()
    conn.close()


def _apply_distribution_flags(df_idx: pd.DataFrame) -> pd.DataFrame:
    """my-stock/update_data.py와 동일한 오닐 IBD 기준으로 매집일/분산일/스톨링을 계산한다.

    - 매집일(IsAccumulation): PctChange >= 0.2  AND Volume > PrevVolume
    - 분산일(IsDistribution): PctChange <= -0.2 AND Volume > PrevVolume
    - 스톨링(IsStalling): 0 < PctChange < 0.5 AND Volume > PrevVolume AND 윗꼬리 비율 >= 0.5
      (윗꼬리 비율 = (High - Close) / (High - Low))
    """
    df_idx = df_idx.copy()
    df_idx["PrevClose"] = df_idx["Close"].shift(1)
    df_idx["PrevVolume"] = df_idx["Volume"].shift(1)
    df_idx["PctChange"] = df_idx["Close"].pct_change() * 100

    # 1. 매집일: 지수가 0.2% 이상 상승 AND 거래량 증가
    df_idx["IsAccumulation"] = (
        (df_idx["PctChange"] >= 0.2) & (df_idx["Volume"] > df_idx["PrevVolume"])
    ).astype(int)

    # 2. 분산일: 지수가 0.2% 이상 하락(<= -0.2%) AND 거래량 증가
    df_idx["IsDistribution"] = (
        (df_idx["PctChange"] <= -0.2) & (df_idx["Volume"] > df_idx["PrevVolume"])
    ).astype(int)

    # 3. 스톨링: 소폭 상승(0 < PctChange < 0.5%) + 거래량 증가 + 윗꼬리 비율 50% 이상
    if "High" in df_idx.columns and "Low" in df_idx.columns:
        rng = (df_idx["High"] - df_idx["Low"]).replace(0, np.nan)
        upper_wick_ratio = (df_idx["High"] - df_idx["Close"]) / rng
        df_idx["IsStalling"] = (
            (df_idx["PctChange"] > 0)
            & (df_idx["PctChange"] < 0.5)
            & (df_idx["Volume"] > df_idx["PrevVolume"])
            & (upper_wick_ratio >= 0.5)
        ).fillna(0).astype(int)
    else:
        df_idx["IsStalling"] = 0

    return df_idx


def _ensure_market_index_daily_table(conn):
    """market_index_daily를 my-stock과 동일한 스키마(PK: index_code, Date)로 보장한다.

    index_code가 없던 구버전 테이블(코스닥 단일 지수 시절)은 기존 이력을
    index_code='KOSDAQ'으로 보존하면서 새 스키마로 옮긴다.
    """
    exists = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_index_daily'"
        ).fetchone()
        is not None
    )
    if not exists:
        conn.execute(MARKET_INDEX_DAILY_DDL)
        conn.commit()
        return

    cols = [r[1] for r in conn.execute("PRAGMA table_info(market_index_daily)")]
    if "index_code" in cols and "IsStalling" in cols:
        return

    old = pd.read_sql("SELECT * FROM market_index_daily", conn)
    conn.execute("DROP TABLE market_index_daily")
    conn.execute(MARKET_INDEX_DAILY_DDL)
    if not old.empty and "Date" in old.columns and "Close" in old.columns and "Volume" in old.columns:
        if "index_code" not in old.columns:
            old["index_code"] = "KOSDAQ"  # 구버전 테이블은 코스닥(^KQ11) 단일 지수만 저장했다
        else:
            old["index_code"] = old["index_code"].fillna("KOSDAQ")
        old["Date"] = pd.to_datetime(old["Date"], errors="coerce")
        old = old.dropna(subset=["Date"]).sort_values("Date").reset_index(drop=True)
        for col in ("Close", "Volume", "High", "Low"):
            if col in old.columns:
                old[col] = pd.to_numeric(old[col], errors="coerce")
        old = old.dropna(subset=["Close", "Volume"]).reset_index(drop=True)
        if not old.empty:
            old = _apply_distribution_flags(old)
            old["Date"] = old["Date"].dt.strftime("%Y-%m-%d")
            old = old.drop_duplicates(subset=["index_code", "Date"], keep="last")
            old[MARKET_INDEX_DAILY_COLUMNS].to_sql("market_index_daily", conn, if_exists="append", index=False)
        print(f"    ℹ️ market_index_daily 구버전 스키마를 새 스키마로 이전했습니다 ({len(old)}행, index_code=KOSDAQ)")
    conn.commit()


def calculate_market_distribution_days():
    """📈 [시장 수급 분석] 코스피/코스닥 대표 지수의 매집일/분산일/스톨링 계산 후 DB 저장

    판정 기준은 my-stock/update_data.py와 동일하다(_apply_distribution_flags 참고).
    지수별로 수신에 성공한 경우에만 그 지수의 기존 이력을 새 데이터로 교체하며,
    수신 실패한 지수의 기존 이력은 지우지 않고 보존한다.
    """
    print(" 🚀 [0/4] 시장 지수(코스피/코스닥) 매집일/분산일/스톨링 수급 분석 중...")
    frames = []

    for index_code, tickers in MARKET_INDEX_TARGETS.items():
        used_ticker, df_idx = None, None
        for ticker in tickers:
            try:
                cand = yf.download(ticker, period="1y", interval="1d", progress=False)
            except Exception as e:
                print(f" ⚠️ {index_code}({ticker}) 지수 수신 오류: {e}")
                cand = None
            if cand is not None and not cand.empty:
                df_idx, used_ticker = cand, ticker
                break
            print(f" ⚠️ {index_code}({ticker}) 지수 데이터가 비어 있습니다. 다음 티커로 시도합니다.")

        if df_idx is None:
            print(f" ⚠️ {index_code} 지수 데이터를 받지 못했습니다. 기존 {index_code} 이력은 그대로 보존합니다.")
            continue

        try:
            if isinstance(df_idx.columns, pd.MultiIndex):
                df_idx = df_idx.copy()
                df_idx.columns = df_idx.columns.get_level_values(0)

            df_idx = df_idx.reset_index()
            date_col = "Date" if "Date" in df_idx.columns else df_idx.columns[0]
            df_idx = df_idx.rename(columns={date_col: "Date"})
            if "Close" not in df_idx.columns or "Volume" not in df_idx.columns:
                print(f" ⚠️ {index_code}({used_ticker}) 응답에 Close/Volume 컬럼이 없습니다 ({list(df_idx.columns)}). 기존 이력을 보존합니다.")
                continue

            # .dt accessor 오류(datetimelike 아님) 방지: 날짜/수치 컬럼을 명시적으로 변환
            df_idx["Date"] = pd.to_datetime(df_idx["Date"], errors="coerce")
            for col in ("Close", "Volume", "High", "Low"):
                if col in df_idx.columns:
                    df_idx[col] = pd.to_numeric(df_idx[col], errors="coerce")
            df_idx = df_idx.dropna(subset=["Date", "Close", "Volume"])
            df_idx = df_idx.sort_values("Date").reset_index(drop=True)
            if df_idx.empty:
                print(f" ⚠️ {index_code}({used_ticker}) 지수 데이터가 비어 있어 건너뜁니다. 기존 이력을 보존합니다.")
                continue

            df_idx = _apply_distribution_flags(df_idx)
            df_idx["index_code"] = index_code
            df_idx["Date"] = df_idx["Date"].dt.strftime("%Y-%m-%d")
            frames.append(df_idx[MARKET_INDEX_DAILY_COLUMNS])
            print(
                f"    ✅ {index_code}({used_ticker}) {len(df_idx)}거래일 계산 완료 "
                f"(최신 {df_idx['Date'].iloc[-1]})"
            )
        except Exception as e:
            print(f" ⚠️ {index_code}({used_ticker}) 수급 계산 중 오류 발생: {e} (기존 이력은 보존됩니다)")

    if not frames:
        print(" ⚠️ 코스피/코스닥 지수 데이터를 모두 받지 못해 market_index_daily DB를 변경하지 않고 보존합니다.")
        return

    conn = sqlite3.connect(DB_NAME)
    try:
        _ensure_market_index_daily_table(conn)
        for frame in frames:
            idx_code = frame["index_code"].iloc[0]
            conn.execute("DELETE FROM market_index_daily WHERE index_code = ?", (idx_code,))
            frame.to_sql("market_index_daily", conn, if_exists="append", index=False)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f" ⚠️ market_index_daily 저장 중 오류 발생: {e} (기존 DB를 보존합니다)")
        return
    finally:
        conn.close()

    saved = ", ".join(f"{f['index_code'].iloc[0]} {len(f)}건" for f in frames)
    print(f"    ✅ 시장 지수 매집일/분산일/스톨링 DB 저장 완료 ({saved})")


def _is_common_stock(name: str, row: pd.Series) -> bool:
    name_str = str(name).strip()
    if not name_str:
        return False

    # 우선주·스팩·리츠·펀드·ETN 등 제외 (필요 시 KRX 별도 컬럼으로 보강)
    exclude_patterns = [
        r"우$",
        r"우[AB]$",
        r"\d+우",
        r"스팩",
        r"SPAC",
        r"리츠",
        r"ETN",
        r"ETF",
        r"선물",
        r"인버스",
        r"레버리지",
    ]
    for pat in exclude_patterns:
        if re.search(pat, name_str, flags=re.IGNORECASE):
            return False

    for col in ("Type", "SecugrpNm", "Kind"):
        if col in row.index and pd.notna(row[col]):
            val = str(row[col]).lower()
            if any(k in val for k in ("preferred", "우선", "spac", "reit", "etf", "etn")):
                return False

    return True


def _pct_to_1_99(pct):
    """백분위(0~1)를 미국과 동일한 1~99 점수로 매핑 (최고점 99)."""
    if isinstance(pct, pd.Series):
        return np.clip((pct * 98 + 1).round(), 1, 99).astype(int)
    return int(np.clip(round(float(pct) * 98 + 1), 1, 99))


def _compute_industry_rs_scores(df_res: pd.DataFrame, min_stocks: int = 5) -> pd.Series:
    """업종 단위로 평균 RS를 계산한 뒤 1~99 점수로 변환해 종목에 매핑.

    - date_ok == 1 (정확한 기준일) 종목만 집계한다.
    - 5종목 미만 업종은 가짜 중앙값을 넣지 않고 np.nan 처리한다(미국과 동일).
    """
    out = pd.Series(np.nan, index=df_res.index, dtype=float)
    if df_res.empty or "rs_score" not in df_res.columns:
        return out
    work = df_res
    if "date_ok" in df_res.columns:
        work = df_res[df_res["date_ok"] == 1]
    work = work[work["rs_score"].notna()]
    # '기타업종'/빈값/NULL은 업종 집계에서 제외한다(전 종목이 기타업종으로 쏠릴 때 전부 99가 되는 것 방지)
    work = work[_valid_industry_mask(work["industry"])]
    if work.empty:
        return out

    stats = (
        work.groupby("industry", dropna=False)
        .agg(
            mean_rs=("rs_score", "mean"),
            stock_count=("symbol", "count"),
        )
    )
    valid = stats[stats["stock_count"] >= min_stocks].copy()
    if valid.empty:
        return out

    # 동률 평균 순위 기반 1~99 스케일링 (최고점 99)
    ranks = valid["mean_rs"].rank(pct=True, method="average")
    scores = _pct_to_1_99(ranks)
    score_map = scores.to_dict()
    out.loc[work.index] = work["industry"].map(score_map)
    return out


def compute_atr_ratio(high, low, close, short_window: int = 10, long_window: int = 50) -> float:
    """최근 short일 일평균 True Range ÷ 최근 long일 일평균 True Range (0나누기 방어)."""
    high = pd.to_numeric(pd.Series(high), errors="coerce").reset_index(drop=True)
    low = pd.to_numeric(pd.Series(low), errors="coerce").reset_index(drop=True)
    close = pd.to_numeric(pd.Series(close), errors="coerce").reset_index(drop=True)
    n = len(close)
    if n < long_window or n == 0:
        return np.nan
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1, skipna=True)
    atr_short = tr.tail(short_window).mean()
    atr_long = tr.tail(long_window).mean()
    if pd.isna(atr_short) or pd.isna(atr_long) or float(atr_long) <= 0:
        return np.nan
    return float(atr_short / atr_long)


def compute_volume_dry_ratio(volume, short_window: int = 10, long_window: int = 50) -> float:
    """최근 short일 평균 거래량 ÷ 최근 long일 평균 거래량 (0나누기 방어)."""
    vol = pd.to_numeric(pd.Series(volume), errors="coerce").reset_index(drop=True)
    if len(vol) < long_window or len(vol) == 0:
        return np.nan
    short_avg = vol.tail(short_window).mean()
    long_avg = vol.tail(long_window).mean()
    if pd.isna(short_avg) or pd.isna(long_avg) or float(long_avg) <= 0:
        return np.nan
    return float(short_avg / long_avg)


def compute_trend_template(
    close,
    ma_50,
    ma_150,
    ma_200,
    ma_200_up,
    high_52w,
    low_52w,
    rs_score,
    history_len=252,
):
    """미너비니 Trend Template 7조건 + RS>=70(8조건) -> (tt_score, tt_pass)."""
    vals = [close, ma_50, ma_150, ma_200, high_52w, low_52w]
    if history_len is None or int(history_len) < 252:
        return 0, 0
    if any(v is None or pd.isna(v) for v in vals):
        return 0, 0
    close = float(close)
    ma_50 = float(ma_50)
    ma_150 = float(ma_150)
    ma_200 = float(ma_200)
    high_52w = float(high_52w)
    low_52w = float(low_52w)
    up = 1 if (ma_200_up is not None and not pd.isna(ma_200_up) and int(ma_200_up) == 1) else 0

    conditions = [
        close > ma_150 and close > ma_200,
        ma_150 > ma_200,
        up == 1,
        ma_50 > ma_150 and ma_50 > ma_200,
        close > ma_50,
        close >= low_52w * 1.30,
        close >= high_52w * 0.75,
    ]
    tt_score = int(sum(bool(c) for c in conditions))
    rs_ok = rs_score is not None and not pd.isna(rs_score) and float(rs_score) >= 70
    tt_pass = int(tt_score == 7 and rs_ok)
    return tt_score, tt_pass


def compute_vcp_ready(tt_pass, atr_ratio, vol_dry_ratio, close, high_52w) -> int:
    """TT 통과 + ATR 수축/거래량 마름 + 52주 고가 -20% 이내 -> VCP 후보."""
    if int(tt_pass or 0) != 1:
        return 0
    vals = [atr_ratio, vol_dry_ratio, close, high_52w]
    if any(v is None or pd.isna(v) for v in vals):
        return 0
    close = float(close)
    return int(
        float(atr_ratio) <= 0.85
        and float(vol_dry_ratio) <= 0.85
        and close >= float(high_52w) * 0.80
    )


def apply_cross_sectional_scores(df_res: pd.DataFrame, snapshot_date_str: str) -> pd.DataFrame:
    """기준일 일치(date_ok) 종목만 백분위·RS 이력에 반영하고 TT/VCP를 계산한다."""
    df = df_res.copy()
    if "price_date" not in df.columns:
        df["price_date"] = pd.to_datetime(df["last_date"]).dt.strftime("%Y-%m-%d")
    df["date_ok"] = (df["price_date"].astype(str) == str(snapshot_date_str)).astype(int)
    ok = df["date_ok"] == 1

    df["rs_score"] = np.nan
    rs_mask = ok & df["raw_momentum"].notna()
    if rs_mask.any():
        pct_rs = df.loc[rs_mask, "raw_momentum"].rank(pct=True, method="average")
        df.loc[rs_mask, "rs_score"] = _pct_to_1_99(pct_rs)

    df["ad_grade"] = "N/A"
    ad_mask = ok & df["ad_ratio"].notna()
    if ad_mask.any():
        pct_ad = df.loc[ad_mask, "ad_ratio"].rank(pct=True, method="average")
        ad_idx = (pct_ad * 4.9999).astype(int).clip(0, 4)
        ad_labels = ["E", "D", "C", "B", "A"]
        df.loc[ad_mask, "ad_grade"] = ad_idx.map(lambda i: ad_labels[int(i)])

    df["industry_rs_score"] = _compute_industry_rs_scores(df, min_stocks=5)

    tt_scores, tt_passes, vcp_flags = [], [], []
    for _, row in df.iterrows():
        tt_score, tt_pass = compute_trend_template(
            row.get("price"),
            row.get("ma_50"),
            row.get("ma_150"),
            row.get("ma_200"),
            row.get("ma_200_up"),
            row.get("high_52w"),
            row.get("low_52w"),
            row.get("rs_score"),
            history_len=row.get("history_len", 252),
        )
        tt_scores.append(tt_score)
        tt_passes.append(tt_pass)
        vcp_flags.append(
            compute_vcp_ready(
                tt_pass,
                row.get("atr_ratio"),
                row.get("vol_dry_ratio"),
                row.get("price"),
                row.get("high_52w"),
            )
        )
    df["tt_score"] = tt_scores
    df["tt_pass"] = tt_passes
    df["vcp_ready"] = vcp_flags
    return df


def build_rs_history_rows(df_res: pd.DataFrame, snapshot_date_str: str):
    """rs_history에는 정확한 기준일(date_ok == 1) 종목만 기록한다."""
    rows = []
    if df_res is None or df_res.empty or "date_ok" not in df_res.columns:
        return rows
    for _, r in df_res[df_res["date_ok"] == 1].iterrows():
        rs_val = r.get("rs_score")
        ind_val = r.get("industry_rs_score")
        rows.append(
            (
                r["symbol"],
                snapshot_date_str,
                int(rs_val) if pd.notna(rs_val) else None,
                int(ind_val) if pd.notna(ind_val) else None,
            )
        )
    return rows


REPO_RESULTS_OUT_COLS = [
    "symbol",
    "name",
    "price",
    "rs_score",
    "industry_rs_score",
    "smr_grade",
    "ad_grade",
    "adv_50",
    "industry",
    "price_date",
    "date_ok",
    "ma_50",
    "ma_150",
    "ma_200",
    "ma_200_up",
    "high_52w",
    "low_52w",
    "tt_score",
    "tt_pass",
    "atr_ratio",
    "vol_dry_ratio",
    "vcp_ready",
]


def calculate_technical_metrics():
    print("🚀 [1/4] 한국거래소 상장 종목 및 세부 섹터 정보 수집 중...")
    conn = sqlite3.connect(DB_NAME)

    try:
        df_krx = fdr.StockListing("KRX")
        df_krx.to_sql("krx_tickers_cache", conn, if_exists="replace", index=False)
        print("   ✅ KRX 종목 리스트 최신화 및 DB 저장 완료")
    except Exception as e:
        print(f"⚠️ KRX 서버 응답 차단/지연. 기존 DB 캐시를 사용합니다: {e}")
        try:
            df_krx = pd.read_sql("SELECT * FROM krx_tickers_cache", conn)
            print("   ✅ 기존 DB에서 종목 리스트 불러오기 성공")
        except Exception:
            print("🚨 기존 캐시 데이터가 없습니다. 연산을 종료합니다.")
            conn.close()
            return pd.DataFrame()

    t_col = "Code" if "Code" in df_krx.columns else "Symbol"
    n_col = "Name" if "Name" in df_krx.columns else "CodeName"

    # 후보 종목 수(시장 필터 기준) — 업종 매핑이 "충분"한지 판정하는 분모
    universe_mask = pd.Series(True, index=df_krx.index)
    if "Market" in df_krx.columns:
        universe_mask = df_krx["Market"].isin(["KOSPI", "KOSDAQ"])
    n_universe = int(universe_mask.sum()) or len(df_krx)
    min_valid = _min_valid_industry_count(n_universe)

    symbols_z = df_krx[t_col].astype(str).str.strip().str.zfill(6)
    # KIND 호출 전에 직전 DB의 업종 캐시를 읽어 둔다(repo_results는 아래에서 replace로 다시 쓰임)
    db_industry_cache = _load_db_industry_cache(conn)

    kind_sector = pd.Series(np.nan, index=df_krx.index, dtype=object)
    kind_error = None
    n_kind_valid = 0
    try:
        kind_url = "http://kind.krx.co.kr/corpgeneral/corpList.do?method=download"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        res = requests.get(kind_url, headers=headers, timeout=60)
        res.raise_for_status()
        df_kind = pd.read_html(io.StringIO(res.text), header=0)[0]
        df_kind["종목코드"] = df_kind["종목코드"].astype(str).str.zfill(6)
        sector_map = df_kind.set_index("종목코드")["업종"].to_dict()
        kind_sector = symbols_z.map(sector_map)
        n_kind_valid = int(_valid_industry_mask(kind_sector[universe_mask]).sum())
        # 차단/오류 페이지가 파싱돼 유효 매핑이 극소수인 경우도 실패로 취급한다
        if n_kind_valid < min_valid:
            raise RuntimeError(f"유효 업종 매핑 {n_kind_valid}종목 < 최소 기준 {min_valid}종목")
    except Exception as e:
        kind_error = e
        kind_sector = pd.Series(np.nan, index=df_krx.index, dtype=object)

    if kind_error is None:
        # KIND 정상 응답이 우선. 일부 누락 종목만 기존 DB의 유효 업종으로 보완한다.
        df_krx["Sector"] = kind_sector
        missing_mask = ~_valid_industry_mask(df_krx["Sector"])
        filled = 0
        if missing_mask.any() and db_industry_cache:
            cache_fill = symbols_z[missing_mask].map(db_industry_cache)
            filled = int(_valid_industry_mask(cache_fill).sum())
            if filled:
                df_krx.loc[missing_mask, "Sector"] = cache_fill
        print(f"   ✅ KIND 업종 매핑 완료: {n_kind_valid}종목")
        if filled:
            print(f"   ↳ KIND 누락 {filled}종목은 기존 DB 업종 캐시로 보완")
    else:
        # KIND 실패(403 등): '기타업종'으로 덮어쓰지 않고 기존 DB 업종 캐시로 폴백한다.
        if db_industry_cache:
            cache_sector = symbols_z.map(db_industry_cache)
        else:
            cache_sector = pd.Series(np.nan, index=df_krx.index, dtype=object)
        n_cache = int(_valid_industry_mask(cache_sector[universe_mask]).sum())
        if n_cache >= min_valid:
            df_krx["Sector"] = cache_sector
            print(
                f"⚠️ KIND 업종 매핑 실패 → 기존 DB 업종 캐시 {n_cache}종목 유지 (기타업종 덮어쓰기 방지)"
            )
        else:
            df_krx["Sector"] = DEFAULT_INDUSTRY_LABEL
            print(
                f"⚠️ KIND 업종 매핑 실패 ({kind_error}) → 기존 DB 업종 캐시 부족 "
                f"({n_cache}종목 < {min_valid}종목), 기본값 사용."
            )

    if "Market" in df_krx.columns:
        df_krx = df_krx[df_krx["Market"].isin(["KOSPI", "KOSDAQ"])].copy()

    df_krx[t_col] = df_krx[t_col].astype(str).str.strip().str.zfill(6)
    df_krx = df_krx[df_krx[t_col].str.match(r"^\d{6}$")].copy()
    df_krx = df_krx[df_krx.apply(lambda r: _is_common_stock(r.get(n_col, ""), r), axis=1)].copy()
    df_krx["Sector"] = df_krx["Sector"].fillna(DEFAULT_INDUSTRY_LABEL)

    print(f"총 {len(df_krx)}개 보통주 종목의 기술적 지표 연산을 시작합니다.")

    today = datetime.date.today()
    start_date = today - datetime.timedelta(days=480)
    results = []
    last_dates = []
    fail_count = 0  # 시세 수신 예외/폴백 실패
    skip_count = 0  # 데이터 부족(상장 240영업일 미만)·비정상 값 등 정상 스킵

    # 실행 단위 소스 일관성: 시작은 fdr, 초반 연속 실패 시 실행 전체를 네이버(fchart)로 전환한다.
    price_source = "fdr"
    fdr_consecutive_failures = 0
    fdr_failed_rows = []  # 폴백 전환 시 네이버로 다시 수집할 앞선 실패 종목들
    naver_session = requests.Session()
    naver_session.headers.update({"User-Agent": NAVER_USER_AGENT})

    def _history_to_row(ticker, name, sector, df_hist):
        """시세 DataFrame으로 종목 지표 행(dict)을 만든다. 240거래일 미만이면 None."""
        if df_hist is None or len(df_hist) < 240:
            return None

        df_hist = df_hist.sort_index()
        close = df_hist["Close"].astype(float)
        volume = df_hist["Volume"].astype(float)
        if close.isna().iloc[-1] or volume.tail(50).isna().all():
            return None

        high = df_hist["High"].astype(float) if "High" in df_hist.columns else close
        low = df_hist["Low"].astype(float) if "Low" in df_hist.columns else close
        current_price = float(close.iloc[-1])
        last_dt = pd.to_datetime(df_hist.index[-1]).date()

        ret_1m = (current_price / float(close.iloc[-20])) - 1.0
        ret_3m = (current_price / float(close.iloc[-60])) - 1.0
        ret_6m = (current_price / float(close.iloc[-120])) - 1.0
        ret_12m = (current_price / float(close.iloc[-240])) - 1.0
        weighted_momentum = (ret_1m * 0.35) + (ret_3m * 0.25) + (ret_6m * 0.20) + (ret_12m * 0.20)

        # 일별 거래대금 기준 50일 평균 (ADV50)
        daily_value = close * volume
        adv_50_val = float(daily_value.tail(50).mean())

        vol_avg50 = volume.rolling(50).mean()
        df_ad = pd.DataFrame({"Close": close, "Volume": volume, "AvgVol": vol_avg50}).tail(50).copy()
        df_ad["PrevClose"] = df_ad["Close"].shift(1)
        df_ad = df_ad.dropna()

        df_ad["ExcessVol"] = (df_ad["Volume"] - df_ad["AvgVol"]).clip(lower=0.0)
        accum_vol = df_ad.loc[df_ad["Close"] > df_ad["PrevClose"], "ExcessVol"].sum()
        dist_vol = df_ad.loc[df_ad["Close"] < df_ad["PrevClose"], "ExcessVol"].sum()
        ad_ratio = float(accum_vol / (accum_vol + dist_vol + 1e-5))

        # M10 + 미너비니 Trend Template + VCP 수축 지표
        ma_50 = float(close.tail(50).mean())
        ma_150 = float(close.tail(150).mean()) if len(close) >= 150 else np.nan
        ma_200 = float(close.tail(200).mean()) if len(close) >= 200 else np.nan
        ma_200_series = close.rolling(200).mean()
        ma_200_up = 0
        if len(close) >= 221:
            prev_ma_200 = ma_200_series.iloc[-22]
            if pd.notna(ma_200) and pd.notna(prev_ma_200):
                ma_200_up = int(float(ma_200) > float(prev_ma_200))
        high_52w = float(high.tail(252).max()) if len(high) >= 252 else np.nan
        low_52w = float(low.tail(252).min()) if len(low) >= 252 else np.nan
        atr_ratio = compute_atr_ratio(high, low, close)
        vol_dry_ratio = compute_volume_dry_ratio(volume)

        return {
            "symbol": ticker,
            "name": name,
            "price": current_price,
            "raw_momentum": weighted_momentum,
            "ad_ratio": ad_ratio,
            "adv_50": adv_50_val,
            "industry": sector,
            "last_date": last_dt,
            "price_date": last_dt.strftime("%Y-%m-%d"),
            "history_len": int(len(df_hist)),
            "ma_50": ma_50,
            "ma_150": ma_150,
            "ma_200": ma_200,
            "ma_200_up": ma_200_up,
            "high_52w": high_52w,
            "low_52w": low_52w,
            "atr_ratio": atr_ratio,
            "vol_dry_ratio": vol_dry_ratio,
        }

    def _collect(ticker, name, sector, df_hist):
        nonlocal fail_count, skip_count
        try:
            out_row = _history_to_row(ticker, name, sector, df_hist)
        except Exception:
            fail_count += 1
            return
        if out_row is None:
            skip_count += 1
            return
        results.append(out_row)
        last_dates.append(out_row["last_date"])

    for _, row in df_krx.iterrows():
        ticker = row[t_col]
        name = row[n_col]
        sector = row["Sector"]

        if price_source == "fdr":
            try:
                df_hist = fdr.DataReader(ticker, start=start_date, end=today)
            except Exception:
                df_hist = None

            if df_hist is None or len(df_hist) == 0:
                fdr_consecutive_failures += 1
                fdr_failed_rows.append((ticker, name, sector))
                # results가 아직 0건인 초반에 연속 5회 실패하면 18분을 버리지 않고 즉시 폴백 전환
                if not results and fdr_consecutive_failures >= FDR_CONSECUTIVE_FAIL_LIMIT:
                    print(
                        "⚠️ fdr(KRX) 시세 수신 차단 감지(연속 5종목 실패) → "
                        "네이버 금융(fchart) 폴백으로 전환합니다."
                    )
                    price_source = "naver"
                    # 전환 전에 실패했던 앞선 종목들도 네이버로 다시 수집해 누락 없이 반영
                    for prev_ticker, prev_name, prev_sector in fdr_failed_rows:
                        try:
                            prev_hist = fetch_naver_ohlcv(
                                prev_ticker,
                                start_date=start_date,
                                end_date=today,
                                session=naver_session,
                            )
                        except Exception:
                            fail_count += 1
                            continue
                        _collect(prev_ticker, prev_name, prev_sector, prev_hist)
                    fdr_failed_rows = []
                    fdr_consecutive_failures = 0
                continue
            # 이번 종목은 fdr에서 정상 수신 → 연속 실패 카운터 초기화
            fdr_consecutive_failures = 0
            fdr_failed_rows = []
        else:
            try:
                df_hist = fetch_naver_ohlcv(
                    ticker,
                    start_date=start_date,
                    end_date=today,
                    session=naver_session,
                )
            except Exception:
                fail_count += 1
                continue

        _collect(ticker, name, sector, df_hist)

    naver_session.close()
    source_label = "네이버(fchart) 폴백" if price_source == "naver" else "KRX/FDR"
    print(
        f"✅ [1/4] 시세 수집 완료 | 시세 소스: {source_label} | 수집 {len(results)}종목 | "
        f"실패 {fail_count}건 | 스킵 {skip_count}건"
    )

    if not results:
        print(
            f"🚨 연산 가능한 종목 데이터가 존재하지 않습니다. "
            f"(시세 소스: {source_label}, 실패 {fail_count}건, 스킵 {skip_count}건)"
        )
        conn.close()
        return pd.DataFrame()

    df_res = pd.DataFrame(results)

    # 공통 시장 기준일(최빈 최근 거래일)과의 차이 계산: 미래 날짜와 7일 초과 스테일 제외
    ref_date = pd.Series(last_dates).mode().iloc[0]
    ref_ts = pd.Timestamp(ref_date)
    last_ts = pd.to_datetime(df_res["last_date"])
    day_diff = (ref_ts - last_ts).dt.days
    fresh_window_mask = (day_diff >= 0) & (day_diff <= 7)
    stale_removed = int((~fresh_window_mask).sum())
    if stale_removed > 0:
        print(f"   ⚠️ 기준일({ref_date}) 미래/7일 초과 오래된 종목 {stale_removed}개 제외")
    df_res = df_res[fresh_window_mask].copy()

    if df_res.empty:
        print(
            f"🚨 기준일 필터 후 남은 종목이 없습니다. "
            f"(시세 소스: {source_label}, 수집 {len(results)}종목, 실패 {fail_count}건, 스킵 {skip_count}건)"
        )
        conn.close()
        return pd.DataFrame()

    snapshot_date_str = ref_ts.strftime("%Y-%m-%d")
    df_res = apply_cross_sectional_scores(df_res, snapshot_date_str)
    # 중간 단계에서는 실제 등급 산출 전이므로 가짜 'C' 대신 N/A로 기록
    df_res["smr_grade"] = "N/A"

    df_res[REPO_RESULTS_OUT_COLS].to_sql("repo_results", conn, if_exists="replace", index=False)

    rows_hist = build_rs_history_rows(df_res, snapshot_date_str)
    conn.executemany(
        "INSERT OR REPLACE INTO rs_history (symbol, date, rs_score, industry_rs_score) VALUES (?, ?, ?, ?)",
        rows_hist,
    )
    conn.commit()
    conn.close()

    print(
        f"✅ [2/4] 기술적 지표 저장 완료 ({snapshot_date_str}) | 시세 소스: {source_label} | "
        f"수집 {len(df_res)}종목 (date_ok={int(df_res['date_ok'].sum())}, 실패 {fail_count}건, 스킵 {skip_count}건)"
    )
    return df_res


def update_dart_financials(df_res: pd.DataFrame):
    print("🚀 [3/4] DART 재무 동기화 (청크 분할 적재) 시작...")

    api_key = (get_dart_api_key() or DART_API_KEY or "").strip()
    if not api_key:
        print("⚠️ DART_API_KEY 환경변수가 없어 재무·SMR 업데이트를 건너뜁니다.")
        return

    if df_res is None or df_res.empty:
        return

    dart = OpenDartReader(api_key)
    targets = df_res["symbol"].astype(str).str.zfill(6).tolist()

    conn = sqlite3.connect(DB_NAME)
    init_financials_table(conn)

    targets_to_update = [t for t in targets if needs_financial_update(conn, t) is not None]
    print(f"   📊 전체 {len(targets)}종목 중 업데이트 대상: {len(targets_to_update)}개")

    # 고정 앞 100개 대신 마지막 수집이 오래된 순(NULL/미수집 우선)으로 100종목씩 순환
    targets_to_update = select_rotation_targets(conn, targets_to_update, limit=100)
    print(f"   🎯 오늘 수집 대상(오래된 순 순환): {len(targets_to_update)}종목")

    updated, skipped, failed = 0, 0, 0
    meta_ok = []
    for i, ticker in enumerate(targets_to_update):
        try:
            result = sync_symbol_financials(conn, dart, ticker)
            if result == "updated":
                updated += 1
                meta_ok.append(ticker)
                if updated % 20 == 0:
                    conn.commit()
            elif result == "skip":
                skipped += 1
                meta_ok.append(ticker)
            else:
                failed += 1
        except Exception:
            failed += 1

        if (i + 1) % 50 == 0:
            conn.commit()
            print(f"   ... 진행률: {i+1}/{len(targets_to_update)} (갱신 {updated}, 실패 {failed})")

    conn.commit()

    # 성공/스킵 종목만 마지막 수집 시각을 갱신한다(실패 종목은 다음 실행에서 먼저 재시도).
    for ticker in meta_ok:
        try:
            update_fetch_meta(conn, ticker)
        except Exception:
            pass

    conn.commit()
    conn.close()
    print(
        f"✅ [3/4] DART 완료: 대상 {len(targets_to_update)}종목 | "
        f"갱신 {updated}, 스킵 {skipped}, 실패 {failed}"
    )


def apply_smr_grades(df_res: pd.DataFrame) -> pd.DataFrame:
    print("🚀 [4/4] SMR 등급 산출 (전 종목 비교) 중...")
    if df_res is None or df_res.empty:
        return df_res

    conn = sqlite3.connect(DB_NAME)
    symbols = df_res["symbol"].astype(str).str.zfill(6).tolist()

    metrics = collect_smr_metrics_for_universe(conn, symbols)
    grades = assign_smr_grades(metrics, all_symbols=symbols)

    df_res = df_res.copy()
    df_res["symbol"] = df_res["symbol"].astype(str).str.zfill(6)
    df_res["smr_grade"] = df_res["symbol"].map(grades).fillna("N/A")

    conn.execute("DELETE FROM repo_results")
    df_res[REPO_RESULTS_OUT_COLS].to_sql("repo_results", conn, if_exists="append", index=False)

    conn.commit()
    conn.close()

    dist = df_res["smr_grade"].value_counts().to_dict()
    print(f"✅ [4/4] SMR 반영: 비교 가능 {len(metrics)}/{len(symbols)}종목 | 분포 {dist}")
    return df_res


def cleanup_old_history_and_vacuum(keep_days: int = 180):
    """🧹 DB 100MB 벽 방지: rs_history 보관기간(180일) 초과 이력 삭제 + VACUUM."""
    print(f"🧹 [DB 정리] rs_history {keep_days}일 초과 이력 삭제 및 VACUUM 시작...")
    size_before = os.path.getsize(DB_NAME) if os.path.exists(DB_NAME) else 0

    conn = sqlite3.connect(DB_NAME)
    try:
        cur = conn.execute(
            "DELETE FROM rs_history WHERE date < date('now', ?)",
            (f"-{int(keep_days)} days",),
        )
        deleted = cur.rowcount
        remaining, first_date, latest_date = conn.execute(
            "SELECT COUNT(*), MIN(date), MAX(date) FROM rs_history"
        ).fetchone()
        conn.commit()
    finally:
        conn.close()

    # VACUUM은 트랜잭션 밖에서 실행해야 하므로 별도 연결(autocommit)로 수행
    conn = sqlite3.connect(DB_NAME, isolation_level=None)
    try:
        conn.execute("VACUUM")
    finally:
        conn.close()

    size_after = os.path.getsize(DB_NAME) if os.path.exists(DB_NAME) else 0
    print(
        f"🧹 [DB 정리] rs_history {keep_days}일 초과 {deleted}건 삭제 | "
        f"남은 이력 {remaining}건 ({first_date} ~ {latest_date}) | "
        f"VACUUM 완료: {size_before / 1024 / 1024:.2f}MB → {size_after / 1024 / 1024:.2f}MB"
    )


def check_db_size_guard():
    """커밋·푸시 직전 DB 크기 검사: 75MB 초과 시 경고 로그, 90MB 초과 시 exit(1)로 중단.

    워크플로(.github/workflows/schedule.yml)에도 같은 기준의 크기 검사 단계가 있다
    (단, GitHub App의 workflows 권한이 없으면 워크플로 파일은 수정할 수 없다).
    이 함수는 워크플로 단계가 없는 환경에서도 같은 보호를 유지하기 위한 안전장치다.
    """
    size_bytes = os.path.getsize(DB_NAME) if os.path.exists(DB_NAME) else 0
    size_mb = size_bytes / 1024 / 1024
    print(f"📦 DB 파일 크기 검사: {DB_NAME} {size_mb:.2f}MB")
    if size_bytes > DB_SIZE_STOP_BYTES:
        print(
            f"🚨 DB 파일 크기가 90MB를 초과했습니다 ({size_mb:.2f}MB > 90MB). "
            "GitHub의 100MB 파일 제한으로 푸시가 거부되기 전에 중단합니다(exit 1). "
            "rs_history 보존기간/VACUUM 상태를 확인하세요."
        )
        sys.exit(1)
    if size_bytes > DB_SIZE_WARN_BYTES:
        print(
            f"⚠️ DB 파일 크기가 75MB를 초과했습니다 ({size_mb:.2f}MB > 75MB). "
            "100MB 제한에 가까워지고 있습니다."
        )


def main():
    init_database()
    calculate_market_distribution_days()
    df_metrics = calculate_technical_metrics()

    # 🚨 조용한 실패 가드: KRX/KIND/시세 차단 등으로 결과가 비거나 비정상적으로 적으면
    #    성공(exit 0)으로 끝나지 않도록 실패 종료시켜 GitHub Actions가 실패 알림을 보내게 한다.
    collected = 0 if df_metrics is None else len(df_metrics)
    if df_metrics is None or df_metrics.empty or collected < MIN_EXPECTED_STOCKS:
        print(
            f"🚨 수집 종목이 비정상적으로 적습니다 ({collected}종목 < 최소 기준 {MIN_EXPECTED_STOCKS}종목, "
            "정상 약 2,400여 종목). KRX/시세 데이터 수신 차단 여부를 확인하세요. "
            "기존 DB를 푸시하지 않도록 실패(exit 1)로 종료합니다."
        )
        sys.exit(1)

    update_dart_financials(df_metrics)
    apply_smr_grades(df_metrics)
    cleanup_old_history_and_vacuum(keep_days=180)
    check_db_size_guard()


if __name__ == "__main__":
    main()
