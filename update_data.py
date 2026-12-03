#!/usr/bin/env python3
"""Refresh H.4.1 weekly and H.6 monthly data with incremental authenticated FRED API requests.

Uses existing verified historical CSVs as the baseline and refreshes recent observations.
On any required download failure, exits without publishing partial files.
"""
import csv
import io
import json
import math
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
SERIES = {
    "total_assets": "WALCL",
    "treasuries": "WSHOTSL",
    "mbs": "WSHOMCB",
    "tga": "WDTGAL",
    "rrp": "WLRRAL",
    "reserves": "WRBWFRBL",
    "primary_credit": "WLCFLPCL",
    "btfp": "H41RESPPALDKNWW",
}
REQUIRED = ("total_assets", "treasuries", "mbs", "tga", "rrp", "reserves")
OPTIONAL = ("primary_credit", "btfp")
MONEY_SERIES = {"m1": "M1SL", "m2": "M2SL", "m3": "M3SL"}
NOW = datetime.now(timezone.utc)
RECENT_WEEKLY = (NOW.date() - timedelta(days=140)).isoformat()
RECENT_MONTHLY = (NOW.date() - timedelta(days=730)).replace(day=1).isoformat()

def fetch_observations(code, start, monthly=False, allow_empty=False):
    """Fetch native-frequency observations; never log the authenticated URL."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        raise RuntimeError("FRED_API_KEY is missing. Set the GitHub Actions repository secret.")
    url = "https://api.stlouisfed.org/fred/series/observations?" + urlencode({
        "series_id": code,
        "api_key": key,
        "file_type": "json",
        "observation_start": start,
        "sort_order": "asc",
        "limit": 100000,
    })
    reason = "unknown error"
    for attempt in range(1, 4):
        try:
            req = Request(url, headers={"User-Agent": "FedLiquidityLab/2.0", "Accept": "application/json"})
            with urlopen(req, timeout=40) as response:
                payload = json.load(response)
            if not isinstance(payload, dict) or not isinstance(payload.get("observations"), list):
                raise ValueError("Unexpected FRED response format")
            observations = payload["observations"]
            if int(payload.get("count", len(observations))) > len(observations):
                raise ValueError("Incomplete API response")
            values = {}
            for row in observations:
                date = datetime.strptime(row["date"], "%Y-%m-%d").date()
                if (date.day != 1 if monthly else date.weekday() != 2):
                    raise ValueError("Unexpected observation frequency")
                raw = row.get("value")
                if raw is None or raw == "." or raw == "":
                    continue
                val = float(raw)
                if not math.isfinite(val):
                    raise ValueError("Non-finite observation")
                values[date.isoformat()] = val if monthly else val / 1000
            if not values and not allow_empty:
                raise ValueError("No observations returned")
            print(f"{code}: {len(values)} observations; latest {max(values, default='none')}; attempt {attempt}", flush=True)
            return values
        except HTTPError as exc:
            reason = f"HTTP {exc.code}"
            if exc.code in (400, 401, 403, 404):
                raise RuntimeError(f"{code}: FRED API rejected request ({reason}). Check key and series ID.") from None
        except (TimeoutError, URLError, OSError, ValueError, KeyError, TypeError) as exc:
            # Exception messages can contain URLs or response content. Never log them.
            reason = type(exc).__name__
        print(f"{code}: attempt {attempt}/3 failed ({reason})", flush=True)
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"{code}: FRED API failed after 3 attempts ({reason})") from None

def previous_csv(name, keys):
    file = DATA / name
    if not file.exists():
        return {k: {} for k in keys}
    with file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or not {"date", *keys}.issubset(reader.fieldnames):
            raise ValueError(f"{name}: existing data has unexpected columns")
        result = {k: {} for k in keys}
        for row in reader:
            for k in keys:
                if row[k] and row[k] != ".":
                    result[k][row["date"]] = float(row[k])
        return result

def render_csv(series, keys, dates):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=["date", *keys], lineterminator="\n")
    writer.writeheader()
    for day in dates:
        writer.writerow({"date": day, **{
            key: round(series[key][day], 3) if day in series[key] else "" for key in keys
        }})
    return stream.getvalue()

def refresh_weekly():
    existing = previous_csv("weekly.csv", [*REQUIRED, *OPTIONAL])
    full = not all(existing[k] for k in REQUIRED)
    start = "2002-12-18" if full else min(RECENT_WEEKLY, min(max(existing[k]) for k in REQUIRED))
    errors = {}
    series = existing
    for key, code in SERIES.items():
        try:
            fresh = fetch_observations(code, start, allow_empty=key in OPTIONAL)
            series[key].update(fresh)
        except Exception as exc:
            if key in REQUIRED:
                raise RuntimeError(f"Required series {code} failed. Previous data preserved.") from exc
            errors[code] = str(exc)
    dates = sorted(set.intersection(*(set(series[k]) for k in REQUIRED)))
    if len(dates) < 100:
        raise RuntimeError(f"Too few aligned Wednesday observations: {len(dates)}")
    latest = datetime.strptime(dates[-1], "%Y-%m-%d").date()
    # Allow holiday-delayed Friday publications: require a Wednesday only
    # once at least three calendar days have passed.
    cutoff = NOW.date() - timedelta(days=3)
    expected = cutoff - timedelta(days=(cutoff.weekday() - 2) % 7)
    if latest < expected:
        raise RuntimeError(f"Latest common Wednesday {latest} is older than expected {expected}. Previous data preserved.")
    meta = {
        "source": "H.4.1 Wednesday levels via FRED API",
        "unit": "USD billions",
        "refreshed_at_utc": NOW.isoformat(timespec="seconds"),
        "first_observation": dates[0],
        "latest_observation": dates[-1],
        "observations": len(dates),
        "series": SERIES,
        "optional_series_errors": errors,
        "methodology": "Net liquidity proxy = Fed assets - TGA - reverse repos. Reserve bridge incorporates residual other liabilities and capital.",
    }
    return render_csv(series, [*REQUIRED, *OPTIONAL], dates), json.dumps(meta, indent=2) + "\n", latest

def refresh_money():
    existing = previous_csv("money_supply.csv", list(MONEY_SERIES))
    full = not existing["m1"] or not existing["m2"] or not existing["m3"]
    for key, code in MONEY_SERIES.items():
        # Discontinued M3 is immutable: keep its published historical record, do not re-download weekly.
        if key == "m3" and existing[key]:
            continue
        start = "1959-01-01" if full or not existing[key] else RECENT_MONTHLY
        existing[key].update(fetch_observations(code, start, monthly=True))
    if len(existing["m1"]) < 500 or len(existing["m2"]) < 500 or len(existing["m3"]) < 100:
        raise RuntimeError("Money supply history is unexpectedly short")
    if max(existing["m3"]) > "2006-03-01":
        raise RuntimeError("Official M3 series unexpectedly extends beyond discontinuation")
    latest_m2 = datetime.strptime(max(existing["m2"]), "%Y-%m-%d").date()
    if NOW.date() - latest_m2 > timedelta(days=110):
        raise RuntimeError(f"M2 observations are stale: {latest_m2}")
    dates = sorted(set().union(*[set(v) for v in existing.values()]))
    meta = {
        "source": "Federal Reserve H.6 money supply via FRED API",
        "frequency": "Monthly, seasonally adjusted",
        "unit": "USD billions",
        "refreshed_at_utc": NOW.isoformat(timespec="seconds"),
        "first_observation": dates[0],
        "latest_m1": max(existing["m1"]),
        "latest_m2": max(existing["m2"]),
        "latest_m3": max(existing["m3"]),
        "series": MONEY_SERIES,
        "m1_definition_change": "2020-05",
        "m3_discontinued": "2006-03",
    }
    return render_csv(existing, list(MONEY_SERIES), dates), json.dumps(meta, indent=2) + "\n"

def main():
    if not os.environ.get("FRED_API_KEY", "").strip():
        raise SystemExit("Missing FRED_API_KEY repository secret.")
    weekly_csv, weekly_meta, latest = refresh_weekly()
    money_csv, money_meta = refresh_money()
    # Write only after every required dataset has been validated.
    for name, content in [
        ("weekly.csv", weekly_csv),
        ("status.json", weekly_meta),
        ("money_supply.csv", money_csv),
        ("money_status.json", money_meta),
    ]:
        (DATA / name).write_text(content, encoding="utf-8")
    print(f"Verified H.4.1 data through {latest}; published weekly and money supply datasets.", flush=True)

if __name__ == "__main__":
    main()
