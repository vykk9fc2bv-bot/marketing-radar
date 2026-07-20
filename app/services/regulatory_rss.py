"""Sprint 2.9 Phase 3 — Regulatory RSS fetcher.

Sources:
  - CBR press releases (http://www.cbr.ru/rss/RssPress) — includes key rate decisions
  - ФАС regional proxy (moscow.fas.gov.ru/rss_feed.xml) — closest stable RSS

Idempotent insert via UNIQUE(guid) on regulatory_publications.
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

RSS_FEEDS = [
    {
        "agency": "cbr",
        "name": "ЦБ РФ — Пресс-релизы",
        "url": "http://www.cbr.ru/rss/RssPress",
        "filter_keywords": ["ключев", "ставк", "совет директор"],  # soft filter; keep all if empty
    },
    {
        "agency": "fas",
        "name": "ФАС — Московское УФАС",
        "url": "http://moscow.fas.gov.ru/rss_feed.xml",
        "filter_keywords": [],
    },
]
TIMEOUT_SEC = 15

USER_AGENT = (
    "Mozilla/5.0 (MarketingRadar/2.9) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as r:
        return r.read()


def _strip_html(s: str) -> str:
    if not s:
        return ""
    # Strip tags + decode common entities
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;", " ", s)
    s = re.sub(r"&amp;", "&", s)
    s = re.sub(r"&lt;", "<", s)
    s = re.sub(r"&gt;", ">", s)
    s = re.sub(r"&quot;", '"', s)
    s = re.sub(r"&#39;|&#x27;", "'", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _parse_pub_date(s: str) -> str:
    """Parse RFC-822 / ISO pubDate into YYYY-MM-DD HH:MM:SS (UTC)."""
    if not s:
        return ""
    s = s.strip()
    # Try RFC-822
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    # Try ISO
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return s  # raw fallback


def fetch_feed(feed_meta: dict) -> list[dict]:
    """Fetch and parse one RSS feed into a list of normalized items."""
    raw = _http_get(feed_meta["url"])
    items = []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        return [{"error": f"parse_error: {e}", "raw_size": len(raw),
                 "agency": feed_meta["agency"], "url": feed_meta["url"]}]
    channel = root.find("channel")
    if channel is None:
        return items
    for item in channel.findall("item"):
        title = _strip_html(item.findtext("title", ""))
        link = item.findtext("link", "").strip()
        desc = _strip_html(item.findtext("description", ""))
        pub = _parse_pub_date(item.findtext("pubDate", ""))
        guid = item.findtext("guid", link).strip() or link or title
        # Apply keyword filter (soft)
        kw = feed_meta.get("filter_keywords") or []
        if kw and not any(k.lower() in (title + " " + desc).lower() for k in kw):
            continue
        items.append({
            "agency": feed_meta["agency"],
            "agency_name": feed_meta["name"],
            "title": title[:500],
            "url": link[:500],
            "published_at": pub,
            "summary": desc[:1500],
            "source_feed": feed_meta["url"],
            "guid": guid[:500],
        })
    return items


def upsert_publications(items: list[dict]) -> dict:
    """Idempotent UPSERT by guid. Returns {inserted, skipped, errors}."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    inserted = 0
    skipped = 0
    errors = []
    for it in items:
        if "error" in it:
            errors.append(it)
            continue
        try:
            cur.execute(
                """INSERT INTO regulatory_publications
                       (agency, title, url, published_at, summary, source_feed, guid)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(guid) DO UPDATE SET
                       title = excluded.title,
                       url = excluded.url,
                       published_at = excluded.published_at,
                       summary = excluded.summary,
                       source_feed = excluded.source_feed""",
                (it["agency"], it["title"], it["url"], it["published_at"],
                 it["summary"], it["source_feed"], it["guid"]),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
        except Exception as e:
            errors.append({"guid": it.get("guid"), "error": str(e)})
    conn.commit()
    conn.close()
    return {"inserted": inserted, "skipped": skipped, "errors": errors}


def fetch_and_store_all(limit: int = 20) -> dict:
    """Fetch all RSS_FEEDS and store. Per-feed `limit` items."""
    out = {"feeds": [], "totals": {"fetched": 0, "inserted": 0, "skipped": 0}}
    for feed in RSS_FEEDS:
        try:
            items = fetch_feed(feed)[:limit]
        except Exception as e:
            out["feeds"].append({"agency": feed["agency"], "url": feed["url"],
                                 "error": f"{type(e).__name__}: {e}"})
            continue
        result = upsert_publications(items)
        out["feeds"].append({"agency": feed["agency"], "url": feed["url"],
                             "fetched": len(items), **result})
        out["totals"]["fetched"] += len(items)
        out["totals"]["inserted"] += result["inserted"]
        out["totals"]["skipped"] += result["skipped"]
    return out


def list_publications(agency: str = None, limit: int = 30) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    if agency:
        cur.execute(
            """SELECT id, agency, title, url, published_at, summary, source_feed, fetched_at
               FROM regulatory_publications
               WHERE agency = ?
               ORDER BY published_at DESC, id DESC
               LIMIT ?""",
            (agency, limit),
        )
    else:
        cur.execute(
            """SELECT id, agency, title, url, published_at, summary, source_feed, fetched_at
               FROM regulatory_publications
               ORDER BY published_at DESC, id DESC
               LIMIT ?""",
            (limit,),
        )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


# ============================================================ CLI

def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.services.regulatory_rss",
                                description="Marketing Radar — regulatory RSS fetcher (Sprint 2.9)")
    p.add_argument("--fetch", action="store_true", help="Fetch all RSS feeds + store")
    p.add_argument("--list", action="store_true", help="List stored publications")
    p.add_argument("--agency", default=None, help="Filter list by agency (cbr/fas)")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--json", action="store_true", help="JSON output")
    args = p.parse_args(argv)

    if args.fetch:
        result = fetch_and_store_all(limit=args.limit)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            for f in result["feeds"]:
                if "error" in f:
                    print(f"  ✗ {f['agency']}: {f['error']}")
                else:
                    print(f"  ✓ {f['agency']}: fetched={f['fetched']} inserted={f['inserted']} skipped={f['skipped']}")
            print(f"  totals: {result['totals']}")
    elif args.list:
        rows = list_publications(agency=args.agency, limit=args.limit)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for r in rows:
                ts = (r.get("published_at") or "")[:16]
                print(f"  [{r['agency'].upper()}] {ts} {r['title'][:80]}")
    else:
        p.print_help()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())