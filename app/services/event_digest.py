"""Sprint 2.5b — event digest renderer.

Reads from the `events` table, writes:
  - data/event_digests/<date>.md    (human-readable, owner-facing)
  - data/event_digests/<date>.json  (machine-readable, for the bank_event_trigger skill)

The date in the filename is the DETECT-FOR date (the date the detector ran
for), not the wall-clock date — so re-running for a past date overwrites the
same files.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from app.config import BASE_DIR
from app.services.event_detector import list_events

DATA_DIR = BASE_DIR / "data"
DIGESTS_DIR = DATA_DIR / "event_digests"
DIGESTS_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "marketing_radar.db"

# Display order (matches the owner's mental model from the planning chat).
EVENT_TYPE_ORDER = [
    "promo_ending_soon",
    "rate_hike",
    "rate_cut",
    "new_product_launched",
    "product_discontinued",
    "cashback_changed",
]

EVENT_TYPE_LABELS = {
    "promo_ending_soon": "Акция заканчивается",
    "rate_hike": "Ставка выросла",
    "rate_cut": "Ставка снижена",
    "new_product_launched": "Новый продукт",
    "product_discontinued": "Продукт удалён",
    "cashback_changed": "Изменение кешбэка",
}

EVENT_TYPE_EMOJI = {
    "promo_ending_soon": "⏰",
    "rate_hike": "📈",
    "rate_cut": "📉",
    "new_product_launched": "🆕",
    "product_discontinued": "❌",
    "cashback_changed": "💳",
}

SEVERITY_BADGE = {
    "info": "ℹ️",
    "warning": "⚠️",
    "critical": "🚨",
}


def _summary(events: list[dict]) -> dict:
    by_type: dict[str, int] = defaultdict(int)
    by_bank: dict[str, int] = defaultdict(int)
    by_severity: dict[str, int] = defaultdict(int)
    for e in events:
        by_type[e["event_type"]] += 1
        by_bank[e["bank"]] += 1
        by_severity[e["severity"]] += 1
    return {
        "by_type": dict(by_type),
        "by_bank": dict(by_bank),
        "by_severity": dict(by_severity),
        "total": len(events),
    }


def _render_markdown(detect_for_date: str, events: list[dict], summary: dict) -> str:
    lines: list[str] = []
    lines.append(f"# События по банкам — {detect_for_date}")
    lines.append("")
    if not events:
        lines.append("_Событий не обнаружено._")
        return "\n".join(lines) + "\n"

    total = summary["total"]
    by_type = summary["by_type"]
    type_bits = " · ".join(
        f"{EVENT_TYPE_LABELS.get(t, t)}: {by_type.get(t, 0)}"
        for t in EVENT_TYPE_ORDER if by_type.get(t)
    )
    lines.append(f"Всего: **{total}** событий. {type_bits}")
    lines.append("")
    if summary["by_severity"].get("critical"):
        lines.append(f"🚨 Critical: {summary['by_severity']['critical']}")
    if summary["by_severity"].get("warning"):
        lines.append(f"⚠️ Warning: {summary['by_severity']['warning']}")
    if summary["by_severity"].get("info"):
        lines.append(f"ℹ️ Info: {summary['by_severity']['info']}")
    lines.append("")

    # Group by event type (in display order), then by bank within.
    grouped: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for e in events:
        grouped[e["event_type"]][e["bank"]].append(e)

    for et in EVENT_TYPE_ORDER:
        if et not in grouped:
            continue
        label = EVENT_TYPE_LABELS.get(et, et)
        emoji = EVENT_TYPE_EMOJI.get(et, "•")
        lines.append(f"## {emoji} {label} ({sum(len(v) for v in grouped[et].values())})")
        lines.append("")
        for bank in sorted(grouped[et].keys()):
            bank_events = grouped[et][bank]
            lines.append(f"### {bank} — {len(bank_events)}")
            for e in bank_events:
                sev_badge = SEVERITY_BADGE.get(e["severity"], "")
                lines.append(f"- {sev_badge} {e['message']}")
                # Optional: source URL / detail
                pl = e.get("payload") or {}
                if pl.get("source_url"):
                    lines.append(f"  - Источник: {pl['source_url']}")
                if pl.get("days_left") is not None:
                    lines.append(f"  - Осталось дней: {pl['days_left']}")
            lines.append("")

    # Banks summary
    if summary["by_bank"]:
        lines.append("## Сводка по банкам")
        lines.append("")
        for bank in sorted(summary["by_bank"].keys()):
            n = summary["by_bank"][bank]
            lines.append(f"- **{bank}**: {n} событий")
        lines.append("")

    return "\n".join(lines) + "\n"


def generate_digest(detect_for_date: str) -> dict:
    """Render open events for `detect_for_date` and write MD+JSON digests.

    Includes every event with `anchor_date <= detect_for_date` so an
    out-of-order re-run still surfaces everything that's currently open.
    """
    events = list_events(target_date=detect_for_date, status="open")
    summary = _summary(events)

    md = _render_markdown(detect_for_date, events, summary)
    md_path = DIGESTS_DIR / f"{detect_for_date}.md"
    json_path = DIGESTS_DIR / f"{detect_for_date}.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "detect_for_date": detect_for_date,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "summary": summary,
                "events": events,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {
        "detect_for_date": detect_for_date,
        "digest_md": str(md_path),
        "digest_json": str(json_path),
        "summary": summary,
        "event_count": len(events),
    }


def get_digest(detect_for_date: str) -> dict:
    md_path = DIGESTS_DIR / f"{detect_for_date}.md"
    json_path = DIGESTS_DIR / f"{detect_for_date}.json"
    if not (md_path.exists() and json_path.exists()):
        digest = generate_digest(detect_for_date)
    else:
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        digest = {
            "detect_for_date": detect_for_date,
            "digest_md": str(md_path),
            "digest_json": str(json_path),
            "summary": raw.get("summary", {}),
            "event_count": raw.get("summary", {}).get("total", 0),
        }
    digest["digest_markdown"] = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    digest["events"] = raw.get("events", []) if json_path.exists() else []
    return digest
