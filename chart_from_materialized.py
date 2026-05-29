import sys
from datetime import timedelta
from io import StringIO

import matplotlib.pyplot as plt
import pandas as pd
import requests
import yfinance as yf
from pymongo import ASCENDING, MongoClient

MONGO_URI = "mongodb://127.0.0.1:27017"
DB_NAME = "adar_v2"
MATERIALIZED = "offer_daily_avg"
OIL_TICKER = "BZ=F"


def load_freight() -> pd.DataFrame:
    client = MongoClient(MONGO_URI)
    rows = list(client[DB_NAME][MATERIALIZED].find().sort("_id", ASCENDING))
    client.close()
    if not rows:
        raise RuntimeError(f"Collection '{MATERIALIZED}' is empty. Run freight_vs_oil.py first.")
    df = pd.DataFrame(rows).rename(columns={"_id": "date"})
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    full_range = pd.date_range(df.index.min(), df.index.max(), freq="D")
    return df.reindex(full_range)  # NaN on days with no offers → line breaks in chart


ECB_M3_URL = "https://data-api.ecb.europa.eu/service/data/BSI/M.U2.Y.V.M30.X.1.U2.2300.Z01.E?format=csvdata"


def fetch_m3_supply(start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    resp = requests.get(ECB_M3_URL, timeout=30)
    resp.raise_for_status()
    df = pd.read_csv(StringIO(resp.text))
    # ECB csvdata format: columns include TIME_PERIOD and OBS_VALUE
    df["TIME_PERIOD"] = pd.to_datetime(df["TIME_PERIOD"])
    df = df.set_index("TIME_PERIOD")["OBS_VALUE"].sort_index()
    df = df.reindex(pd.date_range(start, end, freq="D"), method="ffill")
    df.index = df.index.tz_localize(None)
    df.name = "m3_bn_eur"
    return df.dropna()


def fetch_brent_crude(start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    raw = yf.download(OIL_TICKER, start=start, end=end + timedelta(days=1), interval="1d", progress=False)
    if raw.empty:
        raise RuntimeError(f"No data returned for ticker {OIL_TICKER}")
    series = raw["Close"].squeeze()
    series = series.reindex(pd.date_range(start, end, freq="D"), method="ffill")
    series.index = series.index.tz_localize(None)
    series.name = "brent_close"
    return series


def build_chart(freight: pd.DataFrame, brent: pd.Series, m3: pd.Series) -> plt.Figure:
    fig, ax1 = plt.subplots(figsize=(16, 7))
    fig.subplots_adjust(right=0.82)

    ax1.fill_between(freight.index,
                     freight["avg_price"] - freight["std_dev"],
                     freight["avg_price"] + freight["std_dev"],
                     color="steelblue", alpha=0.20, label="Avg ± 1σ")
    ax1.plot(freight.index, freight["avg_price"],
             color="steelblue", linewidth=1.5, label="Avg price/km (EUR/km)")
    ax1.plot(freight.index, freight["avg_no_outliers"],
             color="green", linewidth=1.2, linestyle="--", label="Avg excl. outliers (±2σ)")
    ax1.set_ylabel("Freight price (EUR/km)", color="steelblue")
    ax1.tick_params(axis="y", labelcolor="steelblue")

    ax2 = ax1.twinx()
    ax2.plot(brent.index, brent.values,
             color="darkorange", linewidth=1.2, alpha=0.8, label="Brent Crude (USD/bbl)")
    ax2.set_ylabel("Brent Crude (USD/bbl)", color="darkorange")
    ax2.tick_params(axis="y", labelcolor="darkorange")

    ax3 = ax1.twinx()
    ax3.spines["right"].set_position(("axes", 1.12))
    ax3.plot(m3.index, m3.values,
             color="purple", linewidth=1.0, alpha=0.7, label="EA M3 money supply (bn EUR)")
    ax3.set_ylabel("M3 (bn EUR)", color="purple")
    ax3.tick_params(axis="y", labelcolor="purple")

    handles = ax1.collections[:1] + ax1.get_lines() + ax2.get_lines() + ax3.get_lines()
    ax1.legend(handles, [h.get_label() for h in handles], loc="upper left", fontsize=8)
    ax1.set_title("Daily freight price/km vs. Brent Crude oil vs. EA M3 money supply")
    ax1.set_xlabel("Date")
    ax1.grid(axis="x", linestyle="--", alpha=0.4)
    plt.xticks(rotation=45)
    return fig


def print_summary(freight: pd.DataFrame) -> None:
    days_with_data = freight["count"].notna().sum()
    gaps = len(freight) - days_with_data
    print(f"Date range      : {freight.index.min().date()} → {freight.index.max().date()}")
    print(f"Days with data  : {days_with_data} ({gaps} gaps)")
    print(f"Total offers    : {freight['count'].sum():,.0f}")
    print(f"Overall avg     : {freight['avg_price'].mean():.4f} EUR/km")
    print(f"Avg (no outlier): {freight['avg_no_outliers'].mean():.4f} EUR/km")


def main() -> None:
    print("Loading materialized freight data…")
    freight = load_freight()
    print_summary(freight)

    print("Fetching Brent Crude prices from Yahoo Finance…")
    try:
        brent = fetch_brent_crude(freight.index.min(), freight.index.max())
    except Exception as exc:
        print(f"Warning: could not fetch oil data — {exc}", file=sys.stderr)
        brent = pd.Series(dtype=float)

    print("Fetching EA M3 money supply from ECB…")
    try:
        m3 = fetch_m3_supply(freight.index.min(), freight.index.max())
    except Exception as exc:
        print(f"Warning: could not fetch M3 data — {exc}", file=sys.stderr)
        m3 = pd.Series(dtype=float)

    if not brent.empty:
        fig = build_chart(freight, brent, m3)
    else:
        fig = _freight_only_chart(freight)

    if not m3.empty:
        m3.to_csv("m3_daily.csv", header=True)
        print("Data saved  → m3_daily.csv")

    freight.to_csv("freight_daily.csv")
    print("Data saved  → freight_daily.csv")

    if not brent.empty:
        brent.to_csv("brent_daily.csv", header=True)
        print("Data saved  → brent_daily.csv")

    output_path = "freight_vs_oil.png"
    fig.savefig(output_path, dpi=150)
    print(f"Chart saved → {output_path}")
    plt.show()


def _freight_only_chart(freight: pd.DataFrame) -> plt.Figure:
    fig, ax = plt.subplots(figsize=(16, 7))
    ax.fill_between(freight.index,
                    freight["avg_price"] - freight["std_dev"],
                    freight["avg_price"] + freight["std_dev"],
                    color="steelblue", alpha=0.20, label="Avg ± 1σ")
    ax.plot(freight.index, freight["avg_price"],
            color="steelblue", linewidth=1.5, label="Avg price/km (EUR/km)")
    ax.plot(freight.index, freight["avg_no_outliers"],
            color="green", linewidth=1.2, linestyle="--", label="Avg excl. outliers (±2σ)")
    ax.set_ylabel("Freight price (EUR/km)")
    ax.set_title("Daily freight price/km")
    ax.set_xlabel("Date")
    ax.legend(fontsize=8)
    ax.grid(axis="x", linestyle="--", alpha=0.4)
    plt.xticks(rotation=45)
    fig.tight_layout()
    return fig


if __name__ == "__main__":
    main()
