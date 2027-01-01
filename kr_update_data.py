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


def calculate_market_distribution_days():
    """📈 [시장 수급 분석] 야후 파이낸스를 통한 코스닥 지수 매집일/분산일 계산 후 DB 저장"""
    print(" 🚀 [0/4] 시장 지수(코스닥) 매집일/분산일 수급 분석 중...")
    try:
        df_idx = yf.download('^KQ11', period="1y", interval="1d", progress=False)
        if df_idx is None or df_idx.empty:
            df_idx = yf.download('KSQ', period="1y", interval="1d", progress=False)

        if df_idx is None or df_idx.empty:
            print(" ⚠️ 코스닥 지수(^KQ11/KSQ) 데이터를 받지 못했습니다. 기존 market_index_daily DB를 그대로 보존합니다.")
            return

        if isinstance(df_idx.columns, pd.MultiIndex):
            df_idx.columns = df_idx.columns.get_level_values(0)

        df_idx = df_idx.reset_index()
        date_col = "Date" if "Date" in df_idx.columns else df_idx.columns[0]
        df_idx = df_idx.rename(columns={date_col: "Date"})
        if "Close" not in df_idx.columns or "Volume" not in df_idx.columns:
            print(f" ⚠️ 코스닥 지수 응답에 Close/Volume 컬럼이 없습니다 ({list(df_idx.columns)}). 기존 market_index_daily DB를 그대로 보존합니다.")
            return

        # .dt accessor 오류(datetimelike 아님) 방지: 날짜/수치 컬럼을 명시적으로 변환
        df_idx["Date"] = pd.to_datetime(df_idx["Date"], errors="coerce")
        df_idx["Close"] = pd.to_numeric(df_idx["Close"], errors="coerce")
        df_idx["Volume"] = pd.to_numeric(df_idx["Volume"], errors="coerce")
        df_idx = df_idx.dropna(subset=["Date", "Close", "Volume"]).reset_index(drop=True)

        if df_idx.empty:
            print(" ⚠️ 코스닥 지수 데이터가 비어 있어 계산을 건너뜁니다. 기존 market_index_daily DB를 그대로 보존합니다.")
            return

        df_idx['PrevClose'] = df_idx['Close'].shift(1)
        df_idx['PrevVolume'] = df_idx['Volume'].shift(1)
        df_idx['PctChange'] = df_idx['Close'].pct_change() * 100

        # 1. 매집일 조건: 지수 상승(> 0) AND 거래량 증가
        df_idx['IsAccumulation'] = ((df_idx['Close'] > df_idx['PrevClose']) & (df_idx['Volume'] > df_idx['PrevVolume'])).astype(int)

        # 2. 분산일 조건: 지수 하락률 0.2% 이상 AND 거래량 증가
        df_idx['IsDistribution'] = ((df_idx['PctChange'] <= -0.2) & (df_idx['Volume'] > df_idx['PrevVolume'])).astype(int)

        conn = sqlite3.connect(DB_NAME)
        try:
            df_idx.to_sql('market_index_daily', conn, if_exists='replace', index=False)
            conn.commit()
        finally:
            conn.close()
        print(
            f"    ✅ 시장 지수 매집일/분산일 DB 저장 완료 "
            f"({len(df_idx)}거래일, 최신 {df_idx['Date'].iloc[-1].date()})"
        )
    except Exception as e:
        print(f" ⚠️ 시장 수급 계산 중 오류 발생: {e} (기존 market_index_daily DB는 보존됩니다)")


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


if __name__ == "__main__":
    main()
