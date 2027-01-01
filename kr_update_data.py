# -*- coding: utf-8 -*-
import datetime
import io
import os
import re
import sqlite3
import sys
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
            industry TEXT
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


def _compute_industry_rs_scores(df_res: pd.DataFrame, min_stocks: int = 5) -> pd.Series:
    """업종 단위로 평균 RS를 계산한 뒤 1~99 점수로 변환해 종목에 매핑."""
    stats = (
        df_res.groupby("industry", dropna=False)
        .agg(
            mean_rs=("rs_score", "mean"),
            stock_count=("symbol", "count"),
        )
    )
    valid = stats[stats["stock_count"] >= min_stocks].copy()
    if valid.empty:
        valid = stats.copy()

    # 동률 평균 순위 기반 1~99 스케일링
    ranks = valid["mean_rs"].rank(pct=True, method="average")
    scores = (ranks * 98).round().astype(int).clip(1, 99)
    score_map = scores.to_dict()

    # 소수 종목 업종은 전체 중앙값(50) 또는 인접 평균으로 보완
    fallback_score = int(scores.median()) if len(scores) > 0 else 50
    mapped = df_res["industry"].map(lambda ind: score_map.get(ind, fallback_score))
    return mapped.astype(int)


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

    try:
        kind_url = "http://kind.krx.co.kr/corpgeneral/corpList.do?method=download"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        res = requests.get(kind_url, headers=headers, timeout=60)
        res.raise_for_status()
        df_kind = pd.read_html(io.StringIO(res.text), header=0)[0]
        df_kind["종목코드"] = df_kind["종목코드"].astype(str).str.zfill(6)
        sector_map = df_kind.set_index("종목코드")["업종"].to_dict()
        df_krx["Sector"] = df_krx[t_col].astype(str).str.zfill(6).map(sector_map)
        print(f"   ✅ KIND 업종 매핑 완료 (유효: {df_krx['Sector'].notna().sum()}개)")
    except Exception as e:
        print(f"⚠️ KIND 업종 정보 매핑 실패 ({e}), 기본값 사용.")
        df_krx["Sector"] = "기타업종"

    if "Market" in df_krx.columns:
        df_krx = df_krx[df_krx["Market"].isin(["KOSPI", "KOSDAQ"])].copy()

    df_krx[t_col] = df_krx[t_col].astype(str).str.strip().str.zfill(6)
    df_krx = df_krx[df_krx[t_col].str.match(r"^\d{6}$")].copy()
    df_krx = df_krx[df_krx.apply(lambda r: _is_common_stock(r.get(n_col, ""), r), axis=1)].copy()
    df_krx["Sector"] = df_krx["Sector"].fillna("기타업종")

    print(f"총 {len(df_krx)}개 보통주 종목의 기술적 지표 연산을 시작합니다.")

    today = datetime.date.today()
    start_date = today - datetime.timedelta(days=480)
    results = []
    last_dates = []
    fail_count = 0

    for _, row in df_krx.iterrows():
        ticker = row[t_col]
        name = row[n_col]
        sector = row["Sector"]

        try:
            df_hist = fdr.DataReader(ticker, start=start_date, end=today)
            if df_hist is None or len(df_hist) < 240:
                continue

            df_hist = df_hist.sort_index()
            close = df_hist["Close"].astype(float)
            volume = df_hist["Volume"].astype(float)
            if close.isna().iloc[-1] or volume.tail(50).isna().all():
                continue

            current_price = float(close.iloc[-1])
            last_dt = pd.to_datetime(df_hist.index[-1]).date()
            last_dates.append(last_dt)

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

            results.append(
                {
                    "symbol": ticker,
                    "name": name,
                    "price": current_price,
                    "raw_momentum": weighted_momentum,
                    "ad_ratio": ad_ratio,
                    "adv_50": adv_50_val,
                    "industry": sector,
                    "last_date": last_dt,
                }
            )
        except Exception:
            fail_count += 1
            continue

    if not results:
        print("🚨 연산 가능한 종목 데이터가 존재하지 않습니다.")
        conn.close()
        return pd.DataFrame()

    df_res = pd.DataFrame(results)

    # 공통 시장 기준일(최빈 최근 거래일)에서 7일 이상 뒤처진 종목 제외
    ref_date = pd.Series(last_dates).mode().iloc[0]
    ref_ts = pd.Timestamp(ref_date)
    last_ts = pd.to_datetime(df_res["last_date"])
    stale_mask = (ref_ts - last_ts).dt.days <= 7
    stale_removed = int((~stale_mask).sum())
    if stale_removed > 0:
        print(f"   ⚠️ 기준일({ref_date}) 불일치/오래된 종목 {stale_removed}개 제외")
    df_res = df_res[stale_mask].copy()

    if df_res.empty:
        conn.close()
        return pd.DataFrame()

    snapshot_date_str = ref_ts.strftime("%Y-%m-%d")

    df_res["rs_score"] = (
        pd.qcut(df_res["raw_momentum"].rank(method="average"), q=99, labels=False, duplicates="drop")
    )
    # duplicates="drop" 방어: 1~99 범위로 정규화
    pct_rs = df_res["raw_momentum"].rank(pct=True, method="average")
    df_res["rs_score"] = (pct_rs * 98).round().astype(int).clip(1, 99)

    ad_labels = ["E", "D", "C", "B", "A"]
    pct_ad = df_res["ad_ratio"].rank(pct=True, method="average")
    ad_idx = (pct_ad * 4.9999).astype(int).clip(0, 4)
    df_res["ad_grade"] = ad_idx.map(lambda i: ad_labels[i])

    df_res["industry_rs_score"] = _compute_industry_rs_scores(df_res, min_stocks=5)
    df_res["smr_grade"] = "C"

    out_cols = [
        "symbol",
        "name",
        "price",
        "rs_score",
        "industry_rs_score",
        "smr_grade",
        "ad_grade",
        "adv_50",
        "industry",
    ]
    df_res[out_cols].to_sql("repo_results", conn, if_exists="replace", index=False)

    rows_hist = [
        (r["symbol"], snapshot_date_str, int(r["rs_score"]), int(r["industry_rs_score"]))
        for _, r in df_res.iterrows()
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO rs_history (symbol, date, rs_score, industry_rs_score) VALUES (?, ?, ?, ?)",
        rows_hist,
    )
    conn.commit()
    conn.close()

    print(
        f"✅ [2/4] 기술적 지표 저장 완료 ({snapshot_date_str}): "
        f"{len(df_res)}종목 (스킵/오류 {fail_count}건)"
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

    targets_to_update = targets_to_update[:100]
    print(f"   🎯 오늘 수집 대상: {len(targets_to_update)}종목")

    updated, skipped, failed = 0, 0, 0
    for i, ticker in enumerate(targets_to_update):
        try:
            result = sync_symbol_financials(conn, dart, ticker)
            if result == "updated":
                updated += 1
                if updated % 20 == 0:
                    conn.commit()
            elif result == "skip":
                skipped += 1
            else:
                failed += 1
        except Exception:
            failed += 1

        if (i + 1) % 50 == 0:
            conn.commit()
            print(f"   ... 진행률: {i+1}/{len(targets_to_update)} (갱신 {updated}, 실패 {failed})")

    conn.commit()

    for ticker in targets_to_update:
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
    df_res["smr_grade"] = df_res["symbol"].map(grades).fillna("E")

    out_cols = [
        "symbol",
        "name",
        "price",
        "rs_score",
        "industry_rs_score",
        "smr_grade",
        "ad_grade",
        "adv_50",
        "industry",
    ]
    conn.execute("DELETE FROM repo_results")
    df_res[out_cols].to_sql("repo_results", conn, if_exists="append", index=False)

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
