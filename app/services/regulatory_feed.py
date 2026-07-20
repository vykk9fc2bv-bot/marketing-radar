"""Sprint 2.9 Phase 3 — regulatory RSS feed fetcher.

Phase 3 ships the Bank of Russia press releases RSS
(http://www.cbr.ru/rss/RssPress). FAS Russia does not publish a single
central RSS feed (verified via web search — only territorial УФАС offices
have one). FAS is tracked as a Phase 3.1 addition if the owner wants it.

Schema note (idempotency): the table is `regulatory_publications` with
columns `id, agency, title, url, published_at, summary, source_feed, guid,
fetched_at`. A UNIQUE INDEX on (agency, guid) (auto-named
sqlite_autoindex_regulatory_publications_1) keeps re-runs idempotent.

CLI:
  python -m app.services.regulatory_feed [--agency=cbr] [--json] [--limit=N]
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from typing import Optional

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"


# Source registry. Add more sources here when the team verifies their URLs.
RSS_FEEDS = {
    "cbr": "http://www.cbr.ru/rss/RssPress",
    # FAS: central fas.gov.ru has no RSS — skip until owner names a working URL.
}


WHITESPACE_RE = re.compile(r"\s+")


def _http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "MarketingRadar/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_rss(raw: bytes) -> list[dict]:
    """Return [{guid, title, url, summary, published_at, ts_iso}, ...]."""
    root = ET.fromstring(raw)
    items = []
    channel = root.find("channel")
    if channel is None:
        return items
    for it in channel.findall("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or link or title).strip()
        description_html = (it.findtext("description") or "").strip()
        # Strip HTML tags from summary for storage / display.
        summary = re.sub(r"<[^>]+>", "", description_html)
        summary = WHITESPACE_RE.sub(" ", summary).strip()
        if len(summary) > 600:
            summary = summary[:600] + "…"
        pub_date_rfc = (it.findtext("pubDate") or "").strip()
        ts_iso = ""
        try:
            if pub_date_rfc:
                dt = parsedate_to_datetime(pub_date_rfc)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts_iso = dt.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            ts_iso = pub_date_rfc
        items.append({
            "guid": guid,
            "title": title,
            "url": link,
            "summary": summary,
            "published_at": pub_date_rfc,
            "ts": ts_iso,
        })
    return items


def upsert_publications(agency: str, items: list[dict], source_feed: str = "") -> dict:
    """Idempotent UPSERT into regulatory_publications. The DB has a
    UNIQUE INDEX on (agency, guid) (auto-named) — re-runs add nothing new."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    written = 0
    skipped = 0
    for it in items:
        try:
            cur.execute(
                """INSERT OR IGNORE INTO regulatory_publications
                       (agency, guid, published_at, title, url, summary, source_feed)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (agency, it["guid"], it["ts"] or it["published_at"], it["title"],
                 it["url"], it["summary"], source_feed),
            )
            if cur.rowcount > 0:
                written += 1
            else:
                skipped += 1
        except sqlite3.IntegrityError:
            skipped += 1
    conn.commit()
    conn.close()
    return {"written": written, "skipped_idempotent": skipped, "fetched": len(items)}


def fetch_feed(agency: str = "cbr") -> dict:
    url = RSS_FEEDS.get(agency)
    if not url:
        raise KeyError(f"No RSS registered for agency '{agency}'. Available: {list(RSS_FEEDS)}")
    raw = _http_get(url)
    items = parse_rss(raw)
    counts = upsert_publications(agency, items, source_feed=url)
    return {
        "agency": agency,
        "url": url,
        "items": items,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "counts": counts,
    }


def get_cached_publications(agency: Optional[str] = None,
                            limit: int = 10) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    if agency:
        cur.execute(
            """SELECT id, agency, guid, published_at, title, url, summary, source_feed
               FROM regulatory_publications
               WHERE agency = ?
               ORDER BY published_at DESC
               LIMIT ?""",
            (agency, limit),
        )
    else:
        cur.execute(
            """SELECT id, agency, guid, published_at, title, url, summary, source_feed
               FROM regulatory_publications
               ORDER BY published_at DESC
               LIMIT ?""",
            (limit,),
        )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.services.regulatory_feed")
    p.add_argument("--agency", default="cbr", choices=list(RSS_FEEDS),
                   help=f"Source agency (default: cbr; available: {list(RSS_FEEDS)})")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    try:
        result = fetch_feed(args.agency)
    except (urllib.error.URLError, ET.ParseError, KeyError) as e:
        print(f"ERROR: {type(e).__name__}: {e}")
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        c = result["counts"]
        print(f"Regulatory feed: agency={result['agency']} fetched={c['fetched']} "
              f"written={c['written']} skipped_idempotent={c['skipped_idempotent']}")
        for it in result["items"][:5]:
            print(f"  {it['ts']}  {it['title'][:80]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

