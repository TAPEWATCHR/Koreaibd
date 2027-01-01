# -*- coding: utf-8 -*-
"""DART 재무 수집·SMR 등급 산출 공통 모듈 (투트랙 한국형 SMR 적용)."""
import datetime
import os
import sqlite3
import time

import numpy as np
import OpenDartReader
import pandas as pd

DB_NAME = os.environ.get("KR_IBD_DB", "kr_ibd_system.db")
DART_API_KEY = os.environ.get("DART_API_KEY", "")

REPRT_CODES = {
    "11013": (1, "1Q"),
    "11012": (2, "2Q"),
    "11014": (3, "3Q"),
    "11011": (4, "ANNUAL"),
}

ACCOUNT_MAPPING = {
    "ifrs-full_Revenue": "revenue",
    "dart_OperatingIncomeLoss": "operating_income",
    "ifrs-full_OperatingIncomeLoss": "operating_income",
    "ifrs-full_ProfitLoss": "net_income",
    "ifrs-full_BasicEarningsLossPerShare": "eps",
    "ifrs-full_Equity": "equity",
}


def get_dart_api_key():
    key = (os.environ.get("DART_API_KEY", "") or DART_API_KEY).strip()
    if key and key != "YOUR_ACTUAL_DART_API_KEY":
        return key
    return ""


def _validate_quarter_key(year, quarter):
    if year is None or int(quarter) not in (1, 2, 3, 4):
        raise ValueError(f"invalid quarter key: ({year!r}, {quarter!r})")
    return int(year), int(quarter)


def expected_latest_quarter(today=None):
    """공시 일정 기준 '최신으로 기대되는' 분기 (year, quarter 1~4).

    반환되는 분기는 항상 실제로 존재할 수 있는(quarter 1~4) 값이며,
    Q4는 연간(ANNUAL) - (Q1+Q2+Q3) 파생 저장으로 실제 저장 가능하다.
    """
    d = today or datetime.date.today()
    y, m = d.year, d.month
    if m <= 4:
        return _validate_quarter_key(y - 1, 4)
    if m <= 5:
        return _validate_quarter_key(y, 1)
    if m <= 8:
        return _validate_quarter_key(y, 2)
    return _validate_quarter_key(y, 3)


def init_financials_table(conn):
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='dart_financials'"
    ).fetchone()
    if row:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(dart_financials)")}
        if "eps" not in cols or "period_year" not in cols:
            conn.execute("ALTER TABLE dart_financials RENAME TO dart_financials_legacy")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dart_financials (
            symbol TEXT,
            period_type TEXT,
            period_year INTEGER,
            period_quarter INTEGER,
            period_name TEXT,
            revenue REAL,
            operating_income REAL,
            net_income REAL,
            eps REAL,
            equity REAL,
            PRIMARY KEY (symbol, period_type, period_year, period_quarter)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS financial_fetch_meta (
            symbol TEXT PRIMARY KEY,
            quarter_count INTEGER DEFAULT 0,
            latest_year INTEGER,
            latest_quarter INTEGER,
            last_fetched_at TEXT
        )
        """
    )


def _parse_amount(series):
    return pd.to_numeric(
        series.astype(str).str.replace(",", "", regex=False).str.strip(),
        errors="coerce",
    )


def extract_fin_dict(df_fin):
    if df_fin is None or df_fin.empty:
        return {}
    df_filtered = df_fin[df_fin["account_id"].isin(ACCOUNT_MAPPING.keys())].copy()
    if df_filtered.empty:
        return {}
    df_filtered["std_key"] = df_filtered["account_id"].map(ACCOUNT_MAPPING)
    df_filtered["amt"] = _parse_amount(df_filtered["thstrm_amount"])
    df_filtered = df_filtered.dropna(subset=["amt"])
    if df_filtered.empty:
        return {}
    df_filtered = df_filtered.sort_values("amt", key=lambda s: s.abs(), ascending=False)
    return df_filtered.groupby("std_key")["amt"].first().to_dict()


def _fetch_finstate_with_fallback(dart, ticker, year_str, reprt_code):
    """연결(CFS) 우선 조회, 없거나 비어 있으면 별도(OFS)로 폴백."""
    for fs_div in ("CFS", "OFS"):
        try:
            df_fin = dart.finstate_all(ticker, year_str, reprt_code=reprt_code, fs_div=fs_div)
            if df_fin is not None and not df_fin.empty:
                return df_fin
        except Exception:
            continue
    return None


def _fetch_reports(dart, ticker, years, sleep_sec=0.08):
    rows = []
    for y in years:
        for reprt_code, (q_num, q_label) in REPRT_CODES.items():
            df_fin = _fetch_finstate_with_fallback(dart, ticker, str(y), reprt_code)
            if df_fin is None:
                continue
            fin = extract_fin_dict(df_fin)
            if fin.get("revenue") is None and fin.get("net_income") is None:
                continue

            period_type = "ANNUAL" if q_label == "ANNUAL" else "QUARTER"
            period_name = f"{y} {q_label}" if q_label != "ANNUAL" else f"{y} 연간"
            rows.append(
                {
                    "symbol": ticker,
                    "period_type": period_type,
                    "period_year": int(y),
                    "period_quarter": q_num,
                    "period_name": period_name,
                    "revenue": fin.get("revenue"),
                    "operating_income": fin.get("operating_income"),
                    "net_income": fin.get("net_income"),
                    "eps": fin.get("eps"),
                    "equity": fin.get("equity"),
                }
            )
            if sleep_sec:
                time.sleep(sleep_sec)
    return rows


def fetch_symbol_financials(dart, ticker, years_back=5):
    current_year = datetime.date.today().year
    years = list(range(current_year - years_back, current_year + 1))
    return _fetch_reports(dart, ticker, years)


def fetch_symbol_financials_incremental(dart, ticker):
    y = datetime.date.today().year
    return _fetch_reports(dart, ticker, [y, y - 1], sleep_sec=0.06)


def get_symbol_financial_status(conn, ticker):
    cnt = conn.execute(
        "SELECT COUNT(*) FROM dart_financials WHERE symbol=? AND period_type='QUARTER'",
        (ticker,),
    ).fetchone()[0] or 0
    if cnt == 0:
        return {"count": 0, "latest_year": None, "latest_quarter": None}

    # MAX(year), MAX(quarter)를 따로 집계하면 서로 다른 해의 분기가 합쳐진
    # '유령 최신분기'가 생기므로 실제 최신 행 1건을 정렬 조회한다.
    row = conn.execute(
        """
        SELECT period_year, period_quarter
        FROM dart_financials
        WHERE symbol=? AND period_type='QUARTER'
        ORDER BY period_year DESC, period_quarter DESC
        LIMIT 1
        """,
        (ticker,),
    ).fetchone()
    if row is None:
        return {"count": cnt, "latest_year": None, "latest_quarter": None}
    return {"count": cnt, "latest_year": int(row[0]), "latest_quarter": int(row[1])}


def needs_financial_update(conn, ticker, min_quarters=12, today=None):
    st = get_symbol_financial_status(conn, ticker)
    if st["count"] < min_quarters:
        return "full"

    # 기대 최신 분기와 저장 가능한 분기(1~4분기)의 일관성 검증
    exp_y, exp_q = expected_latest_quarter(today)
    ly, lq = st["latest_year"], st["latest_quarter"]
    if ly is None or lq is None or int(lq) not in (1, 2, 3, 4):
        return "full"

    if (int(ly), int(lq)) >= (exp_y, exp_q):
        return None
    return "incremental"


def update_fetch_meta(conn, ticker):
    st = get_symbol_financial_status(conn, ticker)
    conn.execute(
        """
        INSERT OR REPLACE INTO financial_fetch_meta
        (symbol, quarter_count, latest_year, latest_quarter, last_fetched_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            ticker,
            st["count"],
            st["latest_year"],
            st["latest_quarter"],
            datetime.datetime.now().isoformat(timespec="seconds"),
        ),
    )


FIN_COLUMNS = (
    "symbol",
    "period_type",
    "period_year",
    "period_quarter",
    "period_name",
    "revenue",
    "operating_income",
    "net_income",
    "eps",
    "equity",
)


def _num_or_none(val):
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except Exception:
        return None
    return float(val)


def _row_value(row, key):
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    if key in row:
        return row[key]
    return None


def derive_q4_row(symbol, annual_row, q1_row, q2_row, q3_row):
    """ANNUAL - (Q1+Q2+Q3) 으로 Q4 파생 행을 만든다. 세 분기가 모두 있을 때만 계산."""
    if annual_row is None or q1_row is None or q2_row is None or q3_row is None:
        return None
    year = _row_value(annual_row, "period_year")
    if year is None:
        return None
    year = int(year)
    q_rows = (q1_row, q2_row, q3_row)
    out = {
        "symbol": symbol or _row_value(annual_row, "symbol"),
        "period_type": "QUARTER",
        "period_year": year,
        "period_quarter": 4,
        "period_name": f"{year} 4Q",
    }
    has_any = False
    for field in ("revenue", "operating_income", "net_income", "eps"):
        ann = _num_or_none(_row_value(annual_row, field))
        q_vals = [_num_or_none(_row_value(qr, field)) for qr in q_rows]
        if ann is not None and all(v is not None for v in q_vals):
            out[field] = ann - sum(q_vals)
            has_any = True
        else:
            out[field] = None
    if not has_any:
        return None
    # 자본은 잔액(스톡) 항목이므로 차감하지 않고 연간 자본을 그대로 사용한다.
    out["equity"] = _num_or_none(_row_value(annual_row, "equity"))
    return out


def _fetch_fin_row(conn, symbol, period_type, year, quarter):
    row = conn.execute(
        f"""
        SELECT {', '.join(FIN_COLUMNS)}
        FROM dart_financials
        WHERE symbol=? AND period_type=? AND period_year=? AND period_quarter=?
        """,
        (symbol, period_type, int(year), int(quarter)),
    ).fetchone()
    if row is None:
        return None
    return dict(zip(FIN_COLUMNS, row))


def derive_and_save_q4(conn, symbol, years=None, today=None):
    """지정 연도(또는 전체 연도)의 Q4를 파생해 QUARTER (y, 4)로 UPSERT."""
    if years is None:
        years = [
            int(r[0])
            for r in conn.execute(
                "SELECT DISTINCT period_year FROM dart_financials WHERE symbol=? AND period_type='ANNUAL'",
                (symbol,),
            ).fetchall()
        ]
    exp_y, exp_q = expected_latest_quarter(today)
    saved = 0
    for year in sorted({int(y) for y in years}):
        # 아직 실제로 기대할 수 없는 미래 분기의 Q4는 파생하지 않는다.
        if (year, 4) > (exp_y, exp_q):
            continue
        annual = _fetch_fin_row(conn, symbol, "ANNUAL", year, 4)
        if annual is None:
            continue
        q_rows = [_fetch_fin_row(conn, symbol, "QUARTER", year, q) for q in (1, 2, 3)]
        q4 = derive_q4_row(symbol, annual, *q_rows)
        if q4 is None:
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO dart_financials
            (symbol, period_type, period_year, period_quarter, period_name,
             revenue, operating_income, net_income, eps, equity)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            tuple(q4.get(c) for c in FIN_COLUMNS),
        )
        saved += 1
    return saved


def save_financial_rows(conn, rows):
    touched = set()
    for r in rows:
        conn.execute(
            """
            INSERT OR REPLACE INTO dart_financials
            (symbol, period_type, period_year, period_quarter, period_name,
             revenue, operating_income, net_income, eps, equity)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                r["symbol"],
                r["period_type"],
                r["period_year"],
                r["period_quarter"],
                r["period_name"],
                r["revenue"],
                r["operating_income"],
                r["net_income"],
                r["eps"],
                r["equity"],
            ),
        )
        touched.add((str(r["symbol"]), int(r["period_year"])))

    # 연간 행과 Q1~Q3가 모두 갖춰진 연도의 Q4를 파생 저장 (PK로 중복 방지/UPSERT)
    by_symbol = {}
    for symbol, year in touched:
        by_symbol.setdefault(symbol, []).append(year)
    for symbol, years in by_symbol.items():
        derive_and_save_q4(conn, symbol, years=years)


def sort_targets_by_oldest_fetch(conn, targets):
    """financial_fetch_meta.last_fetched_at 기준 오래된 순 정렬 (미수집/NULL 우선)."""
    meta = {
        str(sym): ts
        for sym, ts in conn.execute(
            "SELECT symbol, last_fetched_at FROM financial_fetch_meta"
        ).fetchall()
    }

    def _key(t):
        ts = meta.get(str(t))
        missing = ts is None or str(ts).strip() == ""
        return (0 if missing else 1, "" if missing else str(ts), str(t))

    return sorted([str(t) for t in targets], key=_key)


def select_rotation_targets(conn, targets, limit=100):
    return sort_targets_by_oldest_fetch(conn, targets)[: int(limit)]


def load_quarterly_df(conn, ticker):
    return pd.read_sql(
        """
        SELECT * FROM dart_financials
        WHERE symbol = ? AND period_type = 'QUARTER'
        ORDER BY period_year DESC, period_quarter DESC
        """,
        conn,
        params=(ticker,),
    )


def _yoy_pct(current, prior):
    if current is None or prior is None or pd.isna(current) or pd.isna(prior) or prior == 0:
        return np.nan
    return (current - prior) / abs(prior) * 100.0


def smr_metrics_from_quarterly(df_q):
    """
    한국형 투트랙(Dual-Track) SMR 점수 산출
    - 트랙 A (복리 성장형): 꾸준한 영업이익/매출 성장 + 양호한 ROE
    - 트랙 B (턴어라운드/가속도형): 적자 흑자전환 및 이익 가속도
    """
    if df_q is None or df_q.empty or len(df_q) < 5:
        return None

    df = df_q.sort_values(["period_year", "period_quarter"]).copy()
    latest = df.iloc[-1]
    latest_y, latest_q = int(latest["period_year"]), int(latest["period_quarter"])
    lookup = {
        (int(r["period_year"]), int(r["period_quarter"])): r
        for _, r in df.iterrows()
    }

    prior = lookup.get((latest_y - 1, latest_q))
    if prior is None:
        return None

    # M5: iloc[-2] 대신 직전 분기 (y, q-1) 또는 (y-1, 4) 행을 명시적으로 조회
    prev_q_key = (latest_y - 1, 4) if latest_q == 1 else (latest_y, latest_q - 1)
    prev_q = lookup.get(prev_q_key)
    prev_q_op = prev_q["operating_income"] if prev_q is not None else np.nan

    rev_now = latest["revenue"]
    rev_prior = prior["revenue"]
    latest_op = latest["operating_income"]
    prior_op = prior["operating_income"]
    ni_now = latest["net_income"]
    ni_prior = prior["net_income"]
    eq_now = latest["equity"]
    eq_prior = prior["equity"]

    rev_growth = _yoy_pct(rev_now, rev_prior)

    if pd.notna(rev_now) and rev_now > 0 and pd.notna(latest_op):
        op_margin_now = latest_op / rev_now
    else:
        op_margin_now = np.nan

    if pd.notna(rev_prior) and rev_prior > 0 and pd.notna(prior_op):
        op_margin_prev = prior_op / rev_prior
    else:
        op_margin_prev = np.nan

    margin_delta = (
        (op_margin_now - op_margin_prev) * 100.0
        if pd.notna(op_margin_now) and pd.notna(op_margin_prev)
        else np.nan
    )

    # M4: 분기 순이익/자본(1/4 스케일) 대신 TTM(최근 4개 분기 순이익 합 ÷ 평균자본)
    ttm_ni_vals = []
    for offset in range(4):
        q_idx = latest_y * 4 + (latest_q - 1) - offset
        q_key = (q_idx // 4, (q_idx % 4) + 1)
        q_row = lookup.get(q_key)
        if q_row is None or pd.isna(q_row["net_income"]):
            ttm_ni_vals = None
            break
        ttm_ni_vals.append(float(q_row["net_income"]))

    roe_now = np.nan
    if (
        ttm_ni_vals is not None
        and pd.notna(eq_now)
        and pd.notna(eq_prior)
        and float(eq_now) > 0
        and float(eq_prior) > 0
    ):
        avg_equity = (float(eq_now) + float(eq_prior)) / 2.0
        if avg_equity > 0:
            roe_now = sum(ttm_ni_vals) / avg_equity

    if pd.isna(rev_growth):
        return None

    score_track_a = 0.0
    score_track_b = 0.0

    # 1. 트랙 A: 복리 성장형
    if pd.notna(latest_op) and pd.notna(prior_op) and latest_op > 0 and prior_op > 0:
        op_growth_yoy = _yoy_pct(latest_op, prior_op)
        if pd.notna(op_growth_yoy):
            if op_growth_yoy >= 15:
                score_track_a += 50
            elif op_growth_yoy > 0:
                score_track_a += 25

        if rev_growth >= 10:
            score_track_a += 30
        elif rev_growth > 0:
            score_track_a += 15

        if pd.notna(roe_now) and roe_now > 0.1:
            score_track_a += 20

    # 2. 트랙 B: 턴어라운드 및 가속도형
    if pd.notna(latest_op) and pd.notna(prior_op):
        if prior_op <= 0 and latest_op > 0:
            score_track_b += 70
        elif pd.notna(prev_q_op) and latest_op > prior_op and latest_op > prev_q_op:
            accel_bonus = _yoy_pct(latest_op, prior_op)
            if pd.notna(accel_bonus) and accel_bonus > 20:
                score_track_b += 60
            else:
                score_track_b += 30

    # 동점자 분산을 위한 미세 타이브레이커 (성장률·마진 변화 반영)
    tie_breaker = 0.0
    if pd.notna(margin_delta):
        tie_breaker += float(np.clip(margin_delta, -20.0, 20.0)) * 0.05
    if pd.notna(rev_growth):
        tie_breaker += float(np.clip(rev_growth, -50.0, 100.0)) * 0.01

    composite = max(score_track_a, score_track_b) + tie_breaker

    return {
        "rev_growth": rev_growth,
        "margin_delta": margin_delta,
        "roe_ttm": roe_now,
        "composite": composite,
    }


def assign_smr_grades(metrics_by_symbol, all_symbols=None):
    valid = {s: m for s, m in metrics_by_symbol.items() if m is not None}
    if not valid:
        if all_symbols is not None:
            return {sym: "N/A" for sym in all_symbols}
        return {}

    df = pd.DataFrame.from_dict(valid, orient="index")
    labels = ["E", "D", "C", "B", "A"]

    # 동률 평균 백분위 기반 5분위 등급 (행 순서 왜곡 방지)
    pct_ranks = df["composite"].rank(pct=True, method="average")
    idx = (pct_ranks * 4.9999).astype(int).clip(0, 4)
    grade_map = {sym: labels[int(idx.loc[sym])] for sym in df.index}

    if all_symbols is not None:
        for sym in all_symbols:
            if sym not in grade_map:
                grade_map[sym] = "N/A"
    return grade_map


def collect_smr_metrics_for_universe(conn, symbols):
    metrics = {}
    for ticker in symbols:
        df_q = load_quarterly_df(conn, ticker)
        m = smr_metrics_from_quarterly(df_q)
        if m:
            metrics[ticker] = m
    return metrics


def build_financial_display_table(df_q, max_quarters=20):
    if df_q is None or df_q.empty:
        return pd.DataFrame()

    df = df_q.sort_values(["period_year", "period_quarter"], ascending=False).head(max_quarters)
    df = df.sort_values(["period_year", "period_quarter"]).copy()
    lookup = df.set_index(["period_year", "period_quarter"])

    rows = []
    for _, r in df.iterrows():
        y, q = int(r["period_year"]), int(r["period_quarter"])
        prior_key = (y - 1, q)
        prior = lookup.loc[prior_key] if prior_key in lookup.index else None

        def yoy(cur, field):
            if prior is None:
                return None
            p = prior[field] if isinstance(prior, pd.Series) else prior
            return _yoy_pct(cur, p)

        rows.append(
            {
                "분기": r["period_name"],
                "매출액(원)": r["revenue"],
                "매출 YoY(%)": yoy(r["revenue"], "revenue"),
                "영업이익(원)": r["operating_income"],
                "영업이익 YoY(%)": yoy(r["operating_income"], "operating_income"),
                "당기순이익(원)": r["net_income"],
                "순이익 YoY(%)": yoy(r["net_income"], "net_income"),
                "EPS(원)": r["eps"],
                "EPS YoY(%)": yoy(r["eps"], "eps"),
            }
        )
    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.iloc[::-1].reset_index(drop=True)
    return out


def sync_symbol_financials(conn, dart, ticker):
    mode = needs_financial_update(conn, ticker)
    if mode is None:
        return "skip"
    if mode == "full":
        rows = fetch_symbol_financials(dart, ticker, years_back=5)
    else:
        rows = fetch_symbol_financials_incremental(dart, ticker)
    if rows:
        save_financial_rows(conn, rows)
        update_fetch_meta(conn, ticker)
        return "updated"
    return "fail"


def ensure_ticker_financials(ticker, years_back=5):
    api_key = get_dart_api_key()
    if not api_key:
        return False

    conn = sqlite3.connect(DB_NAME)
    init_financials_table(conn)
    if needs_financial_update(conn, ticker) is None:
        conn.close()
        return True

    dart = OpenDartReader(api_key)
    result = sync_symbol_financials(conn, dart, ticker)
    conn.commit()
    conn.close()
    return result in ("updated", "skip")
