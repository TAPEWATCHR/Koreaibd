# -*- coding: utf-8 -*-
import datetime
import sqlite3
import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 테스트 환경에는 외부 데이터 라이브러리가 없을 수 있으므로 import 전에 최소 스텁을 둔다.
if "OpenDartReader" not in sys.modules:
    odr = types.ModuleType("OpenDartReader")
    odr.OpenDartReader = lambda *a, **k: None
    sys.modules["OpenDartReader"] = odr
if "yfinance" not in sys.modules:
    yfs = types.ModuleType("yfinance")
    yfs.download = lambda *a, **k: None
    sys.modules["yfinance"] = yfs
if "FinanceDataReader" not in sys.modules:
    fdr = types.ModuleType("FinanceDataReader")
    fdr.StockListing = lambda *a, **k: pd.DataFrame()
    fdr.DataReader = lambda *a, **k: pd.DataFrame()
    sys.modules["FinanceDataReader"] = fdr

import kr_financials as kf  # noqa: E402
import kr_update_data as ru  # noqa: E402
import market_rules as mr  # noqa: E402


def fin_row(symbol, ptype, year, quarter, revenue=100, op=10, ni=8, eps=800, equity=1000, name=None):
    return {
        "symbol": symbol,
        "period_type": ptype,
        "period_year": year,
        "period_quarter": quarter,
        "period_name": name or (f"{year} 연간" if ptype == "ANNUAL" else f"{year} {quarter}Q"),
        "revenue": revenue,
        "operating_income": op,
        "net_income": ni,
        "eps": eps,
        "equity": equity,
    }


def make_conn():
    conn = sqlite3.connect(":memory:")
    kf.init_financials_table(conn)
    return conn


# ---------------- H1 ----------------
def test_h1_latest_quarter_uses_actual_row_not_independent_max():
    conn = make_conn()
    kf.save_financial_rows(
        conn,
        [
            fin_row("X", "QUARTER", 2025, 3),
            fin_row("X", "QUARTER", 2026, 1),
        ],
    )
    st = kf.get_symbol_financial_status(conn, "X")
    assert st["count"] == 2
    # 기존 MAX(year)=2026, MAX(quarter)=3 -> (2026, 3) 유령분기가 나오던 버그
    assert (st["latest_year"], st["latest_quarter"]) == (2026, 1)
    conn.close()


# ---------------- H2 ----------------
def test_h2_derive_q4_and_upsert():
    conn = make_conn()
    rows = [
        fin_row("Y", "ANNUAL", 2025, 4, revenue=400, op=40, ni=30, eps=3000, equity=1200),
        fin_row("Y", "QUARTER", 2025, 1, revenue=100, op=10, ni=8, eps=800, equity=1100),
        fin_row("Y", "QUARTER", 2025, 2, revenue=100, op=10, ni=8, eps=800, equity=1150),
        fin_row("Y", "QUARTER", 2025, 3, revenue=100, op=10, ni=8, eps=800, equity=1180),
    ]
    kf.save_financial_rows(conn, rows)
    row = conn.execute(
        "SELECT period_name, revenue, operating_income, net_income, eps, equity "
        "FROM dart_financials WHERE symbol='Y' AND period_type='QUARTER' AND period_year=2025 AND period_quarter=4"
    ).fetchone()
    assert row is not None
    assert row[0] == "2025 4Q"
    assert row[1:] == pytest.approx((100.0, 10.0, 6.0, 600.0, 1200.0))
    q_count = conn.execute(
        "SELECT COUNT(*) FROM dart_financials WHERE symbol='Y' AND period_type='QUARTER'"
    ).fetchone()[0]
    assert q_count == 4

    # 재실행해도 PK UPSERT로 중복이 생기지 않고 값이 갱신된다
    kf.save_financial_rows(
        conn, [fin_row("Y", "ANNUAL", 2025, 4, revenue=420, op=40, ni=30, eps=3000, equity=1200)]
    )
    q_count2 = conn.execute(
        "SELECT COUNT(*) FROM dart_financials WHERE symbol='Y' AND period_type='QUARTER'"
    ).fetchone()[0]
    assert q_count2 == 4
    new_rev = conn.execute(
        "SELECT revenue FROM dart_financials WHERE symbol='Y' AND period_type='QUARTER' AND period_year=2025 AND period_quarter=4"
    ).fetchone()[0]
    assert new_rev == pytest.approx(120.0)
    conn.close()


def test_h2_no_q4_without_all_three_quarters():
    conn = make_conn()
    kf.save_financial_rows(
        conn,
        [
            fin_row("Z", "ANNUAL", 2025, 4, revenue=400),
            fin_row("Z", "QUARTER", 2025, 1),
            fin_row("Z", "QUARTER", 2025, 3),
        ],
    )
    cnt = conn.execute(
        "SELECT COUNT(*) FROM dart_financials WHERE symbol='Z' AND period_type='QUARTER' AND period_quarter=4"
    ).fetchone()[0]
    assert cnt == 0
    conn.close()


def test_h2_rotation_oldest_first_null_priority():
    conn = make_conn()
    meta = [
        ("A", "2026-12-01T09:00:00"),
        ("B", None),
        ("C", "2026-11-01T09:00:00"),
        ("D", "2026-10-01T09:00:00"),
    ]
    conn.executemany(
        "INSERT INTO financial_fetch_meta (symbol, last_fetched_at) VALUES (?, ?)", meta
    )
    order = kf.sort_targets_by_oldest_fetch(conn, ["A", "C", "E", "B", "D"])
    # 미수집(E, B) -> 가장 오래된 D -> C -> A
    assert order == ["B", "E", "D", "C", "A"]
    conn.close()


def test_h2_expected_quarter_consistency_and_needs_update():
    for d in [
        datetime.date(2027, 1, 15),
        datetime.date(2027, 3, 1),
        datetime.date(2027, 5, 1),
        datetime.date(2027, 6, 15),
        datetime.date(2027, 9, 1),
        datetime.date(2027, 12, 31),
    ]:
        y, q = kf.expected_latest_quarter(d)
        assert q in (1, 2, 3, 4)
        assert (y, q) <= (d.year, (d.month - 1) // 3 + 1)

    conn = make_conn()
    # 2024Q4 ~ 2026Q3 = 12개 분기
    rows = []
    yq = [(2024, 4), (2025, 1), (2025, 2), (2025, 3), (2025, 4),
          (2026, 1), (2026, 2), (2026, 3)]
    # 12개가 되도록 2023Q3 ~ 2026Q3 로 구성
    rows = [fin_row("W", "QUARTER", y, q) for y in (2023, 2024, 2025, 2026) for q in (1, 2, 3)]
    kf.save_financial_rows(conn, rows)  # 2023~2026 Q1~Q3 = 12개
    assert kf.get_symbol_financial_status(conn, "W")["count"] == 12
    # 2027-01 기대분기는 2026Q4. 저장된 최신은 2026Q3 -> incremental
    assert kf.needs_financial_update(conn, "W", today=datetime.date(2027, 1, 15)) == "incremental"
    # Q4 파생 저장 시 최신이 2026Q4가 되어 skip
    conn.execute(
        "INSERT OR REPLACE INTO dart_financials VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("W", "QUARTER", 2026, 4, "2026 4Q", 100, 10, 8, 800, 1000),
    )
    assert kf.needs_financial_update(conn, "W", today=datetime.date(2027, 1, 15)) is None
    conn.close()


# ---------------- M1 ----------------
def test_m1_percentile_mapping_reaches_99():
    pct = pd.Series([0.0, 0.25, 0.5, 0.75, 1.0])
    scores = ru._pct_to_1_99(pct)
    assert scores.max() == 99
    assert scores.min() == 1
    assert scores.iloc[2] == 50
    assert scores.is_monotonic_increasing
    assert ru._pct_to_1_99(pd.Series([1.0])).iloc[0] == 99


# ---------------- M2 ----------------
def test_m2_small_industry_is_nan_not_fake_median():
    rows = []
    for i in range(5):
        rows.append({"symbol": f"B{i}", "industry": "Big", "rs_score": 10 + i * 10, "date_ok": 1})
    for i in range(2):
        rows.append({"symbol": f"S{i}", "industry": "Small", "rs_score": 90 + i, "date_ok": 1})
    df = pd.DataFrame(rows)
    scores = ru._compute_industry_rs_scores(df, min_stocks=5)
    assert scores.loc[df["industry"] == "Big"].notna().all()
    assert scores.loc[df["industry"] == "Small"].isna().all()
    assert not (scores.fillna(-1) == 49).any()

    # 모든 업종이 소표본이면 valid.empty 우회 없이 전부 NaN
    df2 = pd.DataFrame(
        [
            {"symbol": "s1", "industry": "Tiny1", "rs_score": 50, "date_ok": 1},
            {"symbol": "s2", "industry": "Tiny2", "rs_score": 60, "date_ok": 1},
        ]
    )
    assert ru._compute_industry_rs_scores(df2, min_stocks=5).isna().all()

    # date_ok=0 은 업종 종목 수에서 제외 (신선 4 + 스테일 1 -> 5 미만 -> NaN)
    df3 = pd.DataFrame(
        [{"symbol": f"f{i}", "industry": "Mix", "rs_score": 50 + i, "date_ok": 1} for i in range(4)]
        + [{"symbol": "old", "industry": "Mix", "rs_score": 90, "date_ok": 0}]
    )
    assert ru._compute_industry_rs_scores(df3, min_stocks=5).isna().all()


# ---------------- M4 / M5 ----------------
def _smr_df(rows):
    return pd.DataFrame(
        [
            {
                "symbol": "T",
                "period_type": "QUARTER",
                "period_year": y,
                "period_quarter": q,
                "period_name": f"{y} {q}Q",
                "revenue": rev,
                "operating_income": op,
                "net_income": ni,
                "eps": eps,
                "equity": eq,
            }
            for (y, q, rev, op, ni, eps, eq) in rows
        ]
    )


def test_m4_ttm_roe_uses_four_quarter_sum_over_avg_equity():
    rows = []
    for y in (2024, 2025):
        for q in (1, 2, 3, 4):
            rows.append((y, q, 100.0, 10.0, 25.0, 250.0, 800.0 if (y, q) == (2024, 4) else 1000.0))
    # 최신 = 2025Q4: rev 100/100=0%, op 10/10=0%, TTM NI=100, avg eq=(1000+800)/2=900 -> ROE 11.11%
    # Track A: op growth 0(no score), rev growth0(no score), ROE>10% -> +20
    df = _smr_df(rows)
    m = kf.smr_metrics_from_quarterly(df)
    assert m is not None
    assert m["roe_ttm"] == pytest.approx(100.0 / 900.0)
    assert "roe_growth" not in m
    # 기존 분기 NI/자본 = 25/1000 = 2.5% 였다면 +20이 없어 composite가 20 낮았음
    assert m["composite"] >= 20.0

    # 4개 분기가 연속되지 않으면(중간 결측) TTM ROE는 NaN
    rows2 = [
        (2023, 3, 100.0, 10.0, 25.0, 250.0, 900.0),
        (2024, 1, 100.0, 10.0, 25.0, 250.0, 1000.0),
        (2024, 2, 100.0, 10.0, 25.0, 250.0, 1000.0),
        (2024, 4, 100.0, 10.0, 25.0, 250.0, 1000.0),
        (2025, 1, 100.0, 10.0, 25.0, 250.0, 1000.0),
    ]
    m2 = kf.smr_metrics_from_quarterly(_smr_df(rows2))
    assert m2 is not None
    assert pd.isna(m2["roe_ttm"])


def test_m5_previous_quarter_lookup_explicit():
    # 최신 2025Q1, 전년동기 2024Q1. 2024Q4가 없고 iloc[-2]는 2024Q3(영업익 10)이 되는 구조.
    base_rows = [
        (2023, 1, 100.0, 10.0, 5.0, 50.0, 1000.0),
        (2024, 1, 100.0, 40.0, 5.0, 50.0, 1000.0),
        (2024, 2, 100.0, 10.0, 5.0, 50.0, 1000.0),
        (2024, 3, 100.0, 10.0, 5.0, 50.0, 1000.0),
        (2025, 1, 100.0, 50.0, 5.0, 50.0, 1000.0),
    ]
    m_missing = kf.smr_metrics_from_quarterly(_smr_df(base_rows))
    assert m_missing is not None
    # 직전 분기(2024Q4)가 없으므로 가속도 보너스(60)는 받지 않는다.
    assert m_missing["composite"] < 60.0

    with_q4 = base_rows + [(2024, 4, 100.0, 10.0, 5.0, 50.0, 1000.0)]
    m_with = kf.smr_metrics_from_quarterly(_smr_df(with_q4))
    assert m_with is not None
    assert m_with["composite"] >= 60.0
    assert m_with["composite"] > m_missing["composite"] + 5.0


# ---------------- M8 / date_ok / M10 / TT / VCP helpers ----------------
def _score_rows():
    rows = []
    for i in range(5):
        rows.append(
            {
                "symbol": f"F{i}",
                "name": f"Fresh{i}",
                "price": 100.0 - i,
                "raw_momentum": 0.5 - i * 0.1,
                "ad_ratio": 0.9 - i * 0.1,
                "adv_50": 1e9,
                "industry": "Big",
                "price_date": "2026-12-30",
                "history_len": 300,
                "ma_50": 90.0,
                "ma_150": 85.0,
                "ma_200": 80.0,
                "ma_200_up": 1,
                "high_52w": 110.0,
                "low_52w": 60.0,
                "atr_ratio": 0.8,
                "vol_dry_ratio": 0.7,
            }
        )
    rows.append(
        {
            **rows[0],
            "symbol": "STALE",
            "name": "Stale",
            "price_date": "2026-12-29",
            "raw_momentum": 9.9,
            "ad_ratio": 0.99,
        }
    )
    rows.append(
        {
            **rows[0],
            "symbol": "FUTURE",
            "name": "Future",
            "price_date": "2027-01-02",
            "raw_momentum": 9.9,
            "ad_ratio": 0.99,
        }
    )
    return pd.DataFrame(rows)


def test_m8_date_ok_only_fresh_included_in_percentiles_and_history():
    df = ru.apply_cross_sectional_scores(_score_rows(), "2026-12-30")
    stale = df.set_index("symbol")
    assert stale.loc["F0", "date_ok"] == 1
    assert stale.loc["STALE", "date_ok"] == 0
    assert stale.loc["FUTURE", "date_ok"] == 0
    assert pd.isna(stale.loc["STALE", "rs_score"])
    assert pd.isna(stale.loc["FUTURE", "rs_score"])
    assert stale.loc["STALE", "ad_grade"] == "N/A"
    assert stale.loc["F0", "rs_score"] == 99
    assert stale["rs_score"].dropna().between(1, 99).all()
    assert pd.isna(stale.loc["STALE", "industry_rs_score"])
    assert stale.loc["F0", "industry_rs_score"] == 99

    hist = ru.build_rs_history_rows(df, "2026-12-30")
    hist_symbols = {r[0] for r in hist}
    assert hist_symbols == {"F0", "F1", "F2", "F3", "F4"}
    assert all(r[1] == "2026-12-30" for r in hist)
    assert all(isinstance(r[2], int) for r in hist)


def test_m10_and_trend_template_vcp_boundaries():
    # ma_50 / high_52w / low_52w 및 TT 7조건 경계
    score, passed = ru.compute_trend_template(
        close=100.0, ma_50=95.0, ma_150=90.0, ma_200=85.0, ma_200_up=1,
        high_52w=120.0, low_52w=70.0, rs_score=70.0, history_len=252,
    )
    assert (score, passed) == (7, 1)
    # 경계값: close = low*1.30 = 91 / high*0.75 = 90
    s_exact, _ = ru.compute_trend_template(
        close=91.0, ma_50=85.0, ma_150=80.0, ma_200=75.0, ma_200_up=1,
        high_52w=120.0, low_52w=70.0, rs_score=80.0, history_len=252,
    )
    assert s_exact == 7
    s_below, _ = ru.compute_trend_template(
        close=90.99, ma_50=85.0, ma_150=80.0, ma_200=75.0, ma_200_up=1,
        high_52w=120.0, low_52w=70.0, rs_score=80.0, history_len=252,
    )
    assert s_below == 6
    # RS 69는 7조건이어도 tt_pass=0, 70이면 통과
    assert ru.compute_trend_template(100, 95, 90, 85, 1, 120, 70, 69.0, 252) == (7, 0)
    assert ru.compute_trend_template(100, 95, 90, 85, 1, 120, 70, 70.0, 252) == (7, 1)
    # 상장 252일 미만/결측은 안전하게 0
    assert ru.compute_trend_template(100, 95, 90, 85, 1, 120, 70, 90, 251) == (0, 0)
    assert ru.compute_trend_template(100, 95, np.nan, 85, 1, 120, 70, 90, 300) == (0, 0)
    # ma200_up=0 -> 6조건
    assert ru.compute_trend_template(100, 95, 90, 85, 0, 120, 70, 90, 252) == (6, 0)

    # VCP 경계: atr<=0.85, vol<=0.85, close>=high*0.80
    assert ru.compute_vcp_ready(1, 0.85, 0.85, 80.0, 100.0) == 1
    assert ru.compute_vcp_ready(1, 0.851, 0.85, 80.0, 100.0) == 0
    assert ru.compute_vcp_ready(1, 0.85, 0.851, 80.0, 100.0) == 0
    assert ru.compute_vcp_ready(1, 0.85, 0.85, 79.99, 100.0) == 0
    assert ru.compute_vcp_ready(0, 0.5, 0.5, 100.0, 100.0) == 0
    assert ru.compute_vcp_ready(1, np.nan, 0.5, 100.0, 100.0) == 0


def test_atr_ratio_and_volume_dry_ratio_and_zero_division():
    n = 60
    high = pd.Series([101.0] * 50 + [100.5] * 10)
    low = pd.Series([100.0] * 50 + [100.0] * 10)
    close = pd.Series([100.5] * 50 + [100.2] * 10)
    ratio = ru.compute_atr_ratio(high, low, close)
    # 첫 50일 TR=1.0(고101-저100), 마지막 10일 TR=0.5
    assert ratio == pytest.approx(0.5 / ((1.0 * 40 + 0.5 * 10) / 50))
    assert ratio < 0.85

    high_exp = pd.Series([101.0] * 50 + [104.0] * 10)
    ratio_exp = ru.compute_atr_ratio(high_exp, low, close)
    assert ratio_exp > 0.85

    flat = pd.Series([100.0] * 60)
    assert pd.isna(ru.compute_atr_ratio(flat, flat, flat))

    vol = pd.Series([1000.0] * 40 + [500.0] * 10)
    # 마지막 50일 = 1000*40 + 500*10 -> short=5000/10=500, long=45000/50=900
    assert ru.compute_volume_dry_ratio(vol) == pytest.approx(500.0 / 900.0)
    assert pd.isna(ru.compute_volume_dry_ratio(pd.Series([0.0] * 60)))
    assert pd.isna(ru.compute_volume_dry_ratio(pd.Series([100.0] * 10)))


# ---------------- Integration: calculate_technical_metrics (M8/M10/TT/VCP/repo_results) ----------------
def test_calculate_technical_metrics_stores_date_ok_and_new_columns(tmp_path, monkeypatch):
    db_path = tmp_path / "kr_test.db"
    monkeypatch.setattr(ru, "DB_NAME", str(db_path))
    ru.init_database()

    codes = [f"{i:06d}" for i in range(1, 8)]
    krx = pd.DataFrame(
        [
            {"Code": c, "Name": f"종목{i}", "Market": "KOSPI"}
            for i, c in enumerate(codes)
        ]
    )
    monkeypatch.setattr(ru.fdr, "StockListing", lambda *a, **k: krx.copy())

    class _Res:
        def raise_for_status(self):
            raise RuntimeError("no kind")

    monkeypatch.setattr(ru.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("blocked")))

    end = pd.Timestamp("2026-12-30")
    dates = pd.bdate_range(end=end, periods=300)

    def fake_reader(ticker, start=None, end=None):
        n = 298 if ticker == codes[-1] else 300
        idx = dates[-300:-2] if ticker == codes[-1] else dates[-300:]
        base = np.linspace(80.0, 140.0, n)
        # 마지막 10일 거래량/변동성을 수축시켜 VCP 후보 조건 일부 충족
        high = base + 3.0
        low = base - 3.0
        close = base.copy()
        volume = np.full(n, 1000.0)
        if n == 300:
            high[-10:] = close[-10:] + 0.5
            low[-10:] = close[-10:] - 0.5
            volume[-10:] = 500.0
        return pd.DataFrame(
            {"Open": base, "High": high, "Low": low, "Close": close, "Volume": volume},
            index=idx,
        )

    monkeypatch.setattr(ru.fdr, "DataReader", fake_reader)

    out = ru.calculate_technical_metrics()
    assert not out.empty
    assert set(ru.REPO_RESULTS_OUT_COLS).issubset(set(out.columns))
    fresh = out.set_index("symbol")
    assert fresh.loc[codes[0], "date_ok"] == 1
    assert fresh.loc[codes[-1], "date_ok"] == 0
    assert pd.isna(fresh.loc[codes[-1], "rs_score"])
    assert fresh.loc[codes[0], "price_date"] == "2026-12-30"
    assert fresh.loc[codes[-1], "price_date"] == "2026-12-28"
    assert pd.notna(fresh.loc[codes[0], "ma_50"])
    assert pd.notna(fresh.loc[codes[0], "high_52w"])
    for col in ["ma_150", "ma_200", "ma_200_up", "low_52w", "tt_score", "tt_pass", "atr_ratio", "vol_dry_ratio", "vcp_ready"]:
        assert col in out.columns

    conn = sqlite3.connect(str(db_path))
    hist_symbols = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM rs_history")}
    assert codes[-1] not in hist_symbols
    assert codes[0] in hist_symbols
    cols = {r[1] for r in conn.execute("PRAGMA table_info(repo_results)")}
    assert {"ma_50", "ma_150", "ma_200", "ma_200_up", "high_52w", "low_52w", "tt_score", "tt_pass", "atr_ratio", "vol_dry_ratio", "vcp_ready", "date_ok", "price_date"}.issubset(cols)
    conn.close()


# ---------------- L6 / FTD (market_rules) ----------------
def _index_df(n=30):
    dates = pd.bdate_range(end="2026-12-30", periods=n)
    return pd.DataFrame(
        {
            "Date": dates.strftime("%Y-%m-%d"),
            "Close": 100.0,
            "Volume": 1000.0,
            "PrevVolume": 900.0,
            "PctChange": 0.0,
            "IsAccumulation": 0,
            "IsDistribution": 0,
            "IsStalling": 0,
        }
    )


def test_l6_distribution_early_expiry_and_stalling():
    df = _index_df(30)
    n = len(df)
    df.loc[n - 10, "IsDistribution"] = 1
    df.loc[n - 10, "Close"] = 100.0
    df.loc[n - 4, "Close"] = 106.0  # +6% -> 만료
    df.loc[n - 2, "IsDistribution"] = 1
    df.loc[n - 2, "Close"] = 106.0
    df.loc[n - 1, "Close"] = 108.0  # +1.9% -> 유효
    df.loc[n - 3, "IsAccumulation"] = 1

    res = mr.evaluate_distribution_days(df, lookback=25, threshold_pct=5.0)
    assert res["distribution_count"] == 2
    assert res["expired_count"] == 1
    assert res["effective_count"] == 1
    assert res["expired_dates"] == [df.loc[n - 10, "Date"]]
    assert res["effective_dates"] == [df.loc[n - 2, "Date"]]
    assert res["accumulation_count"] == 1

    # 스톨링도 분산일 후보로 취급
    df2 = _index_df(30)
    df2.loc[n - 5, "IsStalling"] = 1
    df2.loc[n - 5, "Close"] = 100.0
    df2.loc[n - 2, "Close"] = 105.0  # 정확히 +5.0% -> 만료
    res2 = mr.evaluate_distribution_days(df2, lookback=25, threshold_pct=5.0)
    assert res2["distribution_count"] == 1
    assert res2["stalling_count"] == 1
    assert res2["expired_count"] == 1
    assert res2["effective_count"] == 0

    # 최근 25거래일 창 밖 분산일은 무시
    df3 = _index_df(30)
    df3.loc[0, "IsDistribution"] = 1
    res3 = mr.evaluate_distribution_days(df3, lookback=25)
    assert res3["distribution_count"] == 0

    # +4.9%는 만료 아님
    df4 = _index_df(30)
    df4.loc[n - 5, "IsDistribution"] = 1
    df4.loc[n - 5, "Close"] = 100.0
    df4.loc[n - 2, "Close"] = 104.9
    res4 = mr.evaluate_distribution_days(df4, lookback=25)
    assert res4["expired_count"] == 0
    assert res4["effective_count"] == 1


def _ftd_df(lows, pcts, vols, prev_vols=None, n_dates=None):
    n = len(lows)
    dates = pd.bdate_range(end="2026-12-30", periods=n)
    if prev_vols is None:
        prev_vols = [100.0] * n
    close = [100.0]
    for p in pcts[1:]:
        close.append(close[-1] * (1 + p / 100.0))
    return pd.DataFrame(
        {
            "Date": dates.strftime("%Y-%m-%d"),
            "Low": lows,
            "Close": close,
            "PctChange": pcts,
            "Volume": vols,
            "PrevVolume": prev_vols,
        }
    )


def test_ftd_day4_plus_and_15pct_volume_rule():
    n = 10
    lows = [100.0] * n
    pcts = [0.0] + [0.5] * (n - 1)
    vols = [100.0] * n
    prev_vols = [100.0] * n
    # index 3 = Day 4
    pcts[3] = 1.5
    vols[3] = 200.0
    df = _ftd_df(lows, pcts, vols, prev_vols)
    res = mr.detect_follow_through_day(df, lookback=25, min_day=4, min_pct=1.5)
    assert res["detected"] is True
    assert res["date"] == df.loc[3, "Date"]
    assert res["pct_change"] == pytest.approx(1.5)
    assert res["day_number"] == 4

    # Day 3(index 2) 신호는 FTD 아님
    pcts2 = [0.0] + [0.5] * (n - 1)
    vols2 = [100.0] * n
    pcts2[2] = 1.6
    vols2[2] = 200.0
    res2 = mr.detect_follow_through_day(_ftd_df(lows, pcts2, vols2), min_day=4, min_pct=1.5)
    assert res2["detected"] is False

    # 1.49% 또는 거래량 미증가는 FTD 아님
    pcts3 = [0.0] + [0.5] * (n - 1)
    vols3 = [100.0] * n
    pcts3[3] = 1.49
    vols3[3] = 200.0
    assert mr.detect_follow_through_day(_ftd_df(lows, pcts3, vols3))["detected"] is False

    pcts4 = [0.0] + [0.5] * (n - 1)
    vols4 = [100.0] * n
    pcts4[3] = 1.6
    # Volume == PrevVolume -> 미충족
    assert mr.detect_follow_through_day(_ftd_df(lows, pcts4, vols4))["detected"] is False


def test_ftd_low_break_resets_rally_attempt():
    n = 10
    lows = [100.0, 102.0, 99.0, 101.0, 102.0, 103.0, 104.0, 104.0, 104.0, 104.0]
    pcts = [0.0, 0.5, 0.5, 1.6, 0.5, 1.5, 0.5, 0.5, 0.5, 0.5]
    vols = [100.0] * n
    prev_vols = [100.0] * n
    vols[3] = 200.0  # index3 은 새 Day1(index2) 기준 Day2 -> FTD 아님
    vols[5] = 200.0  # index5 는 Day4 -> FTD
    df = _ftd_df(lows, pcts, vols, prev_vols)
    res = mr.detect_follow_through_day(df, lookback=25, min_day=4, min_pct=1.5)
    assert res["detected"] is True
    assert res["date"] == df.loc[5, "Date"]
    assert res["day_number"] == 4
    assert res["rally_start_date"] == df.loc[2, "Date"]
    assert res["rally_low"] == pytest.approx(99.0)


def test_ftd_only_within_recent_25_sessions():
    n = 35
    lows = [100.0] * n
    pcts = [0.0] + [0.3] * (n - 1)
    vols = [100.0] * n
    prev_vols = [100.0] * n
    pcts[3] = 1.6  # 오래된 FTD (최근 25거래일 밖)
    vols[3] = 200.0
    df = _ftd_df(lows, pcts, vols, prev_vols)
    res = mr.detect_follow_through_day(df, lookback=25, min_day=4, min_pct=1.5)
    assert res["detected"] is False
    assert len(res["occurrences"]) == 1

    pcts[33] = 1.8
    vols[33] = 300.0
    df2 = _ftd_df(lows, pcts, vols, prev_vols)
    res2 = mr.detect_follow_through_day(df2, lookback=25, min_day=4, min_pct=1.5)
    assert res2["detected"] is True
    assert res2["date"] == df2.loc[33, "Date"]


# ---------------- 네이버 금융(fchart) 폴백 ----------------
class _FakeNaverResp:
    def __init__(self, content: bytes, ok: bool = True):
        self.content = content
        self.ok = ok

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError("HTTP error")


def _naver_xml(rows, symbol="005930", name="삼성전자"):
    items = "\n".join(f'<item data="{r}" />' for r in rows)
    xml = (
        '<?xml version="1.0" encoding="EUC-KR" ?>\n'
        f'<protocol><chartdata symbol="{symbol}" name="{name}" count="{len(rows)}" '
        'timeframe="day" precision="0" origintime="19900103">\n'
        f"{items}\n</chartdata></protocol>"
    )
    return xml.encode("euc-kr")


def test_fetch_naver_ohlcv_parses_euckr_xml_sorts_and_filters_dates(monkeypatch):
    rows = [
        "20261230|177300|177600|175100|176500|10969439",
        "20261228|180800|182600|178500|179100|19618779",
        "20261229|179000|181800|178300|180400|14275270",
        "20261226|100|100|100|0|100",  # Close <= 0 -> 제외
    ]
    xml = _naver_xml(rows)
    captured = {}

    def fake_get(url, headers=None, timeout=None, **kwargs):
        captured["url"] = url
        captured["headers"] = headers
        captured["timeout"] = timeout
        return _FakeNaverResp(xml)

    monkeypatch.setattr(ru.requests, "get", fake_get)

    df = ru.fetch_naver_ohlcv("5930", count=420)
    assert "symbol=005930" in captured["url"]
    assert "timeframe=day" in captured["url"]
    assert "count=420" in captured["url"]
    assert captured["headers"]["User-Agent"] == "Mozilla/5.0"
    assert captured["timeout"] == 10

    assert isinstance(df.index, pd.DatetimeIndex)
    assert df.index.is_monotonic_increasing
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
    for col in df.columns:
        assert df[col].dtype == float
    # 오름차순 정렬 + Close<=0 행 제외
    assert list(df.index.strftime("%Y-%m-%d")) == ["2026-12-28", "2026-12-29", "2026-12-30"]
    assert df.loc["2026-12-29", "Open"] == pytest.approx(179000.0)
    assert df.loc["2026-12-29", "High"] == pytest.approx(181800.0)
    assert df.loc["2026-12-29", "Low"] == pytest.approx(178300.0)
    assert df.loc["2026-12-29", "Close"] == pytest.approx(180400.0)
    assert df.loc["2026-12-29", "Volume"] == pytest.approx(14275270.0)

    # start_date/end_date 양끝 포함 필터
    df_day = ru.fetch_naver_ohlcv(
        "005930",
        start_date=datetime.date(2026, 12, 29),
        end_date=datetime.date(2026, 12, 29),
    )
    assert list(df_day.index.strftime("%Y-%m-%d")) == ["2026-12-29"]
    df_range = ru.fetch_naver_ohlcv("005930", start_date="2026-12-28", end_date="2026-12-29")
    assert list(df_range.index.strftime("%Y-%m-%d")) == ["2026-12-28", "2026-12-29"]


def test_fetch_naver_ohlcv_retries_once_and_raises_after_two_failures(monkeypatch):
    xml = _naver_xml(["20261230|177300|177600|175100|176500|10969439"])
    calls = {"n": 0}

    def flaky_get(url, headers=None, timeout=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeNaverResp(xml, ok=False)  # 첫 시도 HTTP 오류 -> 1회 재시도
        return _FakeNaverResp(xml)

    monkeypatch.setattr(ru.requests, "get", flaky_get)
    monkeypatch.setattr(ru.time, "sleep", lambda *_: None)
    df = ru.fetch_naver_ohlcv("005930")
    assert calls["n"] == 2
    assert list(df.index.strftime("%Y-%m-%d")) == ["2026-12-30"]
    assert df["Close"].iloc[0] == pytest.approx(176500.0)

    # 두 번 모두 실패하면 예외
    def always_fail(*a, **k):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(ru.requests, "get", always_fail)
    with pytest.raises(requests.exceptions.ConnectionError):
        ru.fetch_naver_ohlcv("005930")


def test_fetch_naver_ohlcv_empty_items_returns_empty_frame(monkeypatch):
    empty_xml = '<?xml version="1.0" encoding="EUC-KR" ?><protocol><chartdata symbol="000001"></chartdata></protocol>'.encode("euc-kr")
    monkeypatch.setattr(ru.requests, "get", lambda *a, **k: _FakeNaverResp(empty_xml))
    df = ru.fetch_naver_ohlcv("000001")
    assert df.empty
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]


def _naver_history(end="2026-12-30", periods=300, base_start=80.0, base_end=140.0):
    dates = pd.bdate_range(end=end, periods=periods)
    base = np.linspace(base_start, base_end, periods)
    return pd.DataFrame(
        {
            "Open": base,
            "High": base + 3.0,
            "Low": base - 3.0,
            "Close": base,
            "Volume": np.full(periods, 1000.0),
        },
        index=dates,
    )


class _FakeSession:
    def __init__(self):
        self.headers = {}
        self.closed = False

    def close(self):
        self.closed = True


def _prep_metrics_env(tmp_path, monkeypatch, codes):
    db_path = tmp_path / "kr_test.db"
    monkeypatch.setattr(ru, "DB_NAME", str(db_path))
    ru.init_database()
    krx = pd.DataFrame(
        [{"Code": c, "Name": f"종목{i}", "Market": "KOSPI"} for i, c in enumerate(codes)]
    )
    monkeypatch.setattr(ru.fdr, "StockListing", lambda *a, **k: krx.copy())
    # KIND/업종 요청 차단
    monkeypatch.setattr(
        ru.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("blocked"))
    )
    sessions = []

    def make_session(*a, **k):
        s = _FakeSession()
        sessions.append(s)
        return s

    monkeypatch.setattr(ru.requests, "Session", make_session)
    return db_path, sessions


def test_naver_fallback_after_5_consecutive_fdr_failures(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 8)]  # 7종목
    db_path, sessions = _prep_metrics_env(tmp_path, monkeypatch, codes)

    fdr_calls = []

    def failing_fdr(ticker, start=None, end=None):
        fdr_calls.append(ticker)
        return pd.DataFrame()  # KRX 차단 시 빈 응답

    monkeypatch.setattr(ru.fdr, "DataReader", failing_fdr)

    naver_calls = []
    hist = _naver_history()

    def fake_naver(ticker, start_date=None, end_date=None, count=420, session=None):
        naver_calls.append(ticker)
        return hist.copy()

    monkeypatch.setattr(ru, "fetch_naver_ohlcv", fake_naver)

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert (
        "⚠️ fdr(KRX) 시세 수신 차단 감지(연속 5종목 실패) → "
        "네이버 금융(fchart) 폴백으로 전환합니다."
    ) in printed
    assert "시세 소스: 네이버(fchart) 폴백" in printed
    # 전환 전 5종목에서만 fdr 호출, 이후에는 호출하지 않음
    assert fdr_calls == codes[:5]
    # 전환 시 앞선 5종목 재수집 + 이후 2종목 = 7종목 모두 네이버로 수집(소스 혼용 없음)
    assert naver_calls == codes
    assert sorted(out["symbol"].tolist()) == codes
    # 전 종목이 네이버 데이터(마지막 close=140)로 계산됨
    assert out["price"].tolist() == pytest.approx([140.0] * 7)

    conn = sqlite3.connect(str(db_path))
    stored = {r[0] for r in conn.execute("SELECT symbol FROM repo_results")}
    conn.close()
    assert stored == set(codes)
    # 세션 재사용 + 종료
    assert len(sessions) == 1 and sessions[0].closed is True


def test_no_naver_fallback_when_fdr_failures_below_threshold(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 8)]
    db_path, _ = _prep_metrics_env(tmp_path, monkeypatch, codes)
    hist = _naver_history()

    fdr_calls = []

    def sometimes_fdr(ticker, start=None, end=None):
        fdr_calls.append(ticker)
        if ticker in codes[:4]:  # 4연속 실패 -> 전환 기준(5) 미만
            return pd.DataFrame()
        return hist.copy()

    monkeypatch.setattr(ru.fdr, "DataReader", sometimes_fdr)
    naver_calls = []
    monkeypatch.setattr(
        ru,
        "fetch_naver_ohlcv",
        lambda *a, **k: naver_calls.append(a[0]) or hist.copy(),
    )

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert "폴백으로 전환" not in printed
    assert "시세 소스: KRX/FDR" in printed
    assert fdr_calls == codes
    assert naver_calls == []
    assert sorted(out["symbol"].tolist()) == codes[4:]


def test_no_naver_fallback_after_results_already_collected(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 8)]
    db_path, _ = _prep_metrics_env(tmp_path, monkeypatch, codes)
    hist = _naver_history()

    fdr_calls = []

    def later_failing_fdr(ticker, start=None, end=None):
        fdr_calls.append(ticker)
        if ticker == codes[0] or ticker == codes[-1]:
            return hist.copy()
        return pd.DataFrame()  # 결과가 이미 있는 뒤에 5연속 실패해도 전환하지 않음

    monkeypatch.setattr(ru.fdr, "DataReader", later_failing_fdr)
    naver_calls = []
    monkeypatch.setattr(
        ru,
        "fetch_naver_ohlcv",
        lambda *a, **k: naver_calls.append(a[0]) or hist.copy(),
    )

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert "폴백으로 전환" not in printed
    assert "시세 소스: KRX/FDR" in printed
    assert fdr_calls == codes
    assert naver_calls == []
    assert sorted(out["symbol"].tolist()) == [codes[0], codes[-1]]


# ---------------- 업종 캐시 폴백 (KIND 403 업종 붕괴 회귀 방지) -------------
def _seed_repo_results_industry(db_path, mapping):
    conn = sqlite3.connect(str(db_path))
    conn.executemany(
        "INSERT OR REPLACE INTO repo_results (symbol, industry) VALUES (?, ?)",
        [(s, ind) for s, ind in mapping.items()],
    )
    conn.commit()
    conn.close()


def _prep_industry_env(tmp_path, monkeypatch, codes, cache_mapping):
    db_path = tmp_path / "kr_test.db"
    monkeypatch.setattr(ru, "DB_NAME", str(db_path))
    ru.init_database()
    if cache_mapping:
        _seed_repo_results_industry(db_path, cache_mapping)
    krx = pd.DataFrame(
        [{"Code": c, "Name": f"종목{i}", "Market": "KOSPI"} for i, c in enumerate(codes)]
    )
    monkeypatch.setattr(ru.fdr, "StockListing", lambda *a, **k: krx.copy())
    monkeypatch.setattr(ru.requests, "Session", lambda *a, **k: _FakeSession())
    return db_path


class _FakeKindResp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def test_kind_403_keeps_db_industry_cache_and_industry_rs_not_all_99(tmp_path, monkeypatch, capsys):
    # 3개 업종 × 5종목 = 15종목. 업종별 추세를 다르게 해 업종 평균 RS가 갈리게 한다.
    groups = {
        "소프트웨어 개발 및 공급업": [f"{i:06d}" for i in range(1, 6)],
        "의약품 제조업": [f"{i:06d}" for i in range(6, 11)],
        "항공 여객 운송업": [f"{i:06d}" for i in range(11, 16)],
    }
    cache_mapping = {code: ind for ind, codes in groups.items() for code in codes}
    all_codes = list(cache_mapping.keys())
    db_path = _prep_industry_env(tmp_path, monkeypatch, all_codes, cache_mapping)

    # KIND 403 차단
    def kind_403(*a, **k):
        raise requests.exceptions.HTTPError("403 Client Error")

    monkeypatch.setattr(ru.requests, "get", kind_403)

    history_by_ind = {
        "소프트웨어 개발 및 공급업": _naver_history(base_start=60.0, base_end=220.0),
        "의약품 제조업": _naver_history(base_start=80.0, base_end=140.0),
        "항공 여객 운송업": _naver_history(base_start=160.0, base_end=110.0),
    }
    monkeypatch.setattr(
        ru.fdr, "DataReader", lambda ticker, start=None, end=None: history_by_ind[cache_mapping[ticker]].copy()
    )

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert (
        "⚠️ KIND 업종 매핑 실패 → 기존 DB 업종 캐시 15종목 유지 (기타업종 덮어쓰기 방지)"
    ) in printed
    # 전 종목이 '기타업종'으로 덮어씌워지지 않고 캐시 업종이 그대로 유지된다
    got = out.set_index("symbol")["industry"].to_dict()
    assert got == cache_mapping
    assert (out["industry"] != "기타업종").all()

    # industry_rs_score가 전부 99(또는 단일값)로 뭉개지지 않고 업종별로 분산 산출된다
    ind_scores = out["industry_rs_score"]
    assert ind_scores.notna().all()
    assert ind_scores.nunique() >= 2
    assert ind_scores.max() == 99
    assert ind_scores.min() < 99
    by_ind = out.groupby("industry")["industry_rs_score"].first().to_dict()
    assert by_ind["소프트웨어 개발 및 공급업"] == 99
    assert (
        by_ind["소프트웨어 개발 및 공급업"]
        > by_ind["의약품 제조업"]
        > by_ind["항공 여객 운송업"]
    )

    # repo_results 저장값과 rs_history(2026-12-30) industry_rs도 같은 정상값으로 기록된다
    conn = sqlite3.connect(str(db_path))
    stored = dict(conn.execute("SELECT symbol, industry FROM repo_results").fetchall())
    assert stored == cache_mapping
    hist_ind = [
        r[0]
        for r in conn.execute(
            "SELECT industry_rs_score FROM rs_history WHERE date='2026-12-30'"
        ).fetchall()
    ]
    conn.close()
    assert len(hist_ind) == 15
    assert all(v is not None for v in hist_ind)
    assert len(set(hist_ind)) >= 2 and max(hist_ind) == 99 and min(hist_ind) < 99


def test_kind_success_takes_precedence_and_fills_missing_from_db_cache(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 11)]  # 10종목
    cache_mapping = {
        c: ("캐시업종A" if i % 2 == 0 else "캐시업종B") for i, c in enumerate(codes)
    }
    _prep_industry_env(tmp_path, monkeypatch, codes, cache_mapping)

    # KIND가 앞 8종목만 응답(나중 2종목 누락)
    rows_html = "".join(
        f"<tr><td>{c}</td><td>회사{c}</td><td>KIND업종{'A' if i % 2 == 0 else 'B'}</td></tr>"
        for i, c in enumerate(codes[:8])
    )
    html = f"<table><tr><th>종목코드</th><th>회사명</th><th>업종</th></tr>{rows_html}</table>"
    monkeypatch.setattr(ru.requests, "get", lambda *a, **k: _FakeKindResp(html))

    history = _naver_history()
    monkeypatch.setattr(ru.fdr, "DataReader", lambda *a, **k: history.copy())

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert "✅ KIND 업종 매핑 완료: 8종목" in printed
    assert "KIND 누락 2종목은 기존 DB 업종 캐시로 보완" in printed
    got = out.set_index("symbol")["industry"].to_dict()
    for i, c in enumerate(codes[:8]):
        # KIND 정상 응답이 우선한다 (캐시 != KIND 응답)
        assert got[c] == f"KIND업종{'A' if i % 2 == 0 else 'B'}"
    for c in codes[8:]:
        # KIND가 비운 칸만 기존 DB 유효 업종으로 보완된다
        assert got[c] == cache_mapping[c]


def test_kind_tiny_valid_mapping_is_treated_as_failure_and_cache_is_used(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 11)]
    cache_mapping = {
        c: ("캐시업종A" if i < 5 else "캐시업종B") for i, c in enumerate(codes)
    }
    _prep_industry_env(tmp_path, monkeypatch, codes, cache_mapping)

    # KIND 페이지가 파싱은 되지만 유효 업종이 1종목뿐(기준 5종목 미달) → 실패로 간주
    html = (
        "<table><tr><th>종목코드</th><th>회사명</th><th>업종</th></tr>"
        "<tr><td>000001</td><td>회사000001</td><td>차단페이지업종</td></tr></table>"
    )
    monkeypatch.setattr(ru.requests, "get", lambda *a, **k: _FakeKindResp(html))
    history = _naver_history()
    monkeypatch.setattr(ru.fdr, "DataReader", lambda *a, **k: history.copy())

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert "기존 DB 업종 캐시 10종목 유지 (기타업종 덮어쓰기 방지)" in printed
    assert out.set_index("symbol")["industry"].to_dict() == cache_mapping


def test_kind_failure_without_db_cache_leaves_industry_rs_null_not_all_99(tmp_path, monkeypatch, capsys):
    codes = [f"{i:06d}" for i in range(1, 8)]  # 7종목, DB 캐시 없음
    db_path, _ = _prep_metrics_env(tmp_path, monkeypatch, codes)
    history = _naver_history()
    monkeypatch.setattr(ru.fdr, "DataReader", lambda *a, **k: history.copy())

    out = ru.calculate_technical_metrics()
    printed = capsys.readouterr().out

    assert "기존 DB 업종 캐시 부족" in printed
    assert (out["industry"] == "기타업종").all()
    # 업종 정보가 전부 기타업종이어도 전 종목 99로 뭉개지 않고 NULL로 둔다
    assert out["industry_rs_score"].isna().all()
    conn = sqlite3.connect(str(db_path))
    hist_ind = [
        r[0]
        for r in conn.execute(
            "SELECT industry_rs_score FROM rs_history WHERE date='2026-12-30'"
        ).fetchall()
    ]
    conn.close()
    assert len(hist_ind) == 7
    assert all(v is None for v in hist_ind)


def test_compute_industry_rs_scores_excludes_other_industry_bucket():
    # 전 종목이 기타업종으로 쏠려도 전부 99가 되지 않고 전부 NaN
    df_all = pd.DataFrame(
        [
            {"symbol": f"A{i}", "industry": "기타업종", "rs_score": 10 + i, "date_ok": 1}
            for i in range(20)
        ]
    )
    scores = ru._compute_industry_rs_scores(df_all, min_stocks=5)
    assert scores.isna().all()
    assert (scores.fillna(-1) == 99).sum() == 0

    # 실제 업종은 정상 채점, 기타업종/빈값/NULL은 NaN
    rows = []
    for i in range(5):
        rows.append(
            {"symbol": f"P{i}", "industry": "반도체 제조업", "rs_score": 80 + i, "date_ok": 1}
        )
    for i in range(5):
        rows.append({"symbol": f"Q{i}", "industry": "은행업", "rs_score": 40 + i, "date_ok": 1})
    rows += [
        {"symbol": "O1", "industry": "기타업종", "rs_score": 95, "date_ok": 1},
        {"symbol": "O2", "industry": "", "rs_score": 95, "date_ok": 1},
        {"symbol": "O3", "industry": None, "rs_score": 95, "date_ok": 1},
    ]
    df = pd.DataFrame(rows)
    scores = ru._compute_industry_rs_scores(df, min_stocks=5)
    assert scores.loc[df["industry"] == "반도체 제조업"].notna().all()
    assert scores.loc[df["industry"] == "은행업"].notna().all()
    assert scores.loc[df["symbol"].isin(["O1", "O2", "O3"])].isna().all()
    assert scores.max() == 99 and scores.min() < 99
