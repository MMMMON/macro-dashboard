"""Daily static snapshot. No credentials or upstream requests are exposed to browsers."""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent
# Treasury DFU static files (2026-12-04): the TextView page is now a
# client-side app (empty <table> shell, data via JS), and both the old
# pages/xml endpoint and the daily-treasury-rates.csv download route 404.
# Same publisher, static files only — no JavaScript required. Ladder per
# rate kind: per-year archive CSV -> current-month CSV -> /api/rates
# current.json -> static yield.xml / real_yield.xml.
TREASURY_ARCHIVE_BASE = ("https://home.treasury.gov/resource-center/data-chart-center/"
                         "interest-rates/daily-treasury-rate-archives")
TREASURY_CURRENT_MONTH_BASE = ("https://home.treasury.gov/resource-center/data-chart-center/"
                               "interest-rates/current-month")
TREASURY_API_BASE = "https://home.treasury.gov/api/rates"
TREASURY_STATIC_XML = {
    "daily_treasury_yield_curve":
        "https://home.treasury.gov/sites/default/files/interest-rates/yield.xml",
    "daily_treasury_real_yield_curve":
        "https://home.treasury.gov/sites/default/files/interest-rates/real_yield.xml",
}
TREASURY_ARCHIVE_FILE = {
    "daily_treasury_yield_curve": "par-yield-curve-rates",
    "daily_treasury_real_yield_curve": "par-real-yield-curve-rates",
}
# Years before 2024 live in range archives, not single-year files.
TREASURY_ARCHIVE_RANGES = {
    "daily_treasury_yield_curve": [(1990, 1999), (2000, 2009), (2010, 2019), (2020, 2023)],
    "daily_treasury_real_yield_curve": [(2003, 2009), (2010, 2019), (2020, 2023)],
}
TREASURY_CURRENT_MONTH_SLUG = {
    "daily_treasury_yield_curve": "par-yield-curve",
    "daily_treasury_real_yield_curve": "par-real-yield-curve",
}
# Archive/current-month CSV column per Treasury field.
TREASURY_ARCHIVE_COLUMNS = {
    "daily_treasury_yield_curve": {"BC_2YEAR": "2 Yr", "BC_5YEAR": "5 Yr",
                                   "BC_10YEAR": "10 Yr", "BC_30YEAR": "30 Yr"},
    "daily_treasury_real_yield_curve": {"TC_5YEAR": "5 YR", "TC_10YEAR": "10 YR",
                                        "TC_30YEAR": "30 YR"},
}
TREASURY_RATE_FIELDS = {
    "dgs2": ("daily_treasury_yield_curve", "BC_2YEAR"),
    "dgs5": ("daily_treasury_yield_curve", "BC_5YEAR"),
    "us10y": ("daily_treasury_yield_curve", "BC_10YEAR"),
    "dgs10": ("daily_treasury_yield_curve", "BC_10YEAR"),
    "dgs30": ("daily_treasury_yield_curve", "BC_30YEAR"),
    "real5y": ("daily_treasury_real_yield_curve", "TC_5YEAR"),
    "real10y": ("daily_treasury_real_yield_curve", "TC_10YEAR"),
    "tips_10y": ("daily_treasury_real_yield_curve", "TC_10YEAR"),
    "real30y": ("daily_treasury_real_yield_curve", "TC_30YEAR"),
}
YAHOO = {
    "btc": ("BTC-USD", "Bitcoin", "USD"),
    "eth": ("ETH-USD", "Ethereum", "USD"),
    "oil": ("CL=F", "WTI 原油期货", "USD/桶"),
    "sp500": ("^GSPC", "标普 500", "点"),
    "qqq": ("QQQ", "纳斯达克 100 ETF (QQQ)", "USD"),
    "soxx": ("SOXX", "半导体 ETF (SOXX)", "USD"),
    "gold": ("GC=F", "COMEX 黄金期货", "USD/盎司"),
    "gvz": ("^GVZ", "GVZ 黄金波动率指数", "点（年化%）"),
    "silver": ("SI=F", "COMEX 白银期货", "USD/盎司"),
    "hui": ("^HUI", "NYSE Arca 黄金矿股指数 HUI", "点"),
    "dxy": ("DX-Y.NYB", "美元指数 DXY", "点"),
    "aapl": ("AAPL", "Apple", "USD"),
    "msft": ("MSFT", "Microsoft", "USD"),
    "nvda": ("NVDA", "NVIDIA", "USD"),
    "amzn": ("AMZN", "Amazon", "USD"),
    "googl": ("GOOGL", "Alphabet", "USD"),
    "meta": ("META", "Meta", "USD"),
    "tsla": ("TSLA", "Tesla", "USD"),
    "nasdaq": ("^IXIC", "纳斯达克综合", "点"),
    "dax": ("^GDAXI", "德国 DAX", "点"),
    "nikkei": ("^N225", "日经 225", "点"),
    "hsi": ("^HSI", "恒生指数", "点"),
    "shanghai": ("000001.SS", "上证综指", "点"),
}
FRED = {
    "us10y": ("DGS10", "美国 10Y 国债收益率"),
    "real10y": ("DFII10", "美国 10Y 实际利率"),
    "breakeven10y": ("T10YIE", "美国 10Y 盈亏平衡通胀率"),
    "kw10y": ("THREEFYTP10", "Kim-Wright 10Y 期限溢价"),
}
CLEVELAND_EXPECTATIONS_URL = "https://www.clevelandfed.org/-/media/files/webcharts/inflationexpectations/inflation-expectations.xlsx"
KW_OFFICIAL_URL = "https://www.federalreserve.gov/data/yield-curve-tables/feds200533.csv"
LIQUIDITY_FRED = {
    "on_rrp": ("RRPONTSYD", "ON RRP", "T", 1 / 1000),
    "reserves": ("WRESBAL", "准备金", "T", 1 / 1_000_000),
    "curve_2s10s": ("T10Y2Y", "2Y–10Y", "bp", 100),
    "tips_10y": ("DFII10", "10Y TIPS", "%", 1),
    "real5y": ("DFII5", "美国 5Y 实际利率", "%", 1),
    "real30y": ("DFII30", "美国 30Y 实际利率", "%", 1),
    "breakeven5y": ("T5YIE", "美国 5Y 盈亏平衡通胀率", "%", 1),
    "inflation5y5y": ("T5YIFR", "美国 5Y5Y 远期通胀预期率", "%", 1),
    "sofr": ("SOFR", "SOFR", "%", 1),
    "iorb": ("IORB", "IORB", "%", 1),
    "on_rrp_rate": ("RRPONTSYAWARD", "ON RRP 奖励利率", "%", 1),
    "discount_rate": ("DPCREDIT", "贴现窗口主要信贷利率", "%", 1),
    "fed_assets": ("WALCL", "Fed 总资产", "T", 1 / 1_000_000),
    "tga": ("WDTGAL", "美国财政部 TGA", "T", 1 / 1_000_000),
    "srf": ("RPTSYD", "Fed 回购投放（SRF/临时操作）", "T", 1 / 1_000_000),
    "dgs2": ("DGS2", "美国 2Y 国债收益率", "%", 1),
    "dgs5": ("DGS5", "美国 5Y 国债收益率", "%", 1),
    "dgs10": ("DGS10", "美国 10Y 国债收益率", "%", 1),
    "dgs30": ("DGS30", "美国 30Y 国债收益率", "%", 1),
}
MACROMICRO_OIS = {
    "ois_1m": (43596, "1M"),
    "ois_3m": (43597, "3M"),
    "ois_6m": (43598, "6M"),
    "ois_1y": (43599, "1Y"),
    "ois_2y": (43600, "2Y"),
    "ois_10y": (43603, "10Y"),
    "ois_30y": (43605, "30Y"),
}
MACROMICRO_OIS_START = date(2000, 1, 1)
MACROMICRO_EUROPEAN_BONDS = {
    "fr_3m": (1886, "法国", "3M"), "fr_1y": (1889, "法国", "1Y"),
    "fr_5y": (1893, "法国", "5Y"), "fr_10y": (1898, "法国", "10Y"),
    "fr_30y": (1901, "法国", "30Y"),
    "de_3m": (1904, "德国", "3M"), "de_1y": (1907, "德国", "1Y"),
    "de_5y": (1911, "德国", "5Y"), "de_10y": (1916, "德国", "10Y"),
    "de_30y": (1919, "德国", "30Y"),
    "it_3m": (1991, "意大利", "3M"), "it_1y": (1994, "意大利", "1Y"),
    "it_5y": (1998, "意大利", "5Y"), "it_10y": (2003, "意大利", "10Y"),
    "it_30y": (2006, "意大利", "30Y"),
    "es_3m": (2186, "西班牙", "3M"), "es_1y": (2189, "西班牙", "1Y"),
    "es_5y": (2193, "西班牙", "5Y"), "es_10y": (2197, "西班牙", "10Y"),
    "es_30y": (2200, "西班牙", "30Y"),
    "gr_3m": (1920, "希腊", "3M"), "gr_5y": (1923, "希腊", "5Y"),
    "gr_10y": (1924, "希腊", "10Y"),
}
ECB_AAA_10Y_URL = "https://data-api.ecb.europa.eu/service/data/YC/B.U2.EUR.4F.G_N_A.SV_C_YM.PY_10Y"
GREECE_DEBT_URL = "https://minfin.gov.gr/en/fiscal-policy/public-debt/public-debt-data/"
GREECE_SECURITIES_URL = "https://www.bankofgreece.gr/en/statistics/financial-markets-and-interest-rates/greek-government-securities"
BANQUE_FRANCE_TEC_URL = "https://webstat.banque-france.fr/export/csv-columns/en/selection/5385693"
BUNDESBANK_DATA_URL = "https://api.statistiken.bundesbank.de/rest/data/BBSSY"
BANCO_ESPANA_DATA_URL = "https://app.bde.es/bierest/resources/srdatosapp/listaSeries"
BANCA_ITALIA_DATA_URL = "https://a2a.bancaditalia.it/infostat/dataservices/export/EN/CSV/DATA/CUBE/BANKITALIA/DIFF/BMK0200"
CME_TERM_SOFR = {
    "term_sofr_1m": ("TR1", "1M"),
    "term_sofr_3m": ("TR3", "3M"),
    "term_sofr_6m": ("TR6", "6M"),
    "term_sofr_1y": ("T1Y", "12M"),
}
CME_TERM_SOFR_START = date(2020, 9, 15)
OFR_BASE = "https://data.financialresearch.gov/v1"
OFR_REPO = {
    "repo_dvp_total": "REPO-DVP_TV_TOT-P",
    "repo_dvp_overnight": "REPO-DVP_TV_OO-P",
    "repo_gcf_total": "REPO-GCF_TV_TOT-P",
    "repo_gcf_overnight": "REPO-GCF_TV_OO-P",
    "repo_tri_total": "REPO-TRIV1_TV_TOT-P",
    "repo_tri_overnight": "REPO-TRIV1_TV_OO-P",
}


def http_session():
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=2, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])))
    session.headers["User-Agent"] = "Mozilla/5.0 MacroDashboard/1.0"
    return session


def clean_points(rows, start: date, end: date):
    """Finite, unique, sorted ISO days in [start, end); never fill closed markets."""
    by_day = {}
    for raw_day, raw_value in rows:
        try:
            day = pd.Timestamp(raw_day).date()
            value = float(raw_value)
            if start <= day < end and math.isfinite(value):
                by_day[day.isoformat()] = round(value, 6)
        except (ValueError, TypeError, OverflowError):
            continue
    return [{"time": day, "value": by_day[day]} for day in sorted(by_day)]


def merge_series_points(old_points, fresh_points, start: date, end: date):
    """Merge a fresh fetch into retained history by date.

    The fresh source wins on shared dates and dates only present in the
    retained history are kept.  Retained points are never dropped merely
    for sitting at/after the download-window end: the daily MacroMicro
    readout appends same-day observations that a pre-close run's
    [start, end) window does not cover yet, and re-cleaning history
    against that window silently erased them (the 2026-12-01 OIS
    rollback).  Mirrors the merge-only-forward rule used for the
    macro-hub copy's OIS sync.
    """
    retention_end = end
    for point in old_points:
        day = date.fromisoformat(point["time"]) + timedelta(days=1)
        if day > retention_end:
            retention_end = day
    rows = [(point["time"], point["value"]) for point in old_points]
    rows += [(point["time"], point["value"]) for point in fresh_points]
    return clean_points(rows, start, retention_end)


def fetch_fred_series(series_id: str, start: date, end: date, api_key=None):
    """Official FRED API interface; public graph CSV works without an API key."""
    key = api_key or os.getenv("FRED_API_KEY")
    with http_session() as session:
        if key:
            response = session.get("https://api.stlouisfed.org/fred/series/observations", params={
                "series_id": series_id, "api_key": key, "file_type": "json",
                "observation_start": start.isoformat(),
                "observation_end": (end - timedelta(days=1)).isoformat(),
            }, timeout=(10, 35))
            # Avoid exception messages containing the credential-bearing request URL.
            if response.status_code != 200:
                raise RuntimeError(f"FRED API HTTP {response.status_code}")
            rows = [(x["date"], x["value"]) for x in response.json()["observations"]]
        else:
            response = session.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={
                "id": series_id, "cosd": start.isoformat(),
                "coed": (end - timedelta(days=1)).isoformat(),
            }, timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"FRED CSV HTTP {response.status_code}")
            reader = csv.DictReader(io.StringIO(response.text))
            rows = [(r.get("observation_date", r.get("DATE")), r.get(series_id)) for r in reader]
    return clean_points(rows, start, end)


# --- Official non-FRED fallbacks for the dollar-liquidity (PQG) inputs. ---
# FRED's public CSV endpoint blocks GitHub-hosted runner egress, so every
# liquidity series that used to freeze silently now has an official fallback
# published by the same underlying source.  Fallback points are returned in
# the same raw units as the FRED series so the caller's scale applies as-is.

NYFED_API = "https://markets.newyorkfed.org/api"


def _nyfed_json(path, params=None):
    with http_session() as session:
        response = session.get(f"{NYFED_API}/{path}", params=params, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"NY Fed API HTTP {response.status_code} ({path})")
        return response.json()


def fetch_nyfed_ref_rates(kind: str, start: date, end: date):
    """NY Fed reference-rate observations (kind='secured/sofr'|'unsecured/effr').

    Returns the raw JSON records so callers can use percentRate and, for EFFR,
    the target range fields as well.
    """
    records = []
    cursor = start
    while cursor < end:
        stop = min(cursor + timedelta(days=400), end)
        payload = _nyfed_json(f"rates/{kind}/search.json", {
            "startDate": cursor.isoformat(),
            "endDate": (stop - timedelta(days=1)).isoformat(),
        })
        records.extend(payload.get("refRates", []))
        cursor = stop
    if not records:
        raise RuntimeError(f"NY Fed {kind} 无有效观测")
    return records


def fetch_nyfed_rrp_results(end: date):
    """Latest ON RRP operations from the NY Fed (one per business day)."""
    payload = _nyfed_json("rp/reverserepo/all/results/last/750.json")
    operations = payload.get("repo", {}).get("operations", [])
    volume, rate = [], []
    for operation in operations:
        if operation.get("operationType") != "Reverse Repo":
            continue
        day = operation.get("operationDate")
        accepted = operation.get("totalAmtAccepted")
        if day and accepted is not None:
            volume.append((day, float(accepted) / 1e9))  # USD -> billions, as FRED
        details = operation.get("details") or []
        if day and details and details[0].get("percentOfferingRate") is not None:
            rate.append((day, float(details[0]["percentOfferingRate"])))
    if not volume:
        raise RuntimeError("NY Fed ON RRP 无有效观测")
    return volume, rate


def derive_iorb_points(effr_records, start: date, end: date):
    """IORB = EFFR target-range upper bound - 10bp, filled on every calendar day.

    The Board has set IORB exactly 10bp below the top of the target range
    since 2021; verified day-by-day against the retained FRED IORB history
    (725 overlapping business days, zero mismatches).  FRED IORB is a
    calendar-daily series, so the target in effect is carried across
    weekends and holidays the same way.
    """
    targets = sorted(
        (row["effectiveDate"], float(row["targetRateTo"]))
        for row in effr_records if row.get("targetRateTo") is not None)
    if not targets:
        raise RuntimeError("NY Fed EFFR 目标区间无有效观测")
    points, upper = [], None
    index = 0
    day = start
    while day < end:
        while index < len(targets) and targets[index][0] <= day.isoformat():
            upper = targets[index][1]
            index += 1
        if upper is not None:
            points.append((day.isoformat(), round(upper - 0.10, 6)))
        day += timedelta(days=1)
    return points


FED_DDP_URL = "https://www.federalreserve.gov/datadownload/Output.aspx"
# Whole-table H.4.1 packages on the Board's Data Download Program.  Column
# unique identifiers below are the FEDS mnemonics of the same series FRED
# republishes (identity verified value-by-value against retained history).
H41_TABLE1_PACKAGE = "f52e72511be65e16f71d4f5858951312"
H41_TABLE5_PACKAGE = "ccfdc0c8cb86be87af324da79a6f8826"
H41_COLUMNS = {
    # key: (package, unique identifier, description fragment for sanity check)
    "reserves": (H41_TABLE1_PACKAGE, "H41/H41/RESH4R_XAW_N.WW", "week average"),
    "tga": (H41_TABLE1_PACKAGE, "H41/H41/RESPPLLDT_N.WW", "U.S. Treasury, General Account"),
    "srf": (H41_TABLE1_PACKAGE, "H41/H41/RESPPALGTR_N.WW", "Repurchase agreements"),
    "fed_assets": (H41_TABLE5_PACKAGE, "H41/H41/RESPPMA_N.WW", "Total assets"),
}


def fetch_fed_ddp_package(series_hash: str, start: date, end: date):
    """One H.4.1 table package as {unique identifier: [(date, value), ...]}.

    DDP intermittently answers with an empty body, so retry before failing.
    Values are millions of dollars, as published.
    """
    last_error = None
    for _ in range(4):
        try:
            with http_session() as session:
                response = session.get(FED_DDP_URL, params={
                    "rel": "H41", "series": series_hash, "lastobs": "",
                    "from": start.strftime("%m/%d/%Y"),
                    "to": (end - timedelta(days=1)).strftime("%m/%d/%Y"),
                    "filetype": "csv", "label": "include",
                    "layout": "seriescolumn", "type": "package",
                }, timeout=(10, 60))
                if response.status_code != 200:
                    raise RuntimeError(f"Fed DDP HTTP {response.status_code}")
                if not response.content.strip():
                    raise RuntimeError("Fed DDP 返回空文件")
            rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
            if len(rows) < 7 or rows[0][0] != "Series Description":
                raise RuntimeError("Fed DDP CSV 格式已变化")
            identifiers = rows[4]
            result = {}
            for index, identifier in enumerate(identifiers):
                if index == 0 or not identifier:
                    continue
                result[identifier] = [(row[0], row[index]) for row in rows[6:]
                                      if len(row) > index]
            return result
        except Exception as exc:  # noqa: BLE001 - retried, then reported upstream
            last_error = exc
            time.sleep(3)
    raise RuntimeError(f"Fed DDP 不可用（{type(last_error).__name__}）")


def fetch_fed_h41_fallbacks(start: date, end: date):
    """H.4.1 weekly fallbacks in millions of dollars (FRED raw units)."""
    packages = {}
    for package in {spec[0] for spec in H41_COLUMNS.values()}:
        packages[package] = fetch_fed_ddp_package(package, start, end)
    result = {}
    for key, (package, identifier, _fragment) in H41_COLUMNS.items():
        rows = packages[package].get(identifier)
        if not rows:
            raise RuntimeError(f"Fed DDP 缺少 H.4.1 列 {identifier}")
        # Raw (date, value) rows, like every other fallback: the caller
        # applies clean_points + scaling uniformly.
        result[key] = rows
    return result


def fetch_fed_h15_discount_rate(start: date, end: date):
    """Daily discount-window primary credit rate from the Board's H.15 DDP zip.

    This is the same series FRED republishes as DPCREDIT
    (DDP mnemonic RIFSRP_F02_N.D).
    """
    with http_session() as session:
        response = session.get(FED_DDP_URL, params={
            "rel": "H15", "filetype": "zip"}, timeout=(10, 120))
        if response.status_code != 200:
            raise RuntimeError(f"Fed DDP H.15 HTTP {response.status_code}")
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    name = next((n for n in archive.namelist() if n.endswith("_data.xml")), None)
    if not name:
        raise RuntimeError("Fed DDP H.15 压缩包格式已变化")
    rows = []
    with archive.open(name) as handle:
        for _event, elem in ET.iterparse(handle, events=("end",)):
            if elem.tag.endswith("Series"):
                if elem.get("SERIES_NAME") == "RIFSRP_F02_N.D":
                    rows.extend((obs.get("TIME_PERIOD"), obs.get("OBS_VALUE"))
                                for obs in elem if obs.tag.endswith("Obs"))
                elem.clear()
    if not rows:
        raise RuntimeError("Fed DDP H.15 缺少主要信贷利率序列")
    return rows


def treasury_derived_liquidity(treasury):
    """Liquidity series derived from official Treasury par yields.

    Inputs are the already-fetched Treasury histories (nominal dgs*, real
    real*/tips_10y).  curve_2s10s and breakeven5y replicate the FRED
    definitions exactly; inflation5y5y is a compound breakeven forward and
    is labelled an approximation of FRED T5YIFR wherever it is used.
    """
    def by_day(key):
        return {point["time"]: point["value"] for point in treasury.get(key, [])}

    nominal2, nominal5, nominal10 = by_day("dgs2"), by_day("dgs5"), by_day("dgs10")
    real5, real10 = by_day("real5y"), by_day("tips_10y")
    result = {}
    common = sorted(set(nominal2) & set(nominal10))
    if common:
        result["curve_2s10s"] = [(day, round(nominal10[day] - nominal2[day], 6))
                                 for day in common]
    common = sorted(set(nominal5) & set(real5))
    if common:
        result["breakeven5y"] = [(day, round(nominal5[day] - real5[day], 6))
                                 for day in common]
    common = sorted(set(nominal5) & set(real5) & set(nominal10) & set(real10))
    forwards = []
    for day in common:
        bei5 = (nominal5[day] - real5[day]) / 100
        bei10 = (nominal10[day] - real10[day]) / 100
        if 1 + bei5 <= 0 or 1 + bei10 <= 0:
            continue
        forward = ((1 + bei10) ** 10 / (1 + bei5) ** 5) ** (1 / 5) - 1
        forwards.append((day, round(forward * 100, 6)))
    if forwards:
        result["inflation5y5y"] = forwards
    return result


def fetch_cleveland_expectations(start: date, end: date):
    """Official monthly Cleveland Fed 10Y expectation and risk-premia model output."""
    with http_session() as session:
        response = session.get(CLEVELAND_EXPECTATIONS_URL, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"Cleveland Fed XLSX HTTP {response.status_code}")
    frame = pd.read_excel(io.BytesIO(response.content), sheet_name="Ten-year Expected Chart")
    columns = {
        "expected_inflation": "10 year Expected Inflation",
        "real_risk_premium_control": "Real Risk Premium",
        "inflation_risk_premium_control": "Inflation Risk Premium",
    }
    result = {}
    for key, column in columns.items():
        result[key] = clean_points(zip(frame["Model Output Date"], frame[column]), start, end)
    return result


def fetch_kw_official(start: date, end: date):
    """Federal Reserve Board's official Kim-Wright model CSV fallback."""
    with http_session() as session:
        response = session.get(KW_OFFICIAL_URL, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"Federal Reserve Board KW CSV HTTP {response.status_code}")
    lines = response.content.decode("utf-8-sig").splitlines()
    header = next((i for i, line in enumerate(lines) if line.startswith("Date,")), None)
    if header is None:
        raise RuntimeError("Federal Reserve Board KW CSV header missing")
    reader = csv.DictReader(lines[header:])
    rows = [(row.get("Date"), row.get("THREEFYTP1000.B")) for row in reader]
    return clean_points(rows, start, end)


def build_rate_atlas(series, cleveland, old_rate_atlas, start, end):
    """Build transparent daily estimates using a monthly Cleveland step anchor."""
    source_keys = ["us10y", "real10y", "breakeven10y", "kw10y"]
    raw = {key: {p["time"]: p["value"] for p in series.get(key, {}).get("data", [])}
           for key in source_keys}
    anchors = cleveland.get("expected_inflation", [])
    if not anchors:
        return old_rate_atlas or {"state": "unavailable", "errors": ["Cleveland 10Y 预期通胀无有效观测"]}
    anchor_days = [(p["time"], p["value"]) for p in anchors]
    last_values, last_days = {}, {}
    rows = []
    for day in sorted(set().union(*(set(values) for values in raw.values()))):
        if not (start.isoformat() <= day < end.isoformat()):
            continue
        carried = []
        for key in source_keys:
            if day in raw[key]:
                last_values[key], last_days[key] = raw[key][day], day
            elif key in last_values:
                carried.append(key)
        eligible = [(d, v) for d, v in anchor_days if d <= day]
        if len(last_values) != len(source_keys) or not eligible:
            continue
        anchor_day, expected_inflation = eligible[-1]
        nominal, real, bei, kw = (last_values[k] for k in source_keys)
        irp = bei - expected_inflation
        expected_real = nominal - kw - expected_inflation
        rate_risk = real - expected_real
        residual = rate_risk + irp - kw
        bei_gap = (nominal - real) - bei
        rows.append({
            "time": day, "nominal": round(nominal, 6), "real": round(real, 6),
            "bei": round(bei, 6), "kw": round(kw, 6),
            "expected_inflation": round(expected_inflation, 6), "anchor_date": anchor_day,
            "inflation_risk_premium": round(irp, 6),
            "expected_real_rate": round(expected_real, 6),
            "rate_risk_premium": round(rate_risk, 6),
            "residual": round(residual, 6), "bei_gap": round(bei_gap, 6),
            "carried": carried,
        })
    if not rows:
        return old_rate_atlas or {"state": "unavailable", "errors": ["利率序列无法对齐"]}
    latest = rows[-1]
    controls = {}
    for key in ["real_risk_premium_control", "inflation_risk_premium_control"]:
        controls[key] = cleveland.get(key, [])
    return {
        "state": "success", "as_of": latest["time"], "frequency": "daily with monthly step anchor",
        "anchor": {"name": "Cleveland Fed 10Y expected inflation", "frequency": "monthly",
                   "last_date": latest["anchor_date"], "value": latest["expected_inflation"],
                   "method": "最近一期月值前向延续，到下一次 CPI 发布日阶梯跳变"},
        "series": rows, "cleveland_controls": controls,
        "checks": {"bei_tolerance_bp": 2, "residual_tolerance_bp": 2,
                   "latest_bei_gap_bp": round(latest["bei_gap"] * 100, 3),
                   "latest_residual_bp": round(latest["residual"] * 100, 3)},
        "sources": {
            "nominal": "FRED DGS10", "real": "FRED DFII10", "bei": "FRED T10YIE",
            "term_premium": "FRED THREEFYTP10 (Kim-Wright)",
            "inflation_expectation": "Federal Reserve Bank of Cleveland monthly model output",
        },
    }


def fetch_macromicro_series(stat_id: int, start: date, end: date, api_key=None):
    """Fetch one licensed MacroMicro series without exposing its bearer token."""
    key = api_key or os.getenv("MACROMICRO_API_KEY")
    if not key:
        raise RuntimeError("未配置 MacroMicro API 授权")
    with http_session() as session:
        response = session.get(
            f"https://api.macromicro.me/v1/stats/series/{stat_id}",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=(10, 35),
        )
        if response.status_code != 200:
            raise RuntimeError(f"MacroMicro API HTTP {response.status_code}")
        payload = response.json()
    rows = payload.get("series", [])
    if not isinstance(rows, list):
        raise RuntimeError("MacroMicro API 数据格式已变化")
    return clean_points(((row.get("date"), row.get("val")) for row in rows), start, end)


def parse_ecb_csv(document: str, start: date, end: date):
    rows = csv.DictReader(io.StringIO(document))
    return clean_points(((row.get("TIME_PERIOD"), row.get("OBS_VALUE")) for row in rows), start, end)


def fetch_ecb_aaa_10y(start: date, end: date):
    with http_session() as session:
        response = session.get(ECB_AAA_10Y_URL, params={
            "startPeriod": start.isoformat(), "endPeriod": (end - timedelta(days=1)).isoformat(),
            "format": "csvdata",
        }, headers={"Accept": "text/csv"}, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"ECB Data Portal HTTP {response.status_code}")
    points = parse_ecb_csv(response.text, start, end)
    if not points:
        raise RuntimeError("ECB AAA 10Y 无有效观测")
    return points


def parse_banque_france_tec_csv(document: str, start: date, end: date):
    """Parse the public Banque de France TEC selection export."""
    rows = list(csv.reader(io.StringIO(document.lstrip("\ufeff"))))
    if len(rows) < 7 or not rows[1] or rows[1][0] != "Series key:":
        raise RuntimeError("Banque de France CSV schema changed")
    wanted = {
        "FM.D.FR.EUR.FR2.BB.FRMOYTEC1.HSTA": "fr_1y",
        "FM.D.FR.EUR.FR2.BB.FRMOYTEC5.HSTA": "fr_5y",
        "FM.D.FR.EUR.FR2.BB.FRMOYTEC10.HSTA": "fr_10y",
        "FM.D.FR.EUR.FR2.BB.FRMOYTEC30.HSTA": "fr_30y",
    }
    columns = {index: wanted[key] for index, key in enumerate(rows[1]) if key in wanted}
    values = {key: [] for key in wanted.values()}
    for row in rows[6:]:
        if not row:
            continue
        for index, key in columns.items():
            if index < len(row):
                values[key].append((row[0], row[index]))
    return {key: clean_points(points, start, end) for key, points in values.items()}


def fetch_banque_france_curves(start: date, end: date):
    with http_session() as session:
        response = session.get(BANQUE_FRANCE_TEC_URL, timeout=(10, 90))
        if response.status_code != 200:
            raise RuntimeError(f"Banque de France HTTP {response.status_code}")
    return parse_banque_france_tec_csv(response.content.decode("utf-8-sig"), start, end)


def parse_bundesbank_csv(document: str, start: date, end: date):
    rows = csv.reader(io.StringIO(document.lstrip("\ufeff")))
    points = []
    for row in rows:
        if len(row) >= 2 and len(row[0]) == 10 and row[0][4:5] == "-":
            points.append((row[0], row[1]))
    return clean_points(points, start, end)


def fetch_bundesbank_curves(start: date, end: date):
    series = {
        "de_5y": "D.REN.EUR.A620.000000WT0505.A",
        "de_10y": "D.REN.EUR.A630.000000WT1010.A",
        "de_30y": "D.REN.EUR.A640.000000WT3030.A",
    }

    def fetch_one(item):
        key, code = item
        with http_session() as session:
            response = session.get(f"{BUNDESBANK_DATA_URL}/{code}",
                                   params={"format": "csv", "lang": "en"}, timeout=(10, 60))
            if response.status_code != 200:
                raise RuntimeError(f"Bundesbank HTTP {response.status_code}")
        return key, parse_bundesbank_csv(response.content.decode("utf-8-sig"), start, end)

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(pool.map(fetch_one, series.items()))


def parse_banco_espana_json(payload, start: date, end: date):
    wanted = {
        "D_DTES00B7": "es_3m", "D_DTES00U7": "es_1y",
        "D_G0B1F0ZE": "es_5y", "D_G0B1F0ZP": "es_10y",
    }
    result = {key: [] for key in wanted.values()}
    for item in payload:
        key = wanted.get(item.get("serie"))
        if key:
            result[key] = clean_points(zip(item.get("fechas", []), item.get("valores", [])), start, end)
    return result


def fetch_banco_espana_curves(start: date, end: date):
    codes = "D_DTES00B7,D_DTES00U7,D_G0B1F0ZE,D_G0B1F0ZP"
    with http_session() as session:
        response = session.get(BANCO_ESPANA_DATA_URL, params={
            "idioma": "en", "series": codes, "rango": "36M",
        }, timeout=(10, 60))
        if response.status_code != 200:
            raise RuntimeError(f"Banco de España HTTP {response.status_code}")
    return parse_banco_espana_json(response.json(), start, end)


def parse_banca_italia_zip(content: bytes, start: date, end: date):
    wanted = {
        "MFN_BMK.D.020.922.0.EUR.205": "it_5y",
        "MFN_BMK.D.020.922.0.EUR.210": "it_10y",
        "MFN_BMK.D.020.922.0.EUR.230": "it_30y",
    }
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if not names:
            raise RuntimeError("Banca d'Italia ZIP has no CSV")
        rows = list(csv.reader(io.StringIO(archive.read(names[0]).decode("utf-8-sig")), delimiter=";"))
    if not rows:
        raise RuntimeError("Banca d'Italia CSV is empty")
    columns = {index: wanted[key] for index, key in enumerate(rows[0]) if key in wanted}
    values = {key: [] for key in wanted.values()}
    for row in rows[1:]:
        if not row:
            continue
        day = row[0].replace("/", "-")
        for index, key in columns.items():
            if index < len(row):
                values[key].append((day, row[index]))
    return {key: clean_points(points, start, end) for key, points in values.items()}


def fetch_banca_italia_curves(start: date, end: date):
    with http_session() as session:
        response = session.get(BANCA_ITALIA_DATA_URL, timeout=(10, 90))
        if response.status_code != 200:
            raise RuntimeError(f"Banca d'Italia HTTP {response.status_code}")
    return parse_banca_italia_zip(response.content, start, end)


def fetch_public_european_curves(start: date, end: date):
    """Fetch independent official sources; one outage must not suppress the others."""
    providers = {
        "fr": (fetch_banque_france_curves, "Banque de France Webstat（源：Euronext）",
               BANQUE_FRANCE_TEC_URL, "法国国债恒定期限 TEC 收益率；日频，不前向填充。"),
        "de": (fetch_bundesbank_curves, "Deutsche Bundesbank", BUNDESBANK_DATA_URL,
               "当前德国联邦证券的官方日收益率；基准券可能随换券发生变化。"),
        "es": (fetch_banco_espana_curves, "Banco de España", BANCO_ESPANA_DATA_URL,
               "西班牙央行按二级市场成交编制的国债收益率；日频，不前向填充。"),
        "it": (fetch_banca_italia_curves, "Banca d'Italia BDS（源：MTS）",
               BANCA_ITALIA_DATA_URL, "意大利基准 BTP 到期收益率；央行按月发布日度观测。"),
    }
    result, errors = {}, {}

    def fetch_provider(item):
        prefix, (fetcher, source, source_url, note) = item
        try:
            return prefix, fetcher(start, end), source, source_url, note, None
        except Exception as exc:
            return prefix, {}, source, source_url, note, f"{source}暂不可用（{type(exc).__name__}）"

    with ThreadPoolExecutor(max_workers=4) as pool:
        fetched = list(pool.map(fetch_provider, providers.items()))
    for prefix, curves, source, source_url, note, error in fetched:
        if error:
            errors[prefix] = error
        for key, points in curves.items():
            result[key] = {"points": points, "source": source, "source_url": source_url, "note": note}
    return result, errors


def _flat_columns(frame):
    return [" ".join(str(part) for part in col if str(part) != "nan") if isinstance(col, tuple)
            else str(col) for col in frame.columns]


def _number(value):
    text = str(value).strip().replace("%", "").replace("\u2212", "-")
    if not text or text.lower() in {"nan", "-", "—"}:
        return None
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    try:
        result = float(text)
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def parse_greece_1y_auctions(document: str, start: date, end: date):
    """Read only published 52-week auction yields; absence remains a real gap."""
    points = []
    for frame in pd.read_html(io.StringIO(document), decimal=",", thousands=None, flavor="lxml"):
        frame.columns = _flat_columns(frame)
        normalized = ["".join(ch.lower() for ch in col if ch.isalnum()) for col in frame.columns]
        one_year = next((i for i, col in enumerate(normalized)
                         if "52wk" in col or "52week" in col or "yield" in col), None)
        date_col = next((i for i, col in enumerate(normalized) if "date" in col), 0)
        table_text = " ".join(normalized)
        if one_year is None or not ("52wk" in table_text or "52week" in table_text):
            continue
        for row in frame.itertuples(index=False, name=None):
            value = _number(row[one_year])
            if value is not None:
                points.append((row[date_col], value))
    return clean_points(points, start, end)


def fetch_greece_1y_auctions(start: date, end: date):
    with http_session() as session:
        response = session.get(GREECE_DEBT_URL, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"希腊财政部 HTTP {response.status_code}")
    points = parse_greece_1y_auctions(response.text, start, end)
    if not points:
        raise RuntimeError("希腊财政部 52 周拍卖无有效观测")
    return points


def parse_greece_30y_monthly(document: str, start: date, end: date):
    """Extract the 30Y yield (last price/yield pair) from monthly official tables."""
    points = []
    for frame in pd.read_html(io.StringIO(document), decimal=",", thousands=None, flavor="lxml"):
        frame.columns = _flat_columns(frame)
        for row in frame.itertuples(index=False, name=None):
            raw_period = str(row[0]).strip()
            try:
                period = pd.to_datetime(raw_period, format="%B %Y").date()
            except (TypeError, ValueError):
                continue
            values = [number for number in (_number(cell) for cell in row[1:]) if number is not None]
            if values:
                points.append((period, values[-1]))
    return clean_points(points, start, end)


def fetch_greece_30y_monthly(start: date, end: date):
    points = []
    with http_session() as session:
        for year in range(start.year, (end - timedelta(days=1)).year + 1):
            response = session.get(GREECE_SECURITIES_URL, params={"order": "asc", "page": 1, "year": year},
                                   timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"希腊央行 HTTP {response.status_code}")
            points.extend(parse_greece_30y_monthly(response.text, start, end))
    points = clean_points(((point["time"], point["value"]) for point in points), start, end)
    if not points:
        raise RuntimeError("希腊央行 30Y 月均收益率无有效观测")
    return points


def spread_points(left, right):
    """Basis-point difference on exact common observation dates; never fill gaps."""
    right_by_day = {point["time"]: point["value"] for point in right}
    return [{"time": point["time"], "value": round((point["value"] - right_by_day[point["time"]]) * 100, 6)}
            for point in left if point["time"] in right_by_day]


def fetch_cme_term_sofr(start: date, end: date, api_id=None, api_password=None):
    """Fetch licensed CME Term SOFR history with short-lived OAuth credentials."""
    client_id = api_id or os.getenv("CME_TERM_SOFR_API_ID")
    password = api_password or os.getenv("CME_TERM_SOFR_API_PASSWORD")
    if not client_id or not password:
        raise RuntimeError("未配置 CME Term SOFR API 授权")
    with http_session() as session:
        token_response = session.post(
            "https://auth.cmegroup.com/as/token.oauth2",
            auth=(client_id, password),
            data={"grant_type": "client_credentials"},
            timeout=(10, 35),
        )
        if token_response.status_code != 200:
            raise RuntimeError(f"CME OAuth HTTP {token_response.status_code}")
        token = token_response.json().get("access_token")
        if not token:
            raise RuntimeError("CME OAuth 未返回访问令牌")
        headers = {
            "Authorization": f"Bearer {token}",
            "CME-Application-Name": "Macro Atlas",
            "CME-Application-Vendor": "Macro Atlas",
            "CME-Application-Version": "1.0",
        }
        params = {
            "productCodes": ",".join(code for code, _ in CME_TERM_SOFR.values()),
            "startDate": start.isoformat(),
            "endDate": (end - timedelta(days=1)).isoformat(),
            "pageSize": 2000,
        }
        rows, page = [], 1
        while True:
            response = session.get(
                "https://markets.api.cmegroup.com/term-sofr-rates/v1/history",
                headers=headers, params={**params, "pageNumber": page}, timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"CME Term SOFR HTTP {response.status_code}")
            payload = response.json()
            rows.extend(payload.get("payload", []))
            total_pages = int(payload.get("metadata", {}).get("totalPages", 1))
            if page >= total_pages:
                break
            page += 1
    by_code = {code: [] for code, _ in CME_TERM_SOFR.values()}
    for row in rows:
        code = (row.get("instrument") or {}).get("productCode")
        if code in by_code:
            by_code[code].append((row.get("businessDt"), row.get("sofrRt")))
    return {
        key: clean_points(by_code[code], start, end)
        for key, (code, _) in CME_TERM_SOFR.items()
    }


def parse_treasury_xml(document, field, start, end):
    ns = {"m": "http://schemas.microsoft.com/ado/2007/08/dataservices/metadata",
          "d": "http://schemas.microsoft.com/ado/2007/08/dataservices"}
    root = ET.fromstring(document)
    rows = [(p.findtext("d:NEW_DATE", namespaces=ns), p.findtext(f"d:{field}", namespaces=ns))
            for p in root.findall(".//m:properties", ns)]
    return clean_points(rows, start, end)


def breakeven_points(nominal, real):
    """Nominal minus real yields in percentage points, only on common dates."""
    real_by_day = {p["time"]: p["value"] for p in real}
    return [{"time": p["time"], "value": round(p["value"] - real_by_day[p["time"]], 6)}
            for p in nominal if p["time"] in real_by_day]


def ratio_points(numerator, denominator):
    """Numerator divided by denominator, only on common dates.

    Dates missing on either side are skipped rather than filled, matching
    the snapshot-wide no-forward-fill basis.
    """
    den_by_day = {p["time"]: p["value"] for p in denominator}
    return [{"time": p["time"], "value": round(p["value"] / den_by_day[p["time"]], 6)}
            for p in numerator
            if p["time"] in den_by_day and den_by_day[p["time"]]]


def treasury_archive_candidates(kind, year):
    """Archive CSV URLs for one rate kind and year, single-year file first."""
    base = TREASURY_ARCHIVE_FILE[kind]
    names = [f"{base}-{year}.csv"]
    for lo, hi in TREASURY_ARCHIVE_RANGES[kind]:
        if lo <= year <= hi:
            names.append(f"{base}-{lo}-{hi}.csv")
    return [f"{TREASURY_ARCHIVE_BASE}/{name}" for name in names]


def parse_treasury_archive_csv(document, field_by_column):
    """Archive/current-month CSV: Date MM/DD/YYYY, tenor columns by header.

    Returns raw (day, value) rows per field; the caller runs clean_points
    once over the merged rows (which dedups across rungs and trims the
    window), so this parser must not pre-clean. Headers are matched
    case-insensitively: single-year archives use 'Date' / '2 Yr', range
    archives use 'date' / '2 yr'.
    """
    grouped = {field: [] for field in field_by_column}
    reader = csv.DictReader(io.StringIO(document))
    wanted = {column.lower(): field for field, column in field_by_column.items()}
    for row in reader:
        lowered = {(k or "").strip().lower(): v for k, v in row.items()}
        day = (lowered.get("date") or "").strip()
        for column_lower, field in wanted.items():
            grouped[field].append((day, lowered.get(column_lower)))
    return grouped


def parse_treasury_current_json(payload, field_by_column):
    """api/rates/<kind>/current.json: a single latest-day 'current' object.

    Returns raw (day, value) rows per field; see parse_treasury_archive_csv.
    """
    current = payload.get("current") or {}
    day = (current.get("Date") or "").strip()
    return {field: [(day, current.get(column))]
            for field, column in field_by_column.items()}


def parse_treasury_static_xml(document, fields):
    """Static yield.xml / real_yield.xml (QR_BC_CM / QR_TIPS_R-EBB).

    <G_NEW_DATE> blocks; nominal dates are NEW_DATE (MM-DD-YYYY), real
    dates are TIPS_CURVE_DATE (DD-MON-YY). Field tags (BC_*/TC_*) sit in
    nested G_BC_CAT / G_TC_5YEAR groups. Returns raw (day, value) rows.
    """
    grouped = {field: [] for field in fields}
    root = ET.fromstring(document)
    for node in root.iter("G_NEW_DATE"):
        raw = ""
        for tag in ("NEW_DATE", "TIPS_CURVE_DATE"):
            el = node.find(tag)
            if el is not None and (el.text or "").strip():
                raw = el.text.strip()
                break
        day = None
        for fmt in ("%m-%d-%Y", "%d-%b-%y"):
            try:
                day = datetime.strptime(raw, fmt).date().isoformat()
                break
            except ValueError:
                continue
        if day is None:
            continue
        for field in fields:
            el = node.find(f".//{field}")
            if el is not None and (el.text or "").strip():
                grouped[field].append((day, el.text.strip()))
    return grouped


def fetch_treasury_rates(start, end):
    """Official keyless Treasury rates; replace whole histories, never splice sources.

    Ladder per rate kind (nominal / real): per-year archive CSVs, then the
    current-month CSV, then /api/rates current.json, then the static
    yield.xml / real_yield.xml — all from home.treasury.gov. A failed
    year/file only loses that file (warned per file); the call raises only
    if a whole kind comes back empty, so the caller can fall back to FRED
    or cached history with an explicit warning instead of a silent freeze.
    """
    kinds = {}
    for kind, field in sorted(set(TREASURY_RATE_FIELDS.values())):
        kinds.setdefault(kind, set()).add(field)
    grouped = {field: [] for _, field in TREASURY_RATE_FIELDS.values()}

    def fetch_archive(kind, year):
        with http_session() as session:
            for url in treasury_archive_candidates(kind, year):
                response = session.get(url, timeout=(10, 35))
                if response.status_code == 404:
                    continue
                if response.status_code != 200:
                    raise RuntimeError(f"Treasury archive HTTP {response.status_code} ({url})")
                parsed = parse_treasury_archive_csv(
                    response.text, TREASURY_ARCHIVE_COLUMNS[kind])
                if not any(rows for rows in parsed.values()):
                    raise RuntimeError(f"Treasury archive {url} parsed to zero rows")
                return parsed
        raise RuntimeError(f"Treasury archive {kind} {year} not found")

    tasks = [(kind, year) for kind in kinds
             for year in range(start.year, (end - timedelta(days=1)).year + 1)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(fetch_archive, kind, year): (kind, year)
                   for kind, year in tasks}
        for future in as_completed(futures):
            kind, year = futures[future]
            try:
                parsed = future.result()
            except Exception as exc:
                print(f"::warning::Treasury archive {kind} {year} failed "
                      f"({type(exc).__name__}: {exc}); keeping other years")
                continue
            for field, points in parsed.items():
                grouped[field].extend(points)

    # Top-up rungs: freshest rows first (archives can lag by a day).
    for kind, fields in kinds.items():
        columns = TREASURY_ARCHIVE_COLUMNS[kind]
        slug = TREASURY_CURRENT_MONTH_SLUG[kind]
        url = f"{TREASURY_CURRENT_MONTH_BASE}/{slug}/csv/current-month.csv"
        try:
            with http_session() as session:
                response = session.get(url, timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"Treasury current-month HTTP {response.status_code}")
            parsed = parse_treasury_archive_csv(response.text, columns)
            for field, rows in parsed.items():
                grouped[field].extend(rows)
            last = parsed[sorted(fields)[0]]
            print(f"Treasury {kind} current-month CSV ok "
                  f"(last {max((day for day, _ in last if day), default='?')})")
        except Exception as exc:
            print(f"::warning::Treasury current-month {kind} failed ({type(exc).__name__})")
        try:
            with http_session() as session:
                response = session.get(f"{TREASURY_API_BASE}/{kind}/current.json",
                                       timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"Treasury current.json HTTP {response.status_code}")
            parsed = parse_treasury_current_json(response.json(), columns)
            for field, rows in parsed.items():
                grouped[field].extend(rows)
        except Exception as exc:
            print(f"::warning::Treasury current.json {kind} failed ({type(exc).__name__})")
        try:
            with http_session() as session:
                response = session.get(TREASURY_STATIC_XML[kind], timeout=(10, 35))
            if response.status_code != 200:
                raise RuntimeError(f"Treasury static XML HTTP {response.status_code}")
            parsed = parse_treasury_static_xml(response.content, sorted(fields))
            for field, rows in parsed.items():
                grouped[field].extend(rows)
        except Exception as exc:
            print(f"::warning::Treasury static XML {kind} failed ({type(exc).__name__})")

    result = {
        key: clean_points(grouped[field], start, end)
        for key, (_, field) in TREASURY_RATE_FIELDS.items()
    }
    empty_kinds = [kind for kind, fields in kinds.items()
                   if not any(result[key] for key, (_, field) in TREASURY_RATE_FIELDS.items()
                              if field in fields)]
    if empty_kinds:
        raise RuntimeError(f"Treasury returned no observations for {', '.join(empty_kinds)}")
    result["breakeven10y"] = breakeven_points(result["us10y"], result["real10y"])
    return result


def fetch_china10y(start: date, end: date):
    """Daily ChinaBond sovereign 10Y curve; query in windows shorter than a year."""
    rows = []
    cursor = start
    with http_session() as session:
        while cursor < end:
            stop = min(cursor + timedelta(days=300), end)
            response = session.get(
                "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery",
                params={"startDate": cursor.isoformat(),
                        "endDate": (stop - timedelta(days=1)).isoformat(),
                        "gjqx": "0", "qxId": "ycqx", "locale": "cn_ZH"},
                timeout=(10, 35),
            )
            if response.status_code != 200:
                raise RuntimeError(f"ChinaBond HTTP {response.status_code}")
            response.encoding = "utf-8"
            tables = pd.read_html(io.StringIO(response.text), header=0)
            matched = False
            for table in tables:
                if {"曲线名称", "日期", "10年"}.issubset(table.columns):
                    selected = table[table["曲线名称"].astype(str).str.strip() == "中债国债收益率曲线"]
                    rows.extend(zip(selected["日期"], selected["10年"]))
                    matched = True
            if not matched:
                raise RuntimeError("ChinaBond response schema changed")
            cursor = stop
    return clean_points(rows, start, end)


def fetch_yahoo(start: date, end: date):
    symbols = [spec[0] for spec in YAHOO.values()]
    # Optional ASCII certificate path for curl on Windows with a Unicode venv path.
    session = None
    if os.getenv("YFINANCE_CA_BUNDLE"):
        from curl_cffi.requests import Session
        session = Session(impersonate="chrome", verify=os.environ["YFINANCE_CA_BUNDLE"])
    # Explicitly adjusted closes for splits/dividends; end excludes unfinished days.
    frame = yf.download(symbols, start=start.isoformat(), end=end.isoformat(),
                        auto_adjust=True, group_by="ticker", threads=False, session=session,
                        progress=False, timeout=25, multi_level_index=True)
    result = {}
    for key, (symbol, _, _) in YAHOO.items():
        try:
            result[key] = clean_points(frame[symbol]["Close"].items(), start, end)
        except (KeyError, TypeError):
            result[key] = []
        if not result[key]:
            for attempt in range(2):
                try:
                    retry = yf.download(symbol, start=start.isoformat(), end=end.isoformat(),
                                        auto_adjust=True, progress=False, threads=False,
                                        timeout=25, multi_level_index=False, session=session)
                    result[key] = clean_points(retry["Close"].items(), start, end)
                    if result[key]:
                        break
                except Exception:
                    pass
                time.sleep(attempt + 1)
    return result


# The ratio panel (02) is the one place that wants more than the standard
# window: its components are re-downloaded from this floor so each ratio
# spans everything the source offers (GC=F/SI=F from 2000-08, BTC-USD from
# 2014-09). Display series for the same symbols keep the standard window.
RATIO_HISTORY_START = date(2000, 1, 1)


def fetch_yahoo_ratio_history(end: date):
    """Long-history adjusted closes for the ratio components only.

    Same tickers and adjusted-close basis as fetch_yahoo, downloaded per
    symbol with the same retry shape. A symbol that fails or returns
    nothing maps to an empty list; the caller then retains the prior
    ratio via make_series instead of erasing history.
    """
    session = None
    if os.getenv("YFINANCE_CA_BUNDLE"):
        from curl_cffi.requests import Session
        session = Session(impersonate="chrome", verify=os.environ["YFINANCE_CA_BUNDLE"])
    result = {}
    for key in ("btc", "gold", "silver", "hui"):
        symbol = YAHOO[key][0]
        points = []
        for attempt in range(2):
            try:
                frame = yf.download(symbol, start=RATIO_HISTORY_START.isoformat(),
                                    end=end.isoformat(), auto_adjust=True,
                                    progress=False, threads=False, timeout=25,
                                    multi_level_index=False, session=session)
                points = clean_points(frame["Close"].items(), RATIO_HISTORY_START, end)
                if points:
                    break
            except Exception:
                pass
            time.sleep(attempt + 1)
        result[key] = points
    return result


def make_series(meta, points, old, start, end, error=None):
    previous = clean_points(((p["time"], p["value"]) for p in old.get("data", [])), start, end)
    # Regressive/short responses are outages, not permission to erase history.
    if points and previous and (points[-1]["time"] < previous[-1]["time"] or
                               len(points) < len(previous) * 0.8):
        error, points = "上游返回不完整，保留上次有效数据", []
    if points:
        status = "ok"
    else:
        points = previous
        status = "cached" if points else "unavailable"
        if previous:
            # Cached values retain the provenance of the source that produced them.
            meta = {**meta, **{k: old[k] for k in ["source", "source_url", "symbol", "note"] if k in old}}
    last_date = points[-1]["time"] if points else None
    stale = False
    if last_date:
        last_day = date.fromisoformat(last_date)
        if "stale_business_days" in meta:
            missing_business_days = sum(
                (last_day + timedelta(days=offset)).weekday() < 5
                for offset in range(1, (end - last_day).days)
            )
            stale = missing_business_days > meta["stale_business_days"]
        else:
            stale = (end - last_day).days > meta.get("stale_days", 7)
    return {**meta, "status": status, "stale": stale, "last_date": last_date,
            "message": error if status != "ok" else None, "data": points}


def build_macro_ois_series(stat_id, tenor, old, end):
    """Build one MacroMicro OIS tenor series.

    The licensed API is attempted on every run.  A successful fetch is
    merged into the retained history by date (fresh source wins, missing
    dates filled).  When the API is unavailable the retained series is
    carried verbatim: routing it through make_series would re-clean the
    retained history against the download window and erase same-day
    points appended by the daily MacroMicro readout, which is exactly
    how the readout's 2026-12-01 observations were rolled back to
    2026-11-06 by the 2026-12-01 evening run.
    """
    old = old or {}
    meta = {
        "name": f"美国 OIS {tenor}", "symbol": f"MacroMicro {stat_id}", "unit": "%",
        "frequency": "daily", "source": "MacroMicro",
        "source_url": f"https://en.macromicro.me/series/{stat_id}",
        "stale_business_days": 2,
        "note": "即期起息 OIS 固定端利率；MacroMicro 授权接口。它不是 1Y1Y 远期利率。",
    }
    try:
        points, error = fetch_macromicro_series(stat_id, MACROMICRO_OIS_START, end), None
    except Exception as exc:
        points, error = [], f"MacroMicro OIS 暂不可用（{type(exc).__name__}）"
    if not points:
        if old.get("data"):
            return old
        return make_series(meta, [], old, MACROMICRO_OIS_START, end,
                           error or "MacroMicro OIS 无有效观测")
    if old.get("data"):
        points = merge_series_points(old["data"], points, MACROMICRO_OIS_START, end)
    return make_series(meta, points, old, MACROMICRO_OIS_START, end,
                       error or "MacroMicro OIS 无有效观测")


def scale_points(points, multiplier):
    return [{"time": point["time"], "value": round(point["value"] * multiplier, 6)} for point in points]


def build_european_bonds(core_series, previous, start: date, end: date):
    old_series = previous.get("series", {})
    european = {}

    print("Fetching public European government bond curves...", flush=True)
    public_curves, public_errors = fetch_public_european_curves(start, end)
    macromicro_enabled = bool(os.getenv("MACROMICRO_API_KEY"))

    def fetch_macromicro(item):
        key, (stat_id, country, tenor) = item
        try:
            return key, fetch_macromicro_series(stat_id, start, end), None
        except Exception as exc:
            return key, [], f"MacroMicro 暂不可用（{type(exc).__name__}）"

    licensed_items = [(key, spec) for key, spec in MACROMICRO_EUROPEAN_BONDS.items()
                      if key not in public_curves and macromicro_enabled]
    if licensed_items:
        print("Fetching licensed European government bond gaps...", flush=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            licensed_results = {key: (points, error)
                                for key, points, error in pool.map(fetch_macromicro, licensed_items)}
    else:
        licensed_results = {}

    for key, (stat_id, country, tenor) in MACROMICRO_EUROPEAN_BONDS.items():
        public = public_curves.get(key)
        if public:
            points, error = public["points"], None
            source, source_url, note = public["source"], public["source_url"], public["note"]
            symbol = f"official:{key}"
        elif key in licensed_results:
            points, error = licensed_results[key]
            source, source_url = "MacroMicro 授权接口", f"https://en.macromicro.me/series/{stat_id}"
            note = "滚动基准国债收益率；不对休市日或缺失观测前向填充。"
            symbol = f"MacroMicro {stat_id}"
        else:
            points = []
            error = public_errors.get(key[:2], "暂无可自动读取且允许再发布的官方公开序列")
            source, source_url = "官方公开源待补", ""
            note = "该期限暂缺可稳定自动读取的官方公开时间序列；不以抓取或合成值补齐。"
            symbol = f"official:{key}:unavailable"
        european[key] = make_series({
            "name": f"{country} {tenor} 国债收益率", "symbol": symbol,
            "unit": "%", "frequency": "daily", "source": source,
            "source_url": source_url,
            "stale_business_days": 2,
            "note": note,
        }, points, old_series.get(key, {}), start, end, error or f"{source}无有效观测")

    official_specs = {
        "gr_1y": (fetch_greece_1y_auctions, {
            "name": "希腊 1Y 国库券拍卖收益率", "symbol": "52-week T-bill auction",
            "unit": "%", "frequency": "event", "display": "markers",
            "source": "希腊财政部", "source_url": GREECE_DEBT_URL, "stale_days": 140,
            "note": "52 周国库券真实拍卖收益率；仅在拍卖日显示离散标记，不连线、不插值。",
        }),
        "gr_30y": (fetch_greece_30y_monthly, {
            "name": "希腊 30Y 国债基准收益率（月均）", "symbol": "GGB 30Y monthly average",
            "unit": "%", "frequency": "monthly", "source": "希腊央行",
            "source_url": GREECE_SECURITIES_URL, "stale_days": 45,
            "note": "希腊央行公开的 30Y 基准国债月均收益率；月频，不插值。",
        }),
        "eu_aaa_10y": (fetch_ecb_aaa_10y, {
            "name": "欧元区 AAA 10Y 平价收益率", "symbol": "YC.B.U2.EUR.4F.G_N_A.SV_C_YM.PY_10Y",
            "unit": "%", "frequency": "daily", "source": "ECB Data Portal",
            "source_url": "https://data.ecb.europa.eu/data/datasets/YC/YC.B.U2.EUR.4F.G_N_A.SV_C_YM.PY_10Y",
            "stale_business_days": 2,
            "note": "欧元区 AAA 评级中央政府债券收益率曲线的 10Y 平价收益率。",
        }),
    }
    for key, (fetcher, meta) in official_specs.items():
        try:
            points, error = fetcher(start, end), None
        except Exception as exc:
            points, error = [], f"{meta['source']}暂不可用（{type(exc).__name__}）"
        european[key] = make_series(meta, points, old_series.get(key, {}), start, end,
                                    error or f"{meta['source']}无有效观测")

    old_spreads = previous.get("spreads", {})
    spread_specs = {
        "fr_de_10y": ("法国10Y − 德国10Y", european["fr_10y"], european["de_10y"], False),
        "it_de_10y": ("意大利10Y − 德国10Y", european["it_10y"], european["de_10y"], False),
        "gr_de_10y": ("希腊10Y − 德国10Y", european["gr_10y"], european["de_10y"], False),
        "es_de_10y": ("西班牙10Y − 德国10Y", european["es_10y"], european["de_10y"], False),
        "us_eu_aaa_10y": ("美国10Y − 欧元区AAA 10Y", core_series["us10y"], european["eu_aaa_10y"], True),
    }
    spreads = {}
    for key, (name, left, right, cross_market) in spread_specs.items():
        points = spread_points(left.get("data", []), right.get("data", []))
        source_error = None if points else "两侧序列没有共同观测日期"
        spreads[key] = make_series({
            "name": name, "symbol": key, "unit": "bp", "frequency": "daily",
            "source": f"{left.get('source', '—')} / {right.get('source', '—')}",
            "source_url": left.get("source_url") or right.get("source_url"),
            "stale_business_days": 3, "cross_market": cross_market,
            "note": ("跨市场利率差，不代表主权信用利差；" if cross_market else "相对德国基准的名义收益率利差；")
                    + "仅按共同观测日期计算 (A−B)×100，不前向填充。",
        }, points, old_spreads.get(key, {}), start, end, source_error)
        degraded_sources = [item for item in (left, right) if item.get("status") != "ok" or item.get("stale")]
        if degraded_sources and spreads[key]["data"]:
            spreads[key]["status"] = "cached"
            spreads[key]["stale"] = any(item.get("stale") for item in degraded_sources)
            spreads[key]["message"] = "至少一侧使用缓存或延迟观测；利差仍只按共同日期计算"

    all_items = {**european, **spreads}
    issues = [key for key, item in all_items.items() if item["status"] != "ok" or item["stale"]]
    dated = [item["last_date"] for item in all_items.values() if item.get("last_date")]
    available = sum(bool(item.get("data")) for item in all_items.values())
    return {
        "state": "success" if not issues else "partial" if available else "unavailable",
        "as_of": max(dated) if dated else None,
        "series": european, "spreads": spreads, "issues": issues,
        "methodology": {
            "alignment": "仅取双方共同观测日期；不前向填充、不插值，允许负值",
            "spread_formula": "(A收益率 − B收益率) × 100 bp",
            "history_days": (end - start).days,
        },
    }


def fetch_ofr_series(mnemonic: str, start: date, end: date):
    """Read one published OFR STFM series without filling disclosure-related gaps."""
    with http_session() as session:
        response = session.get(f"{OFR_BASE}/series/full", params={"mnemonic": mnemonic}, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"OFR HTTP {response.status_code}")
        payload = response.json()
    rows = payload.get(mnemonic, {}).get("timeseries", {}).get("aggregation", [])
    return clean_points(rows, start, end)


def fetch_tbill_events(start: date, end: date):
    """Net bill issuance events from official Treasury auction results.

    A bill's offering amount is added on issue date and removed on maturity date.
    This is a transparent net-supply proxy, not a claim about all outstanding debt.
    """
    query_start = start - timedelta(days=400)
    endpoint = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
    with http_session() as session:
        response = session.get(endpoint, params={
            "filter": f"security_type:eq:Bill,issue_date:gte:{query_start.isoformat()},issue_date:lte:{end.isoformat()}",
            "fields": "issue_date,maturity_date,offering_amt",
            "sort": "issue_date", "page[size]": 10000,
        }, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"Treasury auctions HTTP {response.status_code}")
        rows = response.json().get("data", [])
    events = defaultdict(float)
    for row in rows:
        try:
            issue, maturity, amount = row["issue_date"], row["maturity_date"], float(row["offering_amt"])
            events[issue] += amount
            events[maturity] -= amount
        except (KeyError, TypeError, ValueError):
            continue
    return clean_points(events.items(), start, end)


def fetch_cme_sr3_forward(start: date, end: date):
    """Derive a 1Y1Y SOFR proxy from a reviewed CME SR3 settlement feed.

    CME's historical-settlement API is entitlement-gated, so the deployment may
    set ``CME_SR3_FORWARD_URL`` to a reviewed public export.  Each raw row must
    identify its observation day, the SOFR reference-period start/end, and its
    quarterly SR3 settlement.  We weight ``100 - settlement`` only by the days
    overlapping the 13th--24th months after that observation day.  A pre-derived
    ``time``/``value`` feed is retained for backwards-compatible reviewed feeds.
    No other interest-rate series is ever substituted.
    """
    url = os.getenv("CME_SR3_FORWARD_URL")
    if not url:
        raise RuntimeError("未配置可验证的 CME SR3 远期结算源")
    with http_session() as session:
        response = session.get(url, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"CME forward feed HTTP {response.status_code}")
        payload = response.json()
    rows = payload.get("data", payload.get("contracts", [])) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise RuntimeError("CME forward feed 格式无效")
    if rows and all("value" in row for row in rows):
        return clean_points(((row.get("time"), row.get("value")) for row in rows), start, end)

    grouped = defaultdict(list)
    for row in rows:
        try:
            observed = row.get("time") or row.get("observation_date") or row.get("trade_date")
            period_start = row.get("reference_start") or row.get("period_start")
            period_end = row.get("reference_end") or row.get("period_end")
            settlement = float(row.get("settlement", row.get("settle")))
            observed_day = date.fromisoformat(observed[:10])
            start_day, end_day = date.fromisoformat(period_start[:10]), date.fromisoformat(period_end[:10])
            if end_day <= start_day or not 0 < settlement < 100:
                continue
            grouped[observed_day].append((start_day, end_day, settlement))
        except (AttributeError, TypeError, ValueError):
            continue
    points = []
    for observed_day, contracts in grouped.items():
        window_start, window_end = observed_day + timedelta(days=365), observed_day + timedelta(days=730)
        weighted_rate = weight = 0
        for contract_start, contract_end, settlement in contracts:
            overlap = max(0, (min(contract_end, window_end) - max(contract_start, window_start)).days)
            weighted_rate += overlap * (100 - settlement)
            weight += overlap
        if weight >= 330:
            points.append({"time": observed_day.isoformat(), "value": weighted_rate / weight})
    if not points:
        raise RuntimeError("CME SR3 结算源缺少可推导的季度合约")
    return clean_points(((point["time"], point["value"]) for point in points), start, end)


def third_wednesday(year: int, month: int):
    """Return the third Wednesday used by CME quarterly SR3 reference periods."""
    first = date(year, month, 1)
    return first + timedelta(days=(2 - first.weekday()) % 7 + 14)


def add_months(day: date, months: int):
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def derive_sr3_1y1y(contract_points, start: date, end: date):
    """Weight quarterly implied rates over the window one to two years forward."""
    grouped = defaultdict(list)
    for contract_start, contract_end, points in contract_points:
        for point in points:
            grouped[date.fromisoformat(point["time"])].append(
                (contract_start, contract_end, 100 - point["value"]))

    output = []
    for observed_day, contracts in grouped.items():
        window_start = pd.Timestamp(observed_day) + pd.DateOffset(years=1)
        window_end = pd.Timestamp(observed_day) + pd.DateOffset(years=2)
        window_start, window_end = window_start.date(), window_end.date()
        weighted_rate = weight = 0
        for contract_start, contract_end, implied_rate in contracts:
            overlap = max(0, (min(contract_end, window_end) - max(contract_start, window_start)).days)
            weighted_rate += overlap * implied_rate
            weight += overlap
        # A missing quarterly leg can materially distort the result. Require at
        # least 330 days of the 1Y1Y window before publishing a proxy value.
        if weight >= 330:
            output.append((observed_day, weighted_rate / weight))
    return clean_points(output, start, end)


def fetch_yahoo_sr3_forward(start: date, end: date):
    """Free fallback: derive 1Y1Y from delayed Yahoo Finance CME SR3 quotes.

    Yahoo removes some expired contracts, so this source backfills only the
    period supported by contracts that remain listed. Cached observations are
    retained by ``make_series`` and build a longer history over time.
    """
    month_codes = {3: "H", 6: "M", 9: "U", 12: "Z"}
    contracts = []
    # Yahoo exposes only the current daily bar for many individual SR3 symbols.
    # Request the five or six legs around today's 1Y1Y window, then retain each
    # derived observation in our own snapshot instead of probing expired symbols.
    expected_day = end
    target_start = (pd.Timestamp(expected_day) + pd.DateOffset(years=1)).date()
    target_end = (pd.Timestamp(expected_day) + pd.DateOffset(years=2)).date()
    for year in range(target_start.year - 1, target_end.year + 2):
        for month, code in month_codes.items():
            reference_start = third_wednesday(year, month)
            next_quarter = add_months(reference_start, 3)
            reference_end = third_wednesday(next_quarter.year, next_quarter.month)
            if reference_end <= target_start or reference_start >= target_end:
                continue
            contracts.append((f"SR3{code}{year % 100:02d}.CME", reference_start, reference_end))

    period1 = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
    quote_end = end + timedelta(days=1)
    period2 = int(datetime(quote_end.year, quote_end.month, quote_end.day, tzinfo=timezone.utc).timestamp())

    def fetch_contract(item):
        symbol, reference_start, reference_end = item
        try:
            with http_session() as session:
                response = session.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
                    params={"period1": period1, "period2": period2, "interval": "1d", "events": "history"},
                    timeout=(10, 35),
                )
                if response.status_code != 200:
                    return reference_start, reference_end, []
                chart = response.json().get("chart", {})
        except (requests.RequestException, ValueError, TypeError):
            return reference_start, reference_end, []
        result = chart.get("result") or []
        if not result:
            return reference_start, reference_end, []
        payload = result[0]
        timestamps = payload.get("timestamp") or []
        quotes = (payload.get("indicators", {}).get("quote") or [{}])[0]
        closes = quotes.get("close") or []
        rows = []
        for timestamp, value in zip(timestamps, closes):
            if value is not None and 0 < float(value) < 100:
                rows.append((datetime.fromtimestamp(timestamp, timezone.utc).date(), value))
        return reference_start, reference_end, clean_points(rows, start, quote_end)

    with ThreadPoolExecutor(max_workers=4) as pool:
        contract_points = list(pool.map(fetch_contract, contracts))
    points = derive_sr3_1y1y(contract_points, start, quote_end)
    if not points:
        raise RuntimeError("Yahoo SR3 行情不足以覆盖完整 1Y1Y 窗口")
    return points


def fetch_acm_10y_term_premium(start: date, end: date):
    """New York Fed ACM 10Y term-premium reference series (monthly download)."""
    url = "https://www.newyorkfed.org/medialibrary/media/research/data_indicators/acmPlot_data.csv"
    with http_session() as session:
        response = session.get(url, timeout=(10, 35))
        if response.status_code != 200:
            raise RuntimeError(f"New York Fed ACM HTTP {response.status_code}")
        reader = csv.DictReader(io.StringIO(response.text))
        rows = [(row.get("RunDates"), row.get("TERMYld")) for row in reader]
    return clean_points(rows, start, end)


def point_in_window(series, start: date, end: date):
    candidates = [point for point in series.get("data", [])
                  if start.isoformat() <= point["time"] <= end.isoformat()]
    return candidates[-1] if candidates else None


def week_key(day: date):
    year, week, _ = day.isocalendar()
    return f"{year}-{week:02d}"


def score_q(on_rrp, reserves, reserve_change, balance_sheet_shrinking):
    if None in (on_rrp, reserves, reserve_change):
        return None, None
    rrp_points = 18 if on_rrp >= 1 else 14 if on_rrp >= .5 else 9 if on_rrp >= .3 else 4
    reserve_points = 18 if reserves >= 3.3 else 15 if reserves >= 3 else 10 if reserves >= 2.8 else 5
    change_points = 14 if reserve_change >= .05 else 10 if reserve_change >= 0 else 6 if reserve_change >= -.05 else 2
    adjustment = -3 if balance_sheet_shrinking else 0
    return rrp_points + reserve_points + change_points + adjustment, {
        "on_rrp": rrp_points, "reserves": reserve_points, "reserve_change": change_points,
        "balance_sheet_adjustment": adjustment,
    }


def score_p(curve, ois, tips):
    if None in (curve, ois, tips):
        return None, None
    curve_points = 14 if curve > 60 else 11 if curve >= 20 else 6 if curve >= -10 else 3
    ois_points = 9 if ois <= 3.5 else 7 if ois <= 3.7 else 5 if ois <= 4 else 3
    tips_points = 12 if tips < 1.5 else 10 if tips < 1.8 else 7 if tips < 2 else 3
    return curve_points + ois_points + tips_points, {"curve": curve_points, "ois": ois_points, "tips": tips_points}


def score_g(sofr_iorb, repo, tbill):
    if None in (sofr_iorb, repo, tbill):
        return None, None
    spread_points = 10 if sofr_iorb < 0 else 8 if sofr_iorb <= 2 else 5 if sofr_iorb <= 5 else 2
    repo_points = {1: 3, 2: 2, 3: 1}[repo]
    bill_points = {1: 2, 2: 1}[tbill]
    return spread_points + repo_points + bill_points, {"sofr_iorb": spread_points, "repo": repo_points, "tbill": bill_points}


def status_for_score(total):
    if total is None:
        return "待核验"
    if total >= 80:
        return "🟢宽松"
    if total >= 60:
        return "🟡中性偏宽"
    if total >= 40:
        return "🟠脆弱过渡"
    return "🔴缺氧紧缩"


def trend_tag(value, previous, neutral=0.01):
    if value is None or previous is None:
        return "待核验"
    change = value - previous
    if change > neutral:
        return "回升"
    if change < -neutral:
        return "续降"
    return "持平"


def repo_structure(repo, as_of: date):
    """Classify rolling ten-business-day tenor and venue structure."""
    keys = list(OFR_REPO)
    by_date = {key: {p["time"]: p["value"] for p in repo[key]["data"]} for key in keys}
    common = sorted(set.intersection(*(set(points) for points in by_date.values())) if by_date else set())
    common = [day for day in common if day <= as_of.isoformat()]
    if len(common) < 20 or (as_of - date.fromisoformat(common[-1])).days > 14:
        return None, None
    current, prior = common[-10:], common[-20:-10]

    def shares(days):
        total = sum(sum(by_date[key][day] for key in ("repo_dvp_total", "repo_gcf_total", "repo_tri_total")) for day in days)
        overnight = sum(sum(by_date[key][day] for key in (
            "repo_dvp_overnight", "repo_gcf_overnight", "repo_tri_overnight")) for day in days)
        term = total - overnight
        cleared = sum(sum(by_date[key][day] for key in ("repo_dvp_total", "repo_gcf_total")) for day in days)
        if total <= 0:
            return None, None
        return term / total, cleared / total

    current_term, current_cleared = shares(current)
    prior_term, prior_cleared = shares(prior)
    if None in (current_term, current_cleared, prior_term, prior_cleared):
        return None, None
    term_change, cleared_change = current_term - prior_term, current_cleared - prior_cleared
    if term_change >= .02:
        return 2, {"label": "定期增多", "term_share_change_bp": round(term_change * 10_000, 1),
                   "cleared_share_change_bp": round(cleared_change * 10_000, 1)}
    if abs(cleared_change) >= .05:
        return 3, {"label": "结构分化", "term_share_change_bp": round(term_change * 10_000, 1),
                   "cleared_share_change_bp": round(cleared_change * 10_000, 1)}
    return 1, {"label": "隔夜偏多", "term_share_change_bp": round(term_change * 10_000, 1),
               "cleared_share_change_bp": round(cleared_change * 10_000, 1)}


def tbill_structure(events, as_of: date):
    start = as_of - timedelta(days=14)
    value = sum(point["value"] for point in events.get("data", []) if start.isoformat() < point["time"] <= as_of.isoformat())
    return (2 if value >= 50_000_000_000 else 1), {"label": "强虹吸" if value >= 50_000_000_000 else "轻虹吸",
                                                     "net_issuance_t": round(value / 1_000_000_000_000, 4)}


KALSHI_API = "https://external-api-read.kalshi.com/trade-api/v2"
KALSHI_BUCKETS = [
    ("C26", "降息 >25bp"), ("C25", "降息 25bp"), ("H0", "维持不变"),
    ("H25", "加息 25bp"), ("H26", "加息 >25bp"),
]


def _kalshi_get(path: str):
    response = requests.get(
        KALSHI_API + path, timeout=30,
        headers={"User-Agent": "macro-dashboard daily snapshot"})
    response.raise_for_status()
    return response.json()


def _kalshi_bucket(market: dict, key: str, label: str) -> dict:
    bid = float(market.get("yes_bid_dollars") or 0)
    ask = float(market.get("yes_ask_dollars") or 0)
    volume_24h = float(market.get("volume_24h_fp") or 0)
    return {
        "key": key, "label": label, "ticker": market.get("ticker"),
        "bid": bid, "ask": ask, "mid": round((bid + ask) / 2, 4),
        "spread_cents": round((ask - bid) * 100, 1),
        "volume": float(market.get("volume_fp") or 0),
        "volume_24h": volume_24h,
        "open_interest": float(market.get("open_interest_fp") or 0),
        "low_liquidity": bool((ask - bid) > 0.05 or volume_24h < 1000),
    }


def fetch_kalshi_fed(previous_kalshi=None) -> dict:
    """Kalshi KXFEDDECISION: next two FOMC meetings, five mutually exclusive
    outcome buckets each. Probability = yes mid / sum of bucket mids
    (normalised; raw mids kept alongside). Prices embed fees and a risk
    premium, so this is a market-implied reading, not a true probability.
    Daily candlestick history (bid/ask close mids, normalised per day) is
    attached to the next meeting only. On failure the previous payload is
    kept with status=cached and its original fetched_at, so the panel can
    show staleness instead of silently reusing old values."""
    try:
        events = _kalshi_get(
            "/events?series_ticker=KXFEDDECISION&status=open"
            "&with_nested_markets=true&limit=20").get("events", [])
        events = [e for e in events if e.get("strike_date")]
        events.sort(key=lambda e: e["strike_date"])
        now = datetime.now(timezone.utc)
        meetings = []
        for index, event in enumerate(events[:2]):
            by_suffix = {}
            for market in event.get("markets", []):
                suffix = str(market.get("ticker", "")).rsplit("-", 1)[-1]
                by_suffix[suffix] = market
            buckets = [_kalshi_bucket(by_suffix[key], key, label)
                       for key, label in KALSHI_BUCKETS if key in by_suffix]
            if len(buckets) != len(KALSHI_BUCKETS):
                raise RuntimeError(
                    f"{event.get('event_ticker')}: expected 5 buckets, "
                    f"got {len(buckets)}")
            mid_sum = sum(b["mid"] for b in buckets)
            if mid_sum <= 0:
                raise RuntimeError(f"{event.get('event_ticker')}: mid sum 0")
            for bucket in buckets:
                bucket["prob"] = round(bucket["mid"] / mid_sum * 100, 2)
            meeting = {
                "event_ticker": event.get("event_ticker"),
                "meeting_date": str(event["strike_date"])[:10],
                "strike_time": event["strike_date"],
                "mid_sum": round(mid_sum, 4),
                "buckets": buckets,
            }
            if index == 0:
                meeting["history"] = _kalshi_history(buckets, now)
            meetings.append(meeting)
        if not meetings:
            raise RuntimeError("no open KXFEDDECISION events")
        return {
            "status": "ok", "message": None,
            "fetched_at": now.isoformat(timespec="seconds"),
            "series": "KXFEDDECISION",
            "source": "Kalshi 公开市场数据 API（免登录只读）",
            "source_url": "https://docs.kalshi.com/",
            "settlement_source": "Federal Reserve（federalreserve.gov）",
            "contract_terms_url":
                "https://assets.kalshi.com/contract_terms/FEDDECISION.pdf",
            "meetings": meetings,
        }
    except Exception as exc:  # keep prior values, visibly cached
        if previous_kalshi and previous_kalshi.get("meetings"):
            kept = dict(previous_kalshi)
            kept["status"] = "cached"
            kept["message"] = f"Kalshi 更新失败，沿用上期值：{exc}"
            return kept
        return {"status": "unavailable", "message": f"Kalshi 数据未接通：{exc}",
                "fetched_at": None, "series": "KXFEDDECISION", "meetings": []}


def _kalshi_history(buckets, now: datetime) -> dict:
    """Daily normalised probability history from candlestick bid/ask closes.
    Days missing any bucket are skipped, never filled."""
    start_ts = int(now.timestamp()) - 200 * 86400
    end_ts = int(now.timestamp())
    per_bucket = {}
    for bucket in buckets:
        candles = _kalshi_get(
            f"/series/KXFEDDECISION/markets/{bucket['ticker']}/candlesticks"
            f"?start_ts={start_ts}&end_ts={end_ts}&period_interval=1440"
        ).get("candlesticks", [])
        mids = {}
        for candle in candles:
            bid = (candle.get("yes_bid") or {}).get("close_dollars")
            ask = (candle.get("yes_ask") or {}).get("close_dollars")
            if bid is None or ask is None:
                continue
            day = datetime.fromtimestamp(
                candle["end_period_ts"], timezone.utc).date().isoformat()
            mids[day] = (float(bid) + float(ask)) / 2
        per_bucket[bucket["key"]] = mids
    common = sorted(set.intersection(
        *[set(mids) for mids in per_bucket.values()])) if per_bucket else []
    history = {key: [] for key in per_bucket}
    for day in common:
        total = sum(per_bucket[key][day] for key in per_bucket)
        if total <= 0:
            continue
        for key in per_bucket:
            history[key].append(
                {"time": day,
                 "value": round(per_bucket[key][day] / total * 100, 2)})
    return history


def build_liquidity_pqg(series, repo, tbill_events, end: date):
    """Create the eight weekly PQG rows, keeping unavailable inputs visibly unavailable."""
    weeks = []
    monday = end - timedelta(days=end.weekday())
    if end < monday + timedelta(days=3):
        monday -= timedelta(days=7)
    for offset in range(8):
        week_monday = monday - timedelta(days=7 * offset)
        week_thursday, week_friday = week_monday + timedelta(days=3), week_monday + timedelta(days=4)
        # Thursday/Friday is preferred; when an official daily release has not
        # posted yet, retain the most recent value earlier in the same week.
        daily = {key: point_in_window(item, week_thursday, week_friday) or point_in_window(item, week_monday, week_thursday - timedelta(days=1))
                 for key, item in series.items() if key != "fed_assets"}
        reserve = point_in_window(series["reserves"], week_monday, week_monday + timedelta(days=2))
        assets = point_in_window(series["fed_assets"], week_monday, week_monday + timedelta(days=2))
        anchor = max((point["time"] for point in daily.values() if point), default=reserve["time"] if reserve else None)
        if not anchor:
            continue
        weeks.append({"week": week_key(week_monday), "week_start": week_monday.isoformat(), "as_of": anchor,
                      "daily": daily, "reserves": reserve, "fed_assets": assets})
    weeks.reverse()
    output = []
    for index, row in enumerate(weeks):
        values = {key: point["value"] if point else None for key, point in row["daily"].items()}
        values["reserves"] = row["reserves"]["value"] if row["reserves"] else None
        values["fed_assets"] = row["fed_assets"]["value"] if row["fed_assets"] else None
        prior = output[-1]["metrics"] if output else {}
        reserve_change = values["reserves"] - prior["reserves"] if values["reserves"] is not None and prior.get("reserves") is not None else None
        assets = [candidate["fed_assets"]["value"] if candidate["fed_assets"] else None for candidate in weeks[max(0, index - 4):index + 1]]
        shrinking = len(assets) == 5 and all(a is not None for a in assets) and all(assets[i] < assets[i - 1] for i in range(1, 5))
        sofr_iorb = (values.get("sofr") - values.get("iorb")) * 100 if values.get("sofr") is not None and values.get("iorb") is not None else None
        repo_code, repo_details = repo_structure(repo, date.fromisoformat(row["as_of"]))
        tbill_code, tbill_details = tbill_structure(tbill_events, date.fromisoformat(row["as_of"]))
        q, q_breakdown = score_q(values.get("on_rrp"), values.get("reserves"), reserve_change, shrinking)
        p, p_breakdown = score_p(values.get("curve_2s10s"), values.get("ois_1y1y"), values.get("tips_10y"))
        g, g_breakdown = score_g(sofr_iorb, repo_code, tbill_code)
        total = q + p + g if None not in (q, p, g) else None
        metrics = {**values, "reserve_change": reserve_change, "sofr_iorb": sofr_iorb,
                   "repo": repo_code, "tbill": tbill_code}
        labels = {"on_rrp": trend_tag(values.get("on_rrp"), prior.get("on_rrp"), .01),
                  "reserves": trend_tag(values.get("reserves"), prior.get("reserves"), .01),
                  "curve_2s10s": trend_tag(values.get("curve_2s10s"), prior.get("curve_2s10s"), 2),
                  "ois_1y1y": trend_tag(values.get("ois_1y1y"), prior.get("ois_1y1y"), .01),
                  "tips_10y": trend_tag(values.get("tips_10y"), prior.get("tips_10y"), .01),
                  "sofr_iorb": trend_tag(sofr_iorb, prior.get("sofr_iorb"), .5),
                  "repo": repo_details["label"] if repo_details else "待核验",
                  "tbill": tbill_details["label"] if tbill_details else "待核验"}
        output.append({"week": row["week"], "as_of": row["as_of"], "metrics": metrics, "labels": labels,
                       "scores": {"q": q, "p": p, "g": g, "total": total, "status": status_for_score(total),
                                  "breakdown": {"q": q_breakdown, "p": p_breakdown, "g": g_breakdown}},
                       "signals": {"balance_sheet_shrinking": shrinking, "repo": repo_details, "tbill": tbill_details}})
    return output


def write_snapshot(path: Path, payload, previous):
    comparable = lambda x: {k: v for k, v in x.items() if k != "generated_at"}
    if comparable(previous) == comparable(payload):
        return False
    payload["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(encoded, encoding="utf-8")
    temporary.replace(path)
    return True


def window_end(now_utc: datetime) -> date:
    """Exclusive [start, end) download-window end.

    Source windows are end-exclusive, so a run before 00:00 UTC can never
    include that UTC day's rows. Before the US close that is correct (the
    day's candle is still unfinished), but from 21:30 UTC the US session is
    final in both DST regimes (close 21:00 UTC winter / 20:00 UTC summer):
    extend the window by one day so the completed session is captured the
    same evening instead of waiting for a post-midnight run. Sources only
    return published rows, so the wider window cannot fabricate values for
    series that have not released yet; make_series still guards against
    regressive responses.
    """
    end = now_utc.date()
    if now_utc.hour * 60 + now_utc.minute >= 21 * 60 + 30:
        end += timedelta(days=1)
    return end


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "data.json")
    parser.add_argument("--previous", type=Path, help="read the prior snapshot from a separate path before writing output")
    parser.add_argument("--days", type=int, default=1095)
    parser.add_argument("--skip-yahoo", action="store_true", help="keep the prior Yahoo series while refreshing non-Yahoo sources")
    parser.add_argument("--rates-only", action="store_true", help="refresh only the Rate Atlas inputs and preserve other sections")
    args = parser.parse_args()
    if args.days < 30:
        parser.error("--days must be at least 30")
    end = window_end(datetime.now(timezone.utc))
    start = end - timedelta(days=args.days)
    previous_path = args.previous or args.output
    previous = json.loads(previous_path.read_text(encoding="utf-8")) if previous_path.exists() else {}
    series = {}
    old = previous.get("series", {})
    yahoo = {}
    if args.skip_yahoo:
        print("Skipping Yahoo; retaining prior macro histories...", flush=True)
    else:
        print("Fetching Yahoo daily closes...", flush=True)
        try:
            yahoo = fetch_yahoo(start, end)
        except Exception as exc:
            print(f"::warning::Yahoo batch failed ({type(exc).__name__})")
    for key, (symbol, name, unit) in YAHOO.items():
        meta = {"name": name, "symbol": symbol, "unit": unit, "frequency": "daily",
                "source": "Yahoo Finance / yfinance", "stale_days": 1 if key in {"btc", "eth"} else 7,
                "source_url": f"https://finance.yahoo.com/quote/{symbol}/",
                "note": ("Cboe 黄金 ETF 波动率指数（GVZ，黄金版 VIX）：由 GLD 期权反推的未来 30 天预期波动率，年化%；日线收盘，来源 Yahoo Finance ^GVZ"
                         if key == "gvz" else
                         "NYSE Arca Gold BUGS 指数（未对冲金矿股价格指数，非 ETF、无费用与分红口径）；日线收盘，来源 Yahoo Finance ^HUI"
                         if key == "hui" else
                         "日线复权收盘；期货为连续近月合约，换月可能跳变" if key in {"oil", "gold", "silver"} else "日线复权收盘")}
        if key not in {"btc", "eth"}:
            meta["stale_business_days"] = 1
        series[key] = make_series(meta, yahoo.get(key, []), old.get(key, {}), start, end,
                                  "Yahoo 暂不可用")
    # Cross-market ratios derived from long-history component downloads
    # (fetch_yahoo_ratio_history), not from the windowed display series
    # above: each ratio spans the full history its components share. Under
    # --skip-yahoo the retained display series stand in, and make_series'
    # anti-regression guard then keeps the longer retained ratio rather
    # than shrinking it back to the display window.
    ratio_history = {}
    if args.skip_yahoo:
        ratio_history = {key: series[key]["data"] for key in ("btc", "gold", "silver", "hui")}
    else:
        print("Fetching Yahoo long history for ratios...", flush=True)
        try:
            ratio_history = fetch_yahoo_ratio_history(end)
        except Exception as exc:
            print(f"::warning::Yahoo ratio history failed ({type(exc).__name__})")
    ratio_specs = {
        "btc_xau": ("btc", "gold", {
            "name": "BTC/黄金", "symbol": "BTC-USD / GC=F", "unit": "盎司/BTC",
            "note": "BTC 日收盘 ÷ COMEX 黄金期货日收盘，仅取共同交易日；1 BTC 折合黄金盎司数"}),
        "xag_xau": ("silver", "gold", {
            "name": "银金比", "symbol": "SI=F / GC=F", "unit": "倍",
            "note": "COMEX 白银 ÷ 黄金期货日收盘（银金比），仅取共同交易日"}),
        "hui_xau": ("hui", "gold", {
            "name": "矿股/金价", "symbol": "^HUI / GC=F", "unit": "点/(USD/盎司)",
            "note": "NYSE Arca 黄金矿股指数 HUI ÷ COMEX 黄金期货日收盘，仅取共同交易日；矿股相对金价的强弱"}),
    }
    for key, (num_key, den_key, extra) in ratio_specs.items():
        meta = {**extra, "frequency": "daily",
                "source": "Yahoo Finance / yfinance（计算值）",
                "source_url": "https://finance.yahoo.com/quote/GC=F/",
                "stale_days": 7, "stale_business_days": 1}
        points = ratio_points(ratio_history.get(num_key, []),
                              ratio_history.get(den_key, []))
        entry = make_series(meta, points, old.get(key, {}), RATIO_HISTORY_START, end,
                            "成分序列无共同交易日")
        degraded = [k for k in (num_key, den_key) if not ratio_history.get(k)]
        if degraded and entry["data"] and entry["status"] == "ok":
            entry["status"] = "cached"
            entry["message"] = f"成分 {'/'.join(degraded)} 长历史暂不可用，比率沿用上次有效数据"
        series[key] = entry
    treasury = {}
    treasury_attempted = False
    # With no API key, Treasury's official feed avoids FRED CSV blocking of hosted runners.
    if not os.getenv("FRED_API_KEY"):
        treasury_attempted = True
        print("Fetching official Treasury nominal and real rates...", flush=True)
        try:
            treasury = fetch_treasury_rates(start, end)
        except Exception as exc:
            print(f"::warning::Treasury unavailable ({type(exc).__name__}); trying FRED")
    for key, (symbol, name) in FRED.items():
        error, points = None, []
        from_treasury = bool(treasury.get(key)) and not os.getenv("FRED_API_KEY")
        if from_treasury:
            points = treasury[key]
        else:
            try:
                points = fetch_fred_series(symbol, start, end)
            except Exception as exc:
                error = f"FRED 暂不可用（{type(exc).__name__}）"
        if not points:
            if not treasury_attempted:
                treasury_attempted = True
                try:
                    treasury = fetch_treasury_rates(start, end)
                except Exception as exc:
                    print(f"::warning::Treasury fallback failed ({type(exc).__name__})")
            points = treasury.get(key, [])
            from_treasury = bool(points)
        from_kw_official = False
        if key == "kw10y" and not points:
            try:
                points = fetch_kw_official(start, end)
                from_kw_official = bool(points)
                error = None
            except Exception as exc:
                error = f"Kim-Wright 官方数据暂不可用（{type(exc).__name__}）"
        meta = {"name": name, "symbol": symbol, "unit": "%", "frequency": "daily",
                "source": "FRED", "source_url": f"https://fred.stlouisfed.org/series/{symbol}",
                "note": "工作日发布；收益率单位为百分比"}
        if from_treasury:
            meta.update(source="美国财政部 / U.S. Treasury", source_url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve",
                        symbol={"us10y": "BC_10YEAR", "real10y": "TC_10YEAR", "breakeven10y": "BC_10YEAR - TC_10YEAR"}[key],
                        note="财政部 10Y 名义减实际收益率，仅取共同日期；非直接下载 FRED T10YIE" if key == "breakeven10y"
                        else "美国财政部官方日度 10Y 收益率，单位为百分比")
        elif from_kw_official:
            meta.update(source="Federal Reserve Board", source_url=KW_OFFICIAL_URL,
                        symbol="THREEFYTP1000.B",
                        note="Kim-Wright 三因子无套利期限结构模型；官方日频模型估计，可能修订")
        if from_treasury and old.get(key, {}).get("data"):
            # A degraded Treasury fetch (feed down, current year recovered
            # from the alternate formats) returns a truncated history that
            # make_series would veto wholesale; merge the retained
            # Treasury-sourced history in by date so the fresh tail lands.
            points = merge_series_points(old[key]["data"], points, start, end)
        series[key] = make_series(meta, points, old.get(key, {}), start, end, error or "FRED 无有效观测")

    print("Fetching Cleveland Fed inflation expectations...", flush=True)
    try:
        cleveland, cleveland_error = fetch_cleveland_expectations(start, end), None
    except Exception as exc:
        cleveland, cleveland_error = {}, f"Cleveland Fed 暂不可用（{type(exc).__name__}）"
        print(f"::warning::{cleveland_error}")
    rate_series = {**old, **series}
    rate_atlas = build_rate_atlas(
        rate_series, cleveland, previous.get("rate_atlas", {}), start, end)
    if cleveland_error and rate_atlas:
        rate_atlas.setdefault("errors", []).append(cleveland_error)
    if args.rates_only:
        payload = {**previous, "series": rate_series, "rate_atlas": rate_atlas}
        changed = write_snapshot(args.output, payload, previous)
        print(f"Rate Atlas snapshot {'updated' if changed else 'unchanged'}")
        return

    print("Fetching ChinaBond sovereign curve...", flush=True)
    try:
        points, error = fetch_china10y(start, end), None
    except Exception as exc:
        points, error = [], f"中债暂不可用（{type(exc).__name__}）"
    series["cn10y"] = make_series({"name": "中国 10Y 国债收益率", "symbol": "ChinaBond 10Y",
        "unit": "%", "frequency": "daily", "source": "中国债券信息网",
        "source_url": "https://yield.chinabond.com.cn/", "note": "中债国债收益率曲线，10 年期限"},
        points, old.get("cn10y", {}), start, end, error or "中债无有效观测")

    european_bonds = build_european_bonds(
        series, previous.get("european_bonds", {}), start, end)

    # Dollar liquidity PQG. These inputs are independent of the macro panels so
    # a delayed source never overwrites a previously valid liquidity snapshot.
    liquidity_old = previous.get("liquidity_pqg", {}).get("series", {})
    liquidity_series = {}
    print("Fetching dollar liquidity PQG inputs...", flush=True)

    # Official non-FRED fallbacks, prefetched once.  Each bundle is isolated:
    # a failed bundle only loses its own series, which then keep their cache
    # and are flagged by the freshness audit below instead of freezing quietly.
    liquidity_fallbacks = {}

    def _add_fallback(key, raw_points, **meta_override):
        if raw_points:
            liquidity_fallbacks[key] = (raw_points, meta_override)

    try:
        sofr_records = fetch_nyfed_ref_rates("secured/sofr", start, end)
        _add_fallback("sofr",
                      [(row["effectiveDate"], row["percentRate"]) for row in sofr_records],
                      source="New York Fed / 纽约联储",
                      source_url="https://www.newyorkfed.org/markets/reference-rates/sofr",
                      note="纽约联储官方参考利率（FRED SOFR 的原始发布方）；FRED 不可用时自动切换")
    except Exception as exc:
        print(f"::warning::NY Fed SOFR fallback unavailable ({type(exc).__name__})")
    try:
        effr_records = fetch_nyfed_ref_rates(
            "unsecured/effr", start - timedelta(days=45), end)
        _add_fallback("iorb", derive_iorb_points(effr_records, start, end),
                      source="New York Fed / 纽约联储（推导）",
                      source_url="https://www.newyorkfed.org/markets/reference-rates/effr",
                      note="由纽约联储 EFFR 目标区间上限减 10bp 推导：IORB 自 2021 年起按此惯例设定，已与 FRED 历史逐日核对一致；理事会若调整利差，本口径需同步修订")
    except Exception as exc:
        print(f"::warning::NY Fed EFFR/IORB fallback unavailable ({type(exc).__name__})")
    try:
        rrp_volume, rrp_rate = fetch_nyfed_rrp_results(end)
        _add_fallback("on_rrp", rrp_volume,
                      source="New York Fed / 纽约联储",
                      source_url="https://www.newyorkfed.org/markets/desk-operations/reverse-repo",
                      note="纽约联储 ON RRP 每日操作接受总量（FRED RRPONTSYD 的原始来源）；FRED 不可用时自动切换")
        _add_fallback("on_rrp_rate", rrp_rate,
                      source="New York Fed / 纽约联储",
                      source_url="https://www.newyorkfed.org/markets/desk-operations/reverse-repo",
                      note="纽约联储 ON RRP 操作 offering rate（FRED RRPONTSYAWARD 的原始来源）；FRED 不可用时自动切换")
    except Exception as exc:
        print(f"::warning::NY Fed ON RRP fallback unavailable ({type(exc).__name__})")
    try:
        h41 = fetch_fed_h41_fallbacks(start, end)
        h41_meta = {"source": "Federal Reserve Board (H.4.1)",
                    "source_url": "https://www.federalreserve.gov/releases/h41/"}
        _add_fallback("reserves", h41.get("reserves"), **h41_meta,
                      note="H.4.1 准备金余额周均值，美联储数据下载计划（DDP）官方发布，与 FRED WRESBAL 同源同口径")
        _add_fallback("fed_assets", h41.get("fed_assets"), **h41_meta,
                      note="H.4.1 全部储备银行总资产（周三水平），美联储 DDP 官方发布，与 FRED WALCL 同源同口径")
        _add_fallback("tga", h41.get("tga"), **h41_meta,
                      note="H.4.1 美国财政部一般账户余额（周三水平），美联储 DDP 官方发布，与 FRED WDTGAL 同源同口径；并非财政部每日现金表")
        _add_fallback("srf", h41.get("srf"), **h41_meta, frequency="weekly",
                      note="H.4.1 回购协议余额（周三水平），美联储 DDP 官方发布，作为 Fed 回购投放代理；此前 FRED RPTSYD 为日均口径，备用源切换后为周三水平口径")
    except Exception as exc:
        print(f"::warning::Fed H.4.1 fallback unavailable ({type(exc).__name__})")
    try:
        _add_fallback("discount_rate", fetch_fed_h15_discount_rate(start, end),
                      source="Federal Reserve Board (H.15)",
                      source_url="https://www.federalreserve.gov/releases/h15/",
                      note="H.15 贴现窗口主要信贷利率日度值，美联储 DDP 官方发布，与 FRED DPCREDIT 同源同口径")
    except Exception as exc:
        print(f"::warning::Fed H.15 fallback unavailable ({type(exc).__name__})")
    if not treasury:
        treasury_attempted = True
        try:
            treasury = fetch_treasury_rates(start, end)
        except Exception as exc:
            print(f"::warning::Treasury liquidity fallback failed ({type(exc).__name__})")
    if treasury:
        derived = treasury_derived_liquidity(treasury)
        treasury_meta = {"source": "美国财政部 / U.S. Treasury",
                         "source_url": "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve"}
        _add_fallback("curve_2s10s", derived.get("curve_2s10s"), **treasury_meta,
                      symbol="BC_10YEAR - BC_2YEAR",
                      note="财政部 10Y 与 2Y 名义收益率之差，与 FRED T10Y2Y 同口径；FRED 不可用时自动切换")
        _add_fallback("breakeven5y", derived.get("breakeven5y"), **treasury_meta,
                      symbol="BC_5YEAR - TC_5YEAR",
                      note="财政部 5Y 名义减实际收益率，与 FRED T5YIE 同口径；FRED 不可用时自动切换")
        _add_fallback("inflation5y5y", derived.get("inflation5y5y"), **treasury_meta,
                      symbol="5Y/10Y breakeven forward",
                      note="由财政部 5Y、10Y 盈亏平衡通胀率按复利公式推导的 5Y5Y 远期近似值；FRED T5YIFR 为 TIPS 模型口径，两者可有小幅差异")

    for key, (symbol, name, unit, scale) in LIQUIDITY_FRED.items():
        from_treasury = False
        try:
            points, error = scale_points(fetch_fred_series(symbol, start, end), scale), None
        except Exception as exc:
            points, error = [], f"FRED 暂不可用（{type(exc).__name__}）"
        if key in TREASURY_RATE_FIELDS:
            if not treasury_attempted:
                treasury_attempted = True
                try:
                    treasury = fetch_treasury_rates(start, end)
                except Exception as exc:
                    print(f"::warning::Treasury liquidity fallback failed ({type(exc).__name__})")
            treasury_points = treasury.get(key, [])
            # Keep each history on one official source. Prefer Treasury only
            # when FRED is unavailable or its latest published day is older.
            if treasury_points and (not points or treasury_points[-1]["time"] > points[-1]["time"]):
                points = treasury_points
                from_treasury = True
            if from_treasury:
                error = None
                if liquidity_old.get(key, {}).get("data"):
                    # Same degraded-fetch trap as the core build: a
                    # truncated Treasury history (feed down, current year
                    # recovered from the alternate formats) would be vetoed
                    # by make_series' guard; merge retained history by date.
                    points = merge_series_points(
                        liquidity_old[key]["data"], points, start, end)
        meta = {
            "name": name, "symbol": symbol, "unit": unit,
            "frequency": "weekly" if key in {"reserves", "fed_assets", "tga"} else "daily",
            "source": "FRED", "source_url": f"https://fred.stlouisfed.org/series/{symbol}",
            "proxy": key == "srf",
            "note": (
                "H.4.1 周三周均值" if key == "reserves" else
                "H.4.1 周三余额" if key == "fed_assets" else
                "H.4.1 周三余额；并非财政部每日现金表" if key == "tga" else
                "Fed 临时回购余额，作为 SRF 工具响应代理；不把设定利率当使用量" if key == "srf" else
                "最近有效交易日值"
            ),
        }
        if from_treasury:
            _, treasury_field = TREASURY_RATE_FIELDS[key]
            meta.update(
                symbol=treasury_field,
                source="美国财政部 / U.S. Treasury",
                source_url="https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_yield_curve",
                note="美国财政部官方日度实际收益率，单位为百分比" if treasury_field.startswith("TC_")
                else "美国财政部官方日度名义收益率，单位为百分比",
            )
        fallback = liquidity_fallbacks.get(key)
        if fallback:
            fb_raw, fb_meta = fallback
            fb_points = scale_points(clean_points(fb_raw, start, end), scale)
            # Switch only when the official fallback is strictly fresher;
            # merge with retained history so the window never shrinks.
            if fb_points and (not points or fb_points[-1]["time"] > points[-1]["time"]):
                points = clean_points(
                    [(p["time"], p["value"])
                     for p in liquidity_old.get(key, {}).get("data", [])]
                    + [(p["time"], p["value"]) for p in fb_points], start, end)
                meta.update(fb_meta)
                error = None
        liquidity_series[key] = make_series(
            meta, points, liquidity_old.get(key, {}), start, end,
            error or "FRED 与美国财政部均无有效观测")

    term_old_dates = [item.get("last_date") for key, item in liquidity_old.items()
                      if key in CME_TERM_SOFR and item.get("last_date")]
    term_start = (date.fromisoformat(min(term_old_dates)) - timedelta(days=7)
                  if len(term_old_dates) == len(CME_TERM_SOFR) else CME_TERM_SOFR_START)
    term_points, term_error = {}, None
    if os.getenv("SKIP_CME_TERM_SOFR") != "1":
        try:
            term_points = fetch_cme_term_sofr(term_start, end)
        except Exception as exc:
            term_error = f"CME Term SOFR 暂不可用（{type(exc).__name__}）"
    for key, (product_code, tenor) in CME_TERM_SOFR.items():
        if os.getenv("SKIP_CME_TERM_SOFR") == "1" and liquidity_old.get(key):
            liquidity_series[key] = liquidity_old[key]
            continue
        points = term_points.get(key, [])
        if points and liquidity_old.get(key, {}).get("data"):
            points = clean_points(
                [(p["time"], p["value"]) for p in liquidity_old[key]["data"] + points],
                CME_TERM_SOFR_START, end)
        liquidity_series[key] = make_series({
            "name": f"CME Term SOFR {tenor}", "symbol": product_code, "unit": "%",
            "frequency": "daily", "source": "CME Group Term SOFR API",
            "source_url": "https://www.cmegroup.com/market-data/market-data-api/cme-term-sofr-api.html",
            "proxy": True, "stale_business_days": 2,
            "note": "官方前瞻性 Term SOFR；作为短端 OIS 路径代理，不冒充场外 OIS 报价。",
        }, points, liquidity_old.get(key, {}), CME_TERM_SOFR_START, end,
           term_error or "CME Term SOFR 无有效观测")

    for key, (stat_id, tenor) in MACROMICRO_OIS.items():
        if os.getenv("SKIP_MACROMICRO_OIS") == "1" and liquidity_old.get(key):
            liquidity_series[key] = liquidity_old[key]
            continue
        liquidity_series[key] = build_macro_ois_series(
            stat_id, tenor, liquidity_old.get(key, {}), end)

    ois_source = "CME Group SR3"
    ois_source_url = "https://www.cmegroup.com/markets/interest-rates/stirs/three-month-sofr.html"
    ois_note = "以经审核的 SR3 结算价推导 1Y1Y SOFR 远期代理；并非交易终端原始 OIS"
    ois_incremental = False
    try:
        points, error = fetch_cme_sr3_forward(start, end), None
    except Exception as cme_exc:
        try:
            points, error = fetch_yahoo_sr3_forward(start, end), None
            ois_source = "Yahoo Finance（CME 延迟行情）"
            ois_source_url = "https://finance.yahoo.com/"
            ois_incremental = True
            ois_note = (
                "免费兜底：以 Yahoo Finance 提供的 CME SR3 延迟行情，按未来第 13—24 个月"
                "参考期重叠天数加权推导；属于行情代理，并非 CME 官方结算或原始 OIS。"
            )
        except Exception as yahoo_exc:
            points = []
            error = (f"CME SR3 官方源不可用（{type(cme_exc).__name__}）；"
                     f"免费行情兜底失败（{type(yahoo_exc).__name__}）")
    if ois_incremental and liquidity_old.get("ois_1y1y", {}).get("source") == ois_source:
        cached = liquidity_old["ois_1y1y"].get("data", [])
        points = clean_points(
            [(p["time"], p["value"]) for p in cached + points], start, end)
    liquidity_series["ois_1y1y"] = make_series({
        "name": "1Y1Y SOFR 远期代理", "symbol": "SR3 forward proxy", "unit": "%", "frequency": "daily",
        "source": ois_source, "source_url": ois_source_url, "proxy": True,
        "note": ois_note,
    }, points, liquidity_old.get("ois_1y1y", {}), start, end, error or "CME SR3 远期代理无有效观测")

    try:
        points, error = fetch_acm_10y_term_premium(start, end), None
    except Exception as exc:
        points, error = [], f"纽约联储 ACM 暂不可用（{type(exc).__name__}）"
    liquidity_series["acm_10y"] = make_series({
        "name": "10Y ACM 期限溢价参考", "symbol": "ACM 10Y", "unit": "%", "frequency": "monthly",
        "source": "Federal Reserve Bank of New York",
        "source_url": "https://www.newyorkfed.org/research/data_indicators/term-premia-tabs",
        "proxy": True,
        "stale_days": 45,
        "note": "模型估算且可能修订；公开下载覆盖 1—10 年。本页不以 10Y 冒充材料中的 30Y 期限溢价。",
    }, points, liquidity_old.get("acm_10y", {}), start, end, error or "ACM 10Y 无有效观测")

    repo_series = {}
    repo_old = previous.get("liquidity_pqg", {}).get("repo_series", {})
    for key, mnemonic in OFR_REPO.items():
        try:
            points, error = scale_points(fetch_ofr_series(mnemonic, start, end), 1 / 1_000_000_000_000), None
        except Exception as exc:
            points, error = [], f"OFR 暂不可用（{type(exc).__name__}）"
        repo_series[key] = make_series({
            "name": mnemonic, "symbol": mnemonic, "unit": "T", "frequency": "daily",
            "source": "OFR Short-term Funding Monitor", "source_url": "https://www.financialresearch.gov/short-term-funding-monitor/datasets/repo/",
            "note": "OFR 初步口径；缺口代表未交易或保密处理，不补值",
        }, points, repo_old.get(key, {}), start, end, error or "OFR Repo 无有效观测")

    tbill_old = previous.get("liquidity_pqg", {}).get("tbill_events", {})
    try:
        points, error = fetch_tbill_events(start, end), None
    except Exception as exc:
        points, error = [], f"Treasury 暂不可用（{type(exc).__name__}）"
    tbill_events = make_series({
        "name": "T-bill 净发行事件", "symbol": "Treasury bill auctions", "unit": "USD", "frequency": "event",
        "source": "U.S. Treasury Fiscal Data", "source_url": "https://fiscaldata.treasury.gov/datasets/treasury-securities-auctions-data/",
        "note": "发行日加、到期日减的净供给代理；10 个交易日窗口约用 14 个日历日计算",
    }, points, tbill_old, start, end, error or "Treasury T-bill 事件无有效观测")

    # Anti-freeze audit: a liquidity series whose latest observation is older
    # than its frequency allows is reported as a workflow error annotation
    # (visible on the run and in the step summary) instead of silently
    # succeeding on cached data.  Annotations do not fail the step, so the
    # other dashboards in this snapshot still publish.
    freshness_limits = {"daily": 7, "weekly": 14, "monthly": 45}
    liquidity_stale = []
    reference_day = end - timedelta(days=1)
    for group in (liquidity_series, repo_series):
        for key, item in group.items():
            limit = freshness_limits.get(item.get("frequency"))
            if limit is None:
                continue
            if not item.get("last_date"):
                print(f"::warning::Liquidity series {key} has no observations "
                      f"({item.get('message') or 'unavailable'})")
                continue
            age = (reference_day - date.fromisoformat(item["last_date"])).days
            if age > limit:
                liquidity_stale.append(
                    f"{key}: last_date={item['last_date']} "
                    f"({age}d old, limit {limit}d for {item['frequency']})")
    for violation in liquidity_stale:
        print(f"::error::Stale liquidity series: {violation}")

    liquidity_weeks = build_liquidity_pqg(liquidity_series, repo_series, tbill_events, end - timedelta(days=1))
    kalshi_fed = fetch_kalshi_fed(
        previous.get("liquidity_pqg", {}).get("kalshi_fed"))
    good = sum(s["status"] == "ok" for s in series.values())
    if not good:
        raise RuntimeError("All sources failed; original data.json left untouched")
    problems = [key for key, item in series.items() if item["status"] != "ok" or item["stale"]]
    payload = {"schema_version": 3, "history_days": args.days,
               "price_basis": "Yahoo adjusted daily close; no forward fill; current UTC day excluded",
               "series": series,
               "rate_atlas": rate_atlas,
               "european_bonds": european_bonds,
               "liquidity_pqg": {
                   "as_of": liquidity_weeks[-1]["as_of"] if liquidity_weeks else None,
                   "weeks": liquidity_weeks, "series": liquidity_series, "repo_series": repo_series,
                   "tbill_events": tbill_events,
                   "kalshi_fed": kalshi_fed,
                   "methodology": {
                       "weekly_selection": "日度优先周五、其次周四；H.4.1 使用周三发布值",
                       "ois": "MacroMicro 展示即期起息 OIS 各期限；CME SR3 另行推导 1Y1Y SOFR 远期代理，两者不混用",
                       "repo": "定期占比 10 日变化≥2pp 为定期增多；否则清算占比变化绝对值≥5pp 为结构性分化；其余隔夜偏多",
                       "tbill": "近 14 个日历日净发行≥500 亿美元为强虹吸",
                   },
               }}
    changed = write_snapshot(args.output, payload, previous)
    print(f"Snapshot {'updated' if changed else 'unchanged'}: {good}/{len(series)} sources fetched")
    if problems:
        print(f"::warning::Missing, cached or delayed series: {', '.join(problems)}")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"### Macro data\nFetched: {good}/{len(series)}. Changed: {changed}.\n\n")
            handle.write("|Series|Status|Latest observation|\n|---|---|---|\n")
            for key, item in series.items():
                handle.write(f"|{key}|{item['status']}{' / delayed' if item['stale'] else ''}|{item['last_date'] or '—'}|\n")
            handle.write(f"\nEuropean bonds: {european_bonds['state']} ({len(european_bonds['issues'])} issues).\n")
            handle.write("\n### Liquidity PQG freshness\n\n")
            if liquidity_stale:
                handle.write("**STALE (error):**\n\n")
                for violation in liquidity_stale:
                    handle.write(f"- {violation}\n")
            else:
                handle.write("All liquidity series within freshness limits.\n")
            handle.write("\n|Series|Source|Latest observation|\n|---|---|---|\n")
            for key, item in liquidity_series.items():
                handle.write(f"|{key}|{item['source']}|{item['last_date'] or '—'}|\n")


if __name__ == "__main__":
    main()
