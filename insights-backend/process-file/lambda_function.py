"""
Lukas Insights - process-file Lambda (Phase 1)

Trigger : S3 ObjectCreated on  uploads/{userId}/{jobId}.csv|.xlsx
Output  : results/{userId}/{jobId}.json  in the same bucket
          + a job record in DynamoDB (PK userId, SK jobId)

Runtime : Python 3.12, with the AWS managed layer "AWSSDKPandas-Python312"
Env vars: JOBS_TABLE  e.g. InsightsJobs
          MODEL_ID    Bedrock model or inference profile ID (copy from the Bedrock console)
"""

import io
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone

import pandas as pd

MAX_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
KEY_PATTERN = re.compile(r"^uploads/(?P<user>[A-Za-z0-9\-_]{1,128})/(?P<job>[A-Za-z0-9\-_]{1,64})\.(?P<ext>csv|xlsx)$")

# Column names we recognise, most specific first. Matching ignores case, spaces and punctuation.
COLUMN_SYNONYMS = {
    "date": ["date", "order date", "transaction date", "sale date", "sales date", "invoice date",
             "business date", "datetime", "date time", "created at", "created", "day"],
    "item": ["item", "item name", "product", "product name", "menu item", "dish", "sku name",
             "description", "item description", "article"],
    "quantity": ["qty", "quantity", "units", "units sold", "qty sold", "quantity sold", "pcs", "count", "no of items"],
    "amount": ["amount", "net sales", "gross sales", "sales", "total sales", "revenue", "total amount",
               "line total", "subtotal", "sub total", "total", "net amount", "value", "sales amount"],
    "price": ["unit price", "price", "selling price", "price each"],
    "outlet": ["outlet", "store", "branch", "location", "shop", "outlet name", "store name"],
    "category": ["category", "item category", "product category", "department", "type", "group"],
}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class UserFacingError(Exception):
    """An error whose message is safe and useful to show the customer."""


# ----------------------------------------------------------------------------------------------
# Reading and cleaning
# ----------------------------------------------------------------------------------------------

def read_table(data: bytes, ext: str) -> pd.DataFrame:
    try:
        if ext == "csv":
            try:
                df = pd.read_csv(io.BytesIO(data), dtype=str, nrows=MAX_ROWS + 1, encoding="utf-8-sig")
            except UnicodeDecodeError:
                df = pd.read_csv(io.BytesIO(data), dtype=str, nrows=MAX_ROWS + 1, encoding="latin-1")
        else:
            df = pd.read_excel(io.BytesIO(data), dtype=str, nrows=MAX_ROWS + 1, engine="openpyxl")
    except ImportError as e:
        raise UserFacingError("Excel files aren't supported yet. Please upload a CSV.") from e
    except Exception as e:
        raise UserFacingError("We couldn't read this file. Check it is a valid CSV or Excel file.") from e
    if df.empty:
        raise UserFacingError("The file has no data rows.")
    return df.dropna(how="all")


def _norm(name) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name).lower()).strip()


def detect_columns(columns) -> dict:
    """Map our roles (date, item, amount...) to the customer's column names."""
    normed = {c: _norm(c) for c in columns}
    mapping, used = {}, set()
    for exact in (True, False):  # exact matches win over partial matches
        for role, synonyms in COLUMN_SYNONYMS.items():
            if role in mapping:
                continue
            for syn in synonyms:
                hit = next((c for c, n in normed.items() if c not in used and
                            (n == syn if exact else re.search(rf"\b{re.escape(syn)}\b", n))), None)
                if hit is not None:
                    mapping[role] = hit
                    used.add(hit)
                    break
    return mapping


def to_number(series: pd.Series) -> pd.Series:
    """'S$1,234.50' -> 1234.5, '(12.00)' -> -12.0, '' -> NaN"""
    s = series.astype(str).str.strip()
    negative = s.str.match(r"^\(.*\)$") | s.str.startswith("-")
    s = s.str.replace(r"[^0-9.]", "", regex=True)
    nums = pd.to_numeric(s.where(s != ""), errors="coerce")
    return nums.where(~negative, -nums)


def to_date(series: pd.Series) -> pd.Series:
    # Singapore exports usually use day-first dates (31/01/2026).
    return pd.to_datetime(series, errors="coerce", dayfirst=True, format="mixed")


def clean(df: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    cols = detect_columns(df.columns)
    rows_read = len(df)
    truncated = rows_read > MAX_ROWS
    df = df.head(MAX_ROWS)

    if "date" not in cols:
        raise UserFacingError("We couldn't find a date column. Name it something like 'Date' or 'Order Date'.")

    out = pd.DataFrame({"date": to_date(df[cols["date"]])})
    out["item"] = df[cols["item"]].fillna("").astype(str).str.strip() if "item" in cols else "All items"
    out["quantity"] = to_number(df[cols["quantity"]]) if "quantity" in cols else float("nan")
    if "amount" in cols:
        out["amount"] = to_number(df[cols["amount"]])
    elif "price" in cols and "quantity" in cols:
        out["amount"] = to_number(df[cols["price"]]) * out["quantity"]
    else:
        raise UserFacingError("We couldn't find a sales amount column. Name it something like 'Amount', 'Sales' or 'Total'.")
    for role in ("outlet", "category"):
        if role in cols:
            out[role] = df[cols[role]].fillna("").astype(str).str.strip().replace("", "(blank)")

    out["item"] = out["item"].replace("", "(unnamed item)")
    before = len(out)
    out = out.dropna(subset=["date", "amount"])
    if out.empty:
        raise UserFacingError("No rows had both a valid date and a valid amount.")

    quality = {
        "rows_read": int(min(rows_read, MAX_ROWS)),
        "rows_used": int(len(out)),
        "rows_skipped": int(before - len(out)),
        "truncated_to_max_rows": bool(truncated),
        "columns_detected": {role: str(col) for role, col in cols.items()},
    }
    return out, quality


# ----------------------------------------------------------------------------------------------
# Analysis (pure pandas, no AWS - unit-testable locally)
# ----------------------------------------------------------------------------------------------

def _r(x, nd=2):
    return None if x is None or pd.isna(x) else round(float(x), nd)


def _pct_change(new, old):
    return None if not old else _r((new - old) / old * 100, 1)


def analyse(df: pd.DataFrame) -> dict:
    df = df.copy()
    df["day"] = df["date"].dt.normalize()
    start, end = df["day"].min(), df["day"].max()
    n_days = int((end - start).days) + 1
    total = df["amount"].sum()
    has_qty = df["quantity"].notna().any()

    daily = df.groupby("day")["amount"].sum().reindex(pd.date_range(start, end, freq="D"), fill_value=0)

    # Average revenue per weekday (averaged over how many of that weekday occurred).
    by_wd = daily.groupby(daily.index.dayofweek).mean().reindex(range(7))
    weekday_avg = {WEEKDAYS[i]: _r(v) for i, v in by_wd.items()}

    monthly = df.groupby(df["day"].dt.to_period("M"))["amount"].sum()

    items = df.groupby("item").agg(revenue=("amount", "sum"), quantity=("quantity", "sum"), lines=("amount", "size"))
    items = items.sort_values("revenue", ascending=False)
    def item_rows(frame):
        return [{"item": str(i), "revenue": _r(r.revenue), "share_pct": _r(r.revenue / total * 100, 1) if total else None,
                 "quantity": _r(r.quantity, 0) if has_qty else None} for i, r in frame.iterrows()]

    def recent_vs_previous(days):
        if n_days < days * 2:
            return None
        recent = daily.iloc[-days:].sum()
        prev = daily.iloc[-2 * days:-days].sum()
        return {"days": days, "recent": _r(recent), "previous": _r(prev), "change_pct": _pct_change(recent, prev)}

    stats = {
        "currency": "SGD",
        "period": {"start": start.date().isoformat(), "end": end.date().isoformat(), "days": n_days},
        "totals": {
            "revenue": _r(total),
            "line_items": int(len(df)),
            "quantity": _r(df["quantity"].sum(), 0) if has_qty else None,
            "avg_revenue_per_day": _r(total / n_days),
            "distinct_items": int(df["item"].nunique()),
        },
        "best_day": {"date": daily.idxmax().date().isoformat(), "revenue": _r(daily.max())},
        "worst_day": {"date": daily.idxmin().date().isoformat(), "revenue": _r(daily.min())},
        "zero_sales_days": int((daily == 0).sum()),
        "weekday_avg_revenue": weekday_avg,
        "monthly_revenue": {str(p): _r(v) for p, v in monthly.items()},
        "top_items": item_rows(items.head(10)),
        "bottom_items": item_rows(items.tail(5).iloc[::-1]) if len(items) > 10 else [],
        "trend": {"last_7_vs_previous_7": recent_vs_previous(7), "last_30_vs_previous_30": recent_vs_previous(30)},
    }
    for role in ("outlet", "category"):
        if role in df.columns:
            g = df.groupby(role)["amount"].sum().sort_values(ascending=False).head(15)
            stats[f"revenue_by_{role}"] = {str(k): _r(v) for k, v in g.items()}

    # Long periods: plot weekly instead of daily so the line chart stays readable.
    series = daily if n_days <= 120 else daily.resample("W-MON", label="left", closed="left").sum()
    charts = [
        {"id": "revenue_over_time", "type": "line", "title": "Revenue per day" if n_days <= 120 else "Revenue per week",
         "labels": [d.date().isoformat() for d in series.index], "values": [_r(v) for v in series.values]},
        {"id": "weekday", "type": "bar", "title": "Average revenue by day of week",
         "labels": WEEKDAYS, "values": [weekday_avg[d] for d in WEEKDAYS]},
        {"id": "top_items", "type": "bar_horizontal", "title": "Top 10 items by revenue",
         "labels": [r["item"] for r in stats["top_items"]], "values": [r["revenue"] for r in stats["top_items"]]},
    ]
    if "revenue_by_outlet" in stats and len(stats["revenue_by_outlet"]) > 1:
        charts.append({"id": "outlets", "type": "doughnut", "title": "Revenue by outlet",
                       "labels": list(stats["revenue_by_outlet"]), "values": list(stats["revenue_by_outlet"].values())})
    elif "revenue_by_category" in stats:
        charts.append({"id": "categories", "type": "doughnut", "title": "Revenue by category",
                       "labels": list(stats["revenue_by_category"]), "values": list(stats["revenue_by_category"].values())})
    else:
        charts.append({"id": "monthly", "type": "bar", "title": "Revenue by month",
                       "labels": list(stats["monthly_revenue"]), "values": list(stats["monthly_revenue"].values())})

    kpis = [
        {"label": "Total revenue", "value": stats["totals"]["revenue"], "format": "currency"},
        {"label": "Average per day", "value": stats["totals"]["avg_revenue_per_day"], "format": "currency"},
        {"label": "Best day", "value": stats["best_day"]["revenue"], "format": "currency", "note": stats["best_day"]["date"]},
        {"label": "Last 7 days vs previous 7",
         "value": (stats["trend"]["last_7_vs_previous_7"] or {}).get("change_pct"), "format": "percent"},
    ]
    return {"stats": stats, "kpis": kpis, "charts": charts}


# ----------------------------------------------------------------------------------------------
# AI summary (Bedrock). Only aggregated stats are sent, never raw rows.
# ----------------------------------------------------------------------------------------------

SYSTEM_PROMPT = (
    "You are a business analyst for small food and retail businesses in Singapore. "
    "You write for busy owners: plain English, short sentences, no jargon. "
    "Use ONLY the numbers in the data provided. Never invent figures. Money is in S$."
)

def build_prompt(stats: dict) -> str:
    return (
        "Here are sales statistics from a customer's uploaded file:\n\n"
        f"{json.dumps(stats, ensure_ascii=False)}\n\n"
        "Write exactly 5 insights. Each is one or two sentences, includes at least one specific number from the data, "
        "and where useful ends with a practical suggestion. Cover: overall performance, recent trend, best and weakest days "
        "of the week, top and weakest items, and one opportunity.\n"
        'Reply with JSON only, in this shape: {"headline": "one-sentence overview", "insights": ["...", "...", "...", "...", "..."]}'
    )


def parse_summary(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            insights = [str(i).strip() for i in data.get("insights", []) if str(i).strip()][:5]
            if insights:
                return {"headline": str(data.get("headline", "")).strip(), "insights": insights}
        except json.JSONDecodeError:
            pass
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    bullets = [l for l in lines if re.match(r"^([\-\*\u2022]|\d+[\.\)])\s+", l)]
    chosen = bullets or lines  # prefer list items; skip chatty lines like "Sure!"
    return {"headline": "", "insights": [re.sub(r"^([\-\*\u2022]|\d+[\.\)])\s+", "", l) for l in chosen][:5]}


def ai_summary(stats: dict, bedrock_client, model_id: str) -> dict:
    resp = bedrock_client.converse(
        modelId=model_id,
        system=[{"text": SYSTEM_PROMPT}],
        messages=[{"role": "user", "content": [{"text": build_prompt(stats)}]}],
        inferenceConfig={"maxTokens": 700, "temperature": 0.2},
    )
    text = "".join(part.get("text", "") for part in resp["output"]["message"]["content"])
    summary = parse_summary(text)
    summary["model"] = model_id
    summary["usage"] = resp.get("usage", {})
    return summary


# ----------------------------------------------------------------------------------------------
# Lambda entry point
# ----------------------------------------------------------------------------------------------

_clients = {}

def _aws(name):
    import boto3  # imported lazily so the analysis code can be tested without boto3
    if name not in _clients:
        _clients[name] = boto3.resource("dynamodb") if name == "dynamodb" else boto3.client(name)
    return _clients[name]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _update_job(user_id, job_id, **fields):
    table = _aws("dynamodb").Table(os.environ["JOBS_TABLE"])
    names = {f"#{k}": k for k in fields}
    values = {f":{k}": v for k, v in fields.items()}
    table.update_item(
        Key={"userId": user_id, "jobId": job_id},
        UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in fields),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def process_object(bucket: str, key: str):
    m = KEY_PATTERN.match(key)
    if not m:
        print(json.dumps({"level": "WARN", "msg": "ignored key with unexpected format", "key": key}))
        return
    user_id, job_id, ext = m["user"], m["job"], m["ext"]
    s3 = _aws("s3")
    _update_job(user_id, job_id, status="PROCESSING", fileKey=key, updatedAt=_now())

    try:
        head = s3.head_object(Bucket=bucket, Key=key)
        if head["ContentLength"] > MAX_BYTES:
            raise UserFacingError("The file is larger than 10 MB.")
        data = s3.get_object(Bucket=bucket, Key=key)["Body"].read()

        df, quality = clean(read_table(data, ext))
        result = analyse(df)
        result["data_quality"] = quality

        try:
            result["summary"] = ai_summary(result["stats"], _aws("bedrock-runtime"), os.environ["MODEL_ID"])
        except Exception as e:  # charts are still useful if the AI step fails
            print(json.dumps({"level": "ERROR", "msg": "bedrock summary failed", "job": job_id, "error": repr(e)}))
            result["summary"] = {"headline": "", "insights": [], "error": "AI summary is temporarily unavailable."}

        result.update({"jobId": job_id, "generatedAt": _now(), "version": 1})
        result_key = f"results/{user_id}/{job_id}.json"
        s3.put_object(Bucket=bucket, Key=result_key, Body=json.dumps(result, ensure_ascii=False).encode("utf-8"),
                      ContentType="application/json")
        _update_job(user_id, job_id, status="DONE", resultKey=result_key, updatedAt=_now())
        print(json.dumps({"level": "INFO", "msg": "job done", "job": job_id, "rows": quality["rows_used"]}))

    except UserFacingError as e:
        _update_job(user_id, job_id, status="FAILED", error=str(e), updatedAt=_now())
        print(json.dumps({"level": "WARN", "msg": "job failed (user error)", "job": job_id, "error": str(e)}))
    except Exception as e:
        _update_job(user_id, job_id, status="FAILED", error="Something went wrong while processing your file.", updatedAt=_now())
        print(json.dumps({"level": "ERROR", "msg": "job failed", "job": job_id, "error": repr(e)}))
        raise


def lambda_handler(event, context):
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        process_object(bucket, key)
    return {"ok": True}
