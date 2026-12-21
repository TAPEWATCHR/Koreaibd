# -*- coding: utf-8 -*-
import datetime
import io
import os
import re
import sqlite3
import requests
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


if __name__ == "__main__":
    init_database()
    df_metrics = calculate_technical_metrics()
    update_dart_financials(df_metrics)
    apply_smr_grades(df_metrics)
