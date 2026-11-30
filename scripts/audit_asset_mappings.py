"""Read-only coverage audit. Run from the backend root; pass --probe to query providers."""
import argparse
import csv
import json
import math
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

EXCHANGES = {
    "ASX": ".AX", "BME": ".MC", "BMFBOVESPA": ".SA", "HKEX": ".HK",
    "KRX": ".KS", "LSE": ".L", "MIL": ".MI", "OMXCOP": ".CO",
    "OMXHEX": ".HE", "OMXSTO": ".ST", "OSL": ".OL", "SGX": ".SI",
    "SIX": ".SW", "SSE": ".SS", "TSE": ".T", "TSX": ".TO",
    "TWSE": ".TW", "XETR": ".DE",
}
INDEX_OVERRIDES = {
    "SPF": "^SP500-40", "SPN": "^GSPE",
    "NIFTY": "^NSEI", "SENSEX": "^BSESN", "BANKNIFTY": "^NSEBANK",
    "CNXFINANCE": "^CNXFIN", "CNX500": "^CRSLDX",
    "CNXMIDCAP": "NIFTY_MIDCAP_100.NS", "SPX": "^GSPC", "DXY": "DX-Y.NYB",
}
# Issuer-confirmed trading currencies for the exact listings.
# CPG and IHG switched their LSE trading currency in 2026; FFH.U is the USD TSX line.
TRADING_CURRENCY_OVERRIDES = {"LSE:CPG": "USD", "LSE:IHG": "USD", "TSX:FFH.U": "USD"}
YAHOO_CRYPTO_SYMBOLS = {"SUI": "SUI20947-USD", "UNI": "UNI7083-USD"}
OPTION_UNDERLYINGS = {"VIX": "^VIX", "RUT": "^RUT", "SPX": "^SPX"}
FORMAT = re.compile(r'^\s*(\[.*?), \(\) => require\("(\.\./\.\./assets/comp_logos/[^"]+)"\)\.default\],$')
TREASURY = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/"
TREASURY_FEEDS = ("treasury_securities_auctions_v2", "auctions_query")


def read_catalog(mobile):
    manifest = json.loads((mobile / "assets/comp_logos/manifest.json").read_text(encoding="utf-8"))
    registered = {}
    for line in (mobile / "src/assets/marketLogoRegistry.js").read_text(encoding="utf-8").splitlines():
        match = FORMAT.match(line)
        if match:
            public_id, _, _, _, currency = json.loads(match[1] + "]")
            file = match[2].removeprefix("../../assets/comp_logos/")
            if file in registered:
                raise ValueError(f"Duplicate registry path: {file}")
            registered[file] = (public_id, currency)
    files = {row["file"] for row in manifest}
    if len(files) != len(manifest) or files != registered.keys():
        raise ValueError("The manifest and app registry must contain the same unique SVG paths.")
    if len({value[0] for value in registered.values()}) != len(registered):
        raise ValueError("App registry contains duplicate public IDs.")
    return manifest, registered


def yahoo_stock_symbol(item):
    ticker, market = item["identifier"], item["market"]
    if market == "india":
        return ticker + ".NS", ""
    if market == "us":
        return ticker.replace(".", "-"), ""
    exchange, ticker = ticker.split(":", 1)
    if exchange == "EURONEXT":
        notes = item["notes"]
        if "listing data: France." in notes:
            return ticker + ".PA", "Paris candidate inferred from catalog; verify listing venue."
        if "listing data: Netherlands." in notes:
            return ticker + ".AS", "Amsterdam candidate inferred from catalog; verify listing venue."
        if "listing data: Belgium." in notes:
            return ticker + ".BR", "Brussels candidate inferred from catalog; verify listing venue."
        return "", "Resolve exact Euronext listing venue."
    if exchange == "HKEX":
        ticker = ticker.zfill(4)
    return ticker.rstrip(".").replace("_", "-").replace(".", "-") + EXCHANGES[exchange], ""


def choose_mapping(item):
    kind, market, ticker = item["category"], item["market"], item["identifier"]
    if kind == "stocks":
        symbol, note = yahoo_stock_symbol(item)
        return "YAHOO", symbol, "PRICE_HISTORY", note
    if kind == "indices":
        return "YAHOO", INDEX_OVERRIDES.get(ticker, "^" + ticker), "INDEX_LEVEL", ""
    if kind == "etfs":
        return "YAHOO", ticker + (".NS" if market == "india" else ""), "PRICE_HISTORY", ""
    if kind == "mutual-funds":
        return ("MFAPI", ticker, "DAILY_NAV", "") if market == "india" else ("YAHOO", ticker, "DAILY_NAV", "")
    if kind == "bonds":
        if market == "us":
            return "US_TREASURY", ticker, "AUCTION_METADATA", "Secondary-market quote feed still required."
        return "INDIA_GSEC", ticker, "BOND_PRICE", "Confirm a licensed ISIN-level source."
    if kind == "futures-options":
        if market == "india":
            return "NSE_FNO", ticker, "CONTRACT_FAMILY", "Resolve the underlying and fetch contracts separately."
        if ticker.endswith("-OPTIONS"):
            root = ticker.removesuffix("-OPTIONS")
            return "YAHOO", OPTION_UNDERLYINGS.get(root, root), "OPTION_CHAIN", "Query the underlying's options chain, not its spot price."
        return "YAHOO", ticker + "=F", "CONTINUOUS_FUTURES", "Continuous proxy; individual contracts have separate identities."
    if kind == "commodities":
        return "YAHOO", ticker + "=F", "CONTINUOUS_FUTURES", "Benchmark futures proxy."
    if kind == "crypto":
        return "YAHOO", YAHOO_CRYPTO_SYMBOLS.get(ticker, ticker + "-USD"), "PRICE_HISTORY", ""
    raise ValueError(f"Unexpected category: {kind}")


def make_rows(mobile):
    manifest, registered = read_catalog(mobile)
    rows = []
    for item in manifest:
        public_id, currency = registered[item["file"]]
        provider, symbol, data_kind, note = choose_mapping(item)
        rows.append({
            "public_id": public_id,
            "catalog_identifier": item["identifier"],
            "name": item["name"],
            "category": item["category"],
            "market": item["market"],
            "svg_file": item["file"],
            "provider": provider,
            "provider_symbol": symbol,
            "data_kind": data_kind,
            "expected_currency": TRADING_CURRENCY_OVERRIDES.get(public_id, currency),
            "provider_currency": "",
            "provider_name": "",
            "status": "CANDIDATE" if symbol else "MAPPING_REVIEW",
            "evidence": "",
            "notes": note,
        })
    return rows


def fetch_json(url):
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=10) as response:
        return json.load(response)


def probe_mfapi(row):
    result = fetch_json(f"https://api.mfapi.in/mf/{quote(row['provider_symbol'])}")
    meta = result.get("meta") or {}
    row["provider_name"] = meta.get("scheme_name", "")
    if str(meta.get("scheme_code")) != row["provider_symbol"]:
        row["status"] = "MAPPING_REVIEW"
        row["evidence"] = "Scheme code mismatch in response."
        return
    navs = [
        point for point in result.get("data", [])
        if point.get("date") and float(point.get("nav") or 0) > 0
    ]
    if not navs:
        row["status"] = "NO_DATA"
        return
    latest = max(datetime.strptime(point["date"], "%d-%m-%Y").date() for point in navs)
    row.update(provider_currency="INR", status="NAV_VERIFIED",
               evidence=f"Exact scheme code; {len(navs)} NAV observations; latest date {latest.isoformat()}")


def probe_yahoo(row):
    symbol = row["provider_symbol"]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}?range=1mo&interval=1d"
    chart = fetch_json(url).get("chart", {})
    results = chart.get("result") or []
    if not results:
        row.update(status="NO_DATA", evidence=str(chart.get("error") or "Empty chart"))
        return
    series = results[0]
    meta = series["meta"]
    currency = meta.get("currency", "")
    row.update(provider_name=meta.get("longName") or meta.get("shortName") or "", provider_currency=currency)
    expected = row["expected_currency"]
    currency_ok = currency == expected or (currency in {"GBp", "GBX"} and expected == "GBP")
    symbol_ok = meta.get("symbol", "").upper() == symbol.upper()
    allowed_types = {
        "stocks": {"EQUITY"}, "indices": {"INDEX", "CURRENCY"}, "etfs": {"ETF"},
        "mutual-funds": {"MUTUALFUND"}, "crypto": {"CRYPTOCURRENCY"},
        "futures-options": {"FUTURE"}, "commodities": {"FUTURE"},
    }[row["category"]]
    asset_type = meta.get("instrumentType")
    if (
        row["category"] == "etfs" and row["market"] == "india"
        and symbol.endswith(".NS") and meta.get("exchangeName") == "NSI"
    ):
        allowed_types.add("EQUITY")
    close = series.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    bars = sum(isinstance(value, (float, int)) and math.isfinite(value) for value in close)
    price = meta.get("regularMarketPrice")
    row["evidence"] = f"Returned {meta.get('symbol')}; {asset_type}; {currency}; {bars} daily closes"
    if not symbol_ok or not currency_ok or asset_type not in allowed_types:
        row["status"] = "MAPPING_REVIEW"
    elif not isinstance(price, (int, float)) or not math.isfinite(price) or not bars:
        row["status"] = "NO_DATA"
    elif not row["provider_name"]:
        row["status"] = "IDENTITY_REVIEW"
    else:
        row["status"] = "IDENTITY_REVIEW"
        row["evidence"] += "; quote returned; confirm the listing name and venue"
        if currency in {"GBp", "GBX"}:
            row["evidence"] += "; convert pence to GBP before storing"


def probe_treasury(rows):
    remaining = {row["provider_symbol"]: row for row in rows}
    for endpoint in TREASURY_FEEDS:
        if not remaining:
            break
        symbols = ",".join(remaining)
        params = urlencode({
            "filter": f"cusip:in:({symbols})",
            "fields": "cusip,security_type,issue_date,maturity_date",
            "page[size]": 1000,
        })
        for issue in fetch_json(f"{TREASURY}{endpoint}?{params}").get("data", []):
            row = remaining.pop(issue["cusip"], None)
            if row is None:
                continue
            maturity = issue["maturity_date"]
            status = "METADATA_VERIFIED" if row["name"].endswith(maturity) else "MAPPING_REVIEW"
            row.update(provider_currency="USD", status=status,
                       evidence=f"Exact CUSIP; {issue['security_type']}; maturity {maturity}; {endpoint}")
    for row in remaining.values():
        row.update(status="METADATA_NOT_FOUND", evidence="No match in either Treasury auction feed.")


def run_probes(rows):
    treasury_rows = []
    yahoo_blocked = ""
    mfapi_blocked = ""
    for row in rows:
        provider = row["provider"]
        if provider == "US_TREASURY":
            treasury_rows.append(row)
            continue
        if not row["provider_symbol"]:
            continue
        if row["data_kind"] == "OPTION_CHAIN":
            row["status"] = "CHAIN_UNCHECKED"
            continue
        if provider not in {"YAHOO", "MFAPI"}:
            row["status"] = "FEED_REQUIRED"
            continue
        blocked = yahoo_blocked if provider == "YAHOO" else mfapi_blocked
        if blocked:
            row.update(status="PROVIDER_BLOCKED", evidence=blocked)
            continue
        try:
            (probe_yahoo if provider == "YAHOO" else probe_mfapi)(row)
        except HTTPError as error:
            evidence = f"HTTP {error.code}"
            if error.code in {401, 403, 429}:
                if provider == "YAHOO":
                    yahoo_blocked = evidence
                else:
                    mfapi_blocked = evidence
                row.update(status="PROVIDER_BLOCKED", evidence=evidence)
            else:
                row.update(status="NO_DATA" if error.code == 404 else "PROBE_ERROR", evidence=evidence)
        except (URLError, TimeoutError, ValueError, TypeError, KeyError, IndexError) as error:
            row.update(status="PROBE_ERROR", evidence=str(error)[:180])
            # Stop reattempting a provider if its transport is unreachable.
            if isinstance(error, (URLError, TimeoutError)):
                if provider == "YAHOO":
                    yahoo_blocked = row["evidence"]
                else:
                    mfapi_blocked = row["evidence"]
        time.sleep(0.5)
    if treasury_rows:
        try:
            probe_treasury(treasury_rows)
        except (URLError, TimeoutError, ValueError, KeyError) as error:
            for row in treasury_rows:
                if row["status"] == "CANDIDATE":
                    row.update(status="PROBE_ERROR", evidence=str(error)[:180])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mobile", type=Path, default=Path("../WealthMate-AI-Win11-"))
    parser.add_argument("--output", type=Path, default=Path("asset_provider_mapping_audit.csv"))
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    rows = make_rows(args.mobile)
    if args.probe:
        run_probes(rows)
    with args.output.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} instruments: {dict(Counter(row['status'] for row in rows))}")


if __name__ == "__main__":
    main()
