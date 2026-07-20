"""Sprint 2.9 Phase 3 — CBR daily.xml fetcher (currency rates + macro panel).

Source: https://cbr-xml-daily.ru/daily.xml — official Bank of Russia daily
currency rates XML. The site issues a 301 redirect to www.cbr-xml-daily.ru
which our fetcher follows.

Note on the original #8 (key rate panel): cbr-xml-daily.ru exposes exchange
rates only, not the key rate. The key rate lives on cbr.ru/key-rate/ (HTML)
and is also returned via cbr.ru/scripts/XML_KeyRate.asp — current probe of
both is 404, so Phase 3 ships the currency panel and labels the dashboard
"📈 Курсы ЦБ". Real key rate scrape is tracked as Phase 3.1 if needed.

CLI:
  python -m app.services.cbr_parser [YYYY-MM-DD] [--json] [--keep=N]

Idempotency: UNIQUE (date, char_code) makes a re-run a no-op.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

URL_BASE_LATEST = "https://www.cbr-xml-daily.ru/daily_utf8.xml"
HTTP_TIMEOUT_SEC = 10


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MarketingRadar/1.0"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        return resp.read()


def fetch_cbr_xml(date: Optional[str] = None) -> tuple[bytes, dict]:
    """Return (raw_xml, meta). `date` is ignored — daily_utf8.xml always
    returns the most recent rates (ЦБ РФ does not publish on weekends).
    The `date` parameter is kept for CLI/parsing symmetry."""
    url = URL_BASE_LATEST
    raw = _http_get(url)
    return raw, {"url": url, "bytes": len(raw), "fetched_at": datetime.now().isoformat(timespec="seconds")}


def parse_cbr_xml(raw: bytes) -> dict:
    """Return {date, currencies: [{code, name, nominal, value, num_code}, ...]}."""
    root = ET.fromstring(raw)
    date = root.attrib.get("Date", "")
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"
    valutes = root.findall(f"{ns}Valute")
    currencies = []
    for v in valutes:
        char_code = (v.findtext(f"{ns}CharCode") or "").strip()
        num_code = (v.findtext(f"{ns}NumCode") or "").strip()
        nominal_txt = (v.findtext(f"{ns}Nominal") or "1").strip()
        name = (v.findtext(f"{ns}Name") or "").strip()
        value_txt = (v.findtext(f"{ns}Value") or "").strip().replace(",", ".")
        try:
            nominal = int(nominal_txt)
        except ValueError:
            nominal = 1
        try:
            value = float(value_txt) / nominal  # rubles per 1 unit
        except ValueError:
            value = 0.0
        currencies.append({
            "code": char_code,
            "num_code": num_code,
            "nominal": nominal,
            "name": name,
            "value": round(value, 4),
            "raw_value": (v.findtext(f"{ns}Value") or "").strip(),
        })
    return {"date": date, "currencies": currencies}


def upsert_rates(date: str, currencies: list[dict]) -> dict:
    """Idempotent UPSERT into cbr_currency_rates. Returns
    {"written": N, "updated": M}."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    written = 0
    updated = 0
    for c in currencies:
        try:
            cur.execute(
                """INSERT INTO cbr_currency_rates
                       (date, char_code, num_code, nominal, name, value)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(date, char_code) DO UPDATE SET
                       num_code = excluded.num_code,
                       nominal = excluded.nominal,
                       name = excluded.name,
                       value = excluded.value,
                       fetched_at = CURRENT_TIMESTAMP""",
                (date, c["code"], c["num_code"], c["nominal"], c["name"], c["value"]),
            )
            if cur.rowcount > 0:
                # SQLite rowcount semantics for INSERT ... ON CONFLICT DO UPDATE:
                # returns 1 if a new row was inserted OR an existing one was updated.
                # Distinguishing would need a pre-check; treat any change as "written".
                written += 1
        except sqlite3.IntegrityError:
            continue
    conn.commit()
    conn.close()
    return {"written": written}


def fetch_and_save(date: Optional[str] = None) -> dict:
    raw, meta = fetch_cbr_xml(date)
    parsed = parse_cbr_xml(raw)
    if date:
        # Override parsed date with caller date (callers may pass an explicit date)
        parsed["date"] = date
    up = upsert_rates(parsed["date"], parsed["currencies"])
    return {
        "date": parsed["date"],
        "currencies": parsed["currencies"],
        "total": len(parsed["currencies"]),
        "stored": up.get("written", 0),
        "fetched_at": meta["fetched_at"],
    }


def get_cached_rates(date: str, only: Optional[set[str]] = None) -> list[dict]:
    """Read rates for a date from DB. `only` filters by char_code set."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    if only:
        placeholders = ",".join("?" for _ in only)
        cur.execute(
            f"""SELECT char_code, num_code, nominal, name, value
                FROM cbr_currency_rates
                WHERE date = ? AND char_code IN ({placeholders})
                ORDER BY char_code""",
            (date, *sorted(only)),
        )
    else:
        cur.execute(
            """SELECT char_code, num_code, nominal, name, value
                FROM cbr_currency_rates
                WHERE date = ?
                ORDER BY char_code""",
            (date,),
        )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


# Currency codes we surface on the macro panel (front of the order matters).
DEFAULT_PANEL_CODES = ["USD", "EUR", "GBP", "CNY", "JPY", "CHF", "TRY", "KZT"]


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.services.cbr_parser")
    p.add_argument("date", nargs="?", default=None,
                   help="Date YYYY-MM-DD (default: today)")
    p.add_argument("--json", action="store_true", help="JSON output")
    args = p.parse_args(argv)

    try:
        result = fetch_and_save(args.date)
    except (urllib.error.URLError, ET.ParseError, KeyError) as e:
        print(f"ERROR: {type(e).__name__}: {e}")
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"CBR snapshot date={result['date']} total={result['total']} stored={result['stored']}")
        for c in result["currencies"][:10]:
            print(f"  {c['code']:<6} {c['name']:<35}  {c['value']:.4f} ₽/{c['code']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
