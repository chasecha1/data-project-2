import io
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3
import matplotlib
import matplotlib.pyplot as plt
import pandas as pd
import requests
import seaborn as sns
from boto3.dynamodb.conditions import Key

matplotlib.use("Agg")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

COINGECKO_API = os.environ.get(
    "COINGECKO_API_URL",
    "https://api.coingecko.com/api/v3/simple/price",
)
ASSET_ID = "bitcoin"
ASSET_LABEL = "Bitcoin"
TABLE_NAME = os.environ["DYNAMODB_TABLE"]
S3_BUCKET = os.environ["S3_BUCKET"]
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
VS_CURRENCY = os.environ.get("VS_CURRENCY", "usd").lower()


def decimalize(value: float | int | str | None, precision: int = 8) -> Decimal | None:
    """Convert JSON numeric values to Decimal for DynamoDB storage."""
    if value is None:
        return None
    return Decimal(str(round(float(value), precision)))


def fetch_bitcoin_price() -> dict:
    """Fetch the current Bitcoin price snapshot from CoinGecko."""
    params = {
        "ids": ASSET_ID,
        "vs_currencies": VS_CURRENCY,
        "include_market_cap": "true",
        "include_24hr_vol": "true",
        "include_24hr_change": "true",
        "include_last_updated_at": "true",
        "precision": "full",
    }
    resp = requests.get(COINGECKO_API, params=params, timeout=20)
    resp.raise_for_status()

    payload = resp.json()
    asset = payload.get(ASSET_ID)
    if not asset or VS_CURRENCY not in asset:
        raise ValueError(f"CoinGecko response missing {ASSET_ID}/{VS_CURRENCY} price data")

    source_updated_at = asset.get("last_updated_at")
    source_timestamp = None
    if source_updated_at is not None:
        source_timestamp = datetime.fromtimestamp(source_updated_at, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    currency_prefix = VS_CURRENCY
    return {
        "asset_id": ASSET_ID,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "price": decimalize(asset[VS_CURRENCY], precision=10),
        "market_cap": decimalize(asset.get(f"{currency_prefix}_market_cap"), precision=2),
        "volume_24h": decimalize(asset.get(f"{currency_prefix}_24h_vol"), precision=2),
        "change_24h_pct": decimalize(asset.get(f"{currency_prefix}_24h_change"), precision=6),
        "source_updated_at": source_timestamp or "unknown",
        "vs_currency": VS_CURRENCY,
    }


def get_previous(table) -> dict | None:
    """Return the most recent stored Bitcoin entry."""
    resp = table.query(
        KeyConditionExpression=Key("asset_id").eq(ASSET_ID),
        ScanIndexForward=False,
        Limit=1,
    )
    items = resp.get("Items", [])
    return items[0] if items else None


def price_analysis(current_price: Decimal, previous: dict | None) -> tuple[str, Decimal]:
    """Return a direction label and the absolute price delta from the previous point."""
    if previous is None:
        return "FIRST_ENTRY", Decimal("0")

    delta = current_price - Decimal(str(previous["price"]))
    if delta > 0:
        return "INCREASE", delta
    if delta < 0:
        return "DECREASE", delta
    return "STABLE", delta


def fetch_history(table) -> pd.DataFrame:
    """Return full Bitcoin price history from DynamoDB."""
    items = []
    kwargs = {
        "KeyConditionExpression": Key("asset_id").eq(ASSET_ID),
        "ScanIndexForward": True,
    }

    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    if not items:
        return pd.DataFrame()

    df = pd.DataFrame(items)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["price"] = df["price"].astype(float)
    df["delta_price"] = df["delta_price"].astype(float)

    for column in ["market_cap", "volume_24h", "change_24h_pct"]:
        if column in df.columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")

    return df.sort_values("timestamp").reset_index(drop=True)


def generate_plot(df: pd.DataFrame) -> io.BytesIO | None:
    """Render the evolving Bitcoin price chart."""
    if df.empty:
        log.info("No history available yet for plotting.")
        return None

    sns.set_theme(style="whitegrid", context="talk", font_scale=0.9)

    fig, ax = plt.subplots(figsize=(14, 7))
    sns.lineplot(data=df, x="timestamp", y="price", ax=ax, color="#F7931A", linewidth=2.6)
    ax.fill_between(df["timestamp"], df["price"], color="#F7931A", alpha=0.12)

    increases = df[df["trend"] == "INCREASE"]
    decreases = df[df["trend"] == "DECREASE"]

    if not increases.empty:
        ax.scatter(
            increases["timestamp"],
            increases["price"],
            color="#2E8B57",
            s=70,
            label=f"Increases ({len(increases)})",
            zorder=3,
        )
    if not decreases.empty:
        ax.scatter(
            decreases["timestamp"],
            decreases["price"],
            color="#C0392B",
            s=70,
            label=f"Decreases ({len(decreases)})",
            zorder=3,
        )

    latest_price = df.iloc[-1]["price"]
    ax.set_title(
        "Bitcoin Market Price Over Time\n"
        f"Last updated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        fontsize=15,
        fontweight="bold",
        pad=14,
    )
    ax.set_xlabel("Time (UTC)")
    ax.set_ylabel(f"Price ({VS_CURRENCY.upper()})")
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"${x:,.0f}"))
    ax.annotate(
        f"Latest: ${latest_price:,.2f}",
        xy=(df.iloc[-1]["timestamp"], latest_price),
        xytext=(10, 10),
        textcoords="offset points",
        fontsize=10,
        color="#333333",
    )

    if not increases.empty or not decreases.empty:
        ax.legend(loc="best", framealpha=0.9)

    sns.despine(ax=ax, top=True, right=True)
    fig.autofmt_xdate(rotation=25, ha="right")
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    buf.seek(0)
    plt.close(fig)
    log.info("Generated price plot with %d data point(s)", len(df))
    return buf


def generate_csv(df: pd.DataFrame) -> io.BytesIO | None:
    """Serialize the full history as CSV for website publishing."""
    if df.empty:
        log.info("No history available yet for CSV export.")
        return None

    export_df = df.copy()
    export_df["timestamp"] = export_df["timestamp"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    ordered_columns = [
        "asset_id",
        "timestamp",
        "vs_currency",
        "price",
        "delta_price",
        "trend",
        "change_24h_pct",
        "market_cap",
        "volume_24h",
        "source_updated_at",
    ]
    export_df = export_df[[column for column in ordered_columns if column in export_df.columns]]

    buf = io.BytesIO()
    buf.write(export_df.to_csv(index=False).encode("utf-8"))
    buf.seek(0)
    log.info("Generated CSV export with %d row(s)", len(export_df))
    return buf


def push_to_s3(key: str, body: bytes, content_type: str) -> None:
    """Upload a generated artifact to the project website bucket."""
    s3 = boto3.client("s3", region_name=AWS_REGION)
    s3.put_object(
        Bucket=S3_BUCKET,
        Key=key,
        Body=body,
        ContentType=content_type,
    )
    log.info("Uploaded %s to s3://%s/%s", key, S3_BUCKET, key)


def main() -> None:
    dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    table = dynamodb.Table(TABLE_NAME)

    previous = get_previous(table)
    entry = fetch_bitcoin_price()
    trend, delta = price_analysis(entry["price"], previous)

    entry["trend"] = trend
    entry["delta_price"] = delta

    table.put_item(Item=entry)

    if trend == "FIRST_ENTRY":
        log.info(
            "%s | price=$%.2f | %s | first entry | source_updated_at=%s",
            ASSET_LABEL,
            entry["price"],
            VS_CURRENCY.upper(),
            entry["source_updated_at"],
        )
    else:
        log.info(
            "%s | price=$%.2f | delta=%+.2f | %-8s | 24h_change=%s%% | source_updated_at=%s",
            ASSET_LABEL,
            entry["price"],
            entry["delta_price"],
            trend,
            "n/a" if entry["change_24h_pct"] is None else f"{float(entry['change_24h_pct']):.3f}",
            entry["source_updated_at"],
        )

    history = fetch_history(table)
    plot_buf = generate_plot(history)
    if plot_buf:
        push_to_s3("plot.png", plot_buf.getvalue(), "image/png")

    csv_buf = generate_csv(history)
    if csv_buf:
        push_to_s3("data.csv", csv_buf.getvalue(), "text/csv")


if __name__ == "__main__":
    main()
