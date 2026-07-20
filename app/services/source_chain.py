"""Config-driven parsing-source fallback policy (Sprint 41 #3).

Selection stays deterministic and testable: callers inject coverage facts, while
DB reads and audit writes live in explicit integration helpers.  ``data_source``
metadata is row provenance; ``SourceDecision`` is a bank/batch policy decision.
They are deliberately separate so the UI never calls a manual or bank-direct row
"sravni.ru" merely because a batch fallback was considered.
"""
from __future__ import annotations

import copy
import json
import math
import sqlite3
from pathlib import Path
from typing import Callable, TypedDict

from app.config import BASE_DIR, DATABASE_PATH

DEFAULT_CHAIN = ["bank_website"]
DEFAULT_MIN_COVERAGE = 0.6
DEFAULT_CONFIDENCE = {
    "bank_website": 0.95,
    "sravni_ru": 0.7,
}
LOW_CONFIDENCE_THRESHOLD = 0.9
DEFAULT_CONFIG_PATH = BASE_DIR / "data" / "bank_sources.json"

BANK_NAME_TO_ID = {
    "Альфа-Банк": "alfa",
    "ВТБ": "vtb",
    "Т-Банк": "tbank",
    "СберБанк": "sber",
    "Енисейский объединённый банк": "eod",
    "Енисейский объединенный банк": "eod",
}


class SourceDecision(TypedDict):
    chosen: str
    coverage: float
    fallback_triggered: bool
    all_failed: bool
    attempted: list[str]
    bank_id: str
    confidence: float


CoverageProvider = Callable[[str, str], float]


def _probability(value, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0 or parsed > 1:
        return default
    return parsed


def _derive_bank_id(bank: dict) -> str:
    explicit = str(bank.get("bank_id") or "").strip().lower()
    if explicit:
        return explicit
    name = str(bank.get("name") or "").strip()
    if name in BANK_NAME_TO_ID:
        return BANK_NAME_TO_ID[name]
    slug = "".join(ch for ch in name.casefold() if ch.isalnum())
    return slug or "unknown"


def normalize_sources_config(raw: dict) -> dict:
    """Return an additive normalized copy of legacy/new bank source config."""
    if not isinstance(raw, dict):
        raise ValueError("bank source config must be a JSON object")
    active = raw.get("active_banks", [])
    if not isinstance(active, list):
        raise ValueError("active_banks must be a list")

    normalized = copy.deepcopy(raw)
    normalized_banks: list[dict] = []
    for item in active:
        if not isinstance(item, dict):
            continue
        bank = copy.deepcopy(item)
        bank["bank_id"] = _derive_bank_id(bank)

        chain_raw = bank.get("chain", DEFAULT_CHAIN)
        if not isinstance(chain_raw, list):
            chain_raw = DEFAULT_CHAIN
        chain: list[str] = []
        for value in chain_raw:
            source = str(value or "").strip()
            if source and source not in chain:
                chain.append(source)
        if not chain:
            chain = list(DEFAULT_CHAIN)
        bank["chain"] = chain

        raw_sources = bank.get("sources")
        raw_sources = raw_sources if isinstance(raw_sources, dict) else {}
        sources: dict[str, dict[str, float]] = {}
        for source in chain:
            source_raw = raw_sources.get(source)
            source_raw = source_raw if isinstance(source_raw, dict) else {}
            sources[source] = {
                "confidence": _probability(
                    source_raw.get("confidence"),
                    DEFAULT_CONFIDENCE.get(source, 0.95),
                ),
                "min_coverage": _probability(
                    source_raw.get("min_coverage"), DEFAULT_MIN_COVERAGE
                ),
            }
        bank["sources"] = sources
        normalized_banks.append(bank)

    normalized["active_banks"] = normalized_banks
    normalized.setdefault("rescrape_interval_days", 7)
    return normalized


def load_sources_config(path: str | Path | None = None) -> dict:
    """Load and normalize the shared JSON; a missing file is an empty config."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.exists():
        return normalize_sources_config({"active_banks": []})
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load bank source config {target}: {exc}") from exc
    return normalize_sources_config(raw)


def bank_config(bank_id_or_name: str, config: dict) -> dict:
    key = str(bank_id_or_name or "").strip()
    key_folded = key.casefold()
    for bank in config.get("active_banks", []):
        if str(bank.get("bank_id", "")).casefold() == key_folded:
            return bank
        if str(bank.get("name", "")).casefold() == key_folded:
            return bank
    raise ValueError(f"unknown bank_id: {bank_id_or_name}")


def select_source(
    bank_id: str,
    coverage_provider: CoverageProvider | None = None,
    *,
    config: dict | None = None,
) -> SourceDecision:
    """Select the first source meeting coverage; injected inputs keep this pure.

    With no coverage provider the first configured source is treated as available.
    Runtime integration always injects the SQLite-backed provider.
    """
    cfg = normalize_sources_config(config) if config is not None else load_sources_config()
    bank = bank_config(bank_id, cfg)
    provider = coverage_provider or (lambda _bank_id, _source: 1.0)
    attempted: list[str] = []
    last_source = bank["chain"][-1]
    last_coverage = 0.0

    for source in bank["chain"]:
        attempted.append(source)
        last_source = source
        last_coverage = _probability(provider(bank["bank_id"], source), 0.0)
        source_meta = bank["sources"][source]
        if last_coverage >= source_meta["min_coverage"]:
            return SourceDecision(
                chosen=source,
                coverage=last_coverage,
                fallback_triggered=len(attempted) > 1,
                all_failed=False,
                attempted=attempted,
                bank_id=bank["bank_id"],
                confidence=source_meta["confidence"],
            )

    return SourceDecision(
        chosen=last_source,
        coverage=last_coverage,
        fallback_triggered=True,
        all_failed=True,
        attempted=attempted,
        bank_id=bank["bank_id"],
        confidence=bank["sources"][last_source]["confidence"],
    )


def _row_coverage(row: sqlite3.Row, fields: tuple[str, ...]) -> float:
    present = 0
    for field in fields:
        value = row[field]
        if value is not None and (not isinstance(value, str) or value.strip()):
            present += 1
    return present / len(fields)


def build_sqlite_coverage_provider(
    db_path: str | Path = DATABASE_PATH,
    *,
    config: dict | None = None,
) -> CoverageProvider:
    """Build a deterministic provider from existing row-level provenance."""
    cfg = normalize_sources_config(config) if config is not None else load_sources_config()
    path = str(db_path)

    def coverage(bank_id: str, source: str) -> float:
        bank = bank_config(bank_id, cfg)
        conn = sqlite3.connect(path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            if source == "sravni_ru":
                rows = conn.execute(
                    """SELECT category, product_name, new_value, ext_id
                         FROM product_changes
                        WHERE bank = ? AND lower(COALESCE(source, '')) LIKE '%sravni%'""",
                    (bank["name"],),
                ).fetchall()
                fields = ("category", "product_name", "new_value", "ext_id")
            else:
                rows = conn.execute(
                    """SELECT category, product_name, rate, conditions, segment,
                              external_url
                         FROM products
                        WHERE bank_name = ?
                          AND lower(COALESCE(source, '')) NOT LIKE '%sravni%'
                          AND lower(COALESCE(external_url, '')) NOT LIKE '%sravni.ru%'""",
                    (bank["name"],),
                ).fetchall()
                fields = (
                    "category", "product_name", "rate", "conditions",
                    "segment", "external_url",
                )
            if not rows:
                return 0.0
            return round(sum(_row_coverage(row, fields) for row in rows) / len(rows), 4)
        finally:
            conn.close()

    return coverage


def record_source_decision(
    decision: SourceDecision,
    db_path: str | Path = DATABASE_PATH,
) -> int:
    """Persist one decision using the existing audit_log.details JSON field."""
    details = {
        "bank_id": decision["bank_id"],
        "chosen_source": decision["chosen"],
        "coverage": decision["coverage"],
        "fallback_triggered": decision["fallback_triggered"],
        "all_failed": decision["all_failed"],
        "attempted_chain": decision["attempted"],
        "confidence": decision["confidence"],
    }
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        cursor = conn.execute(
            """INSERT INTO audit_log
                   (user_id, action, entity_type, entity_id, details)
               VALUES (NULL, 'source_chain_selection', 'parsing_source', NULL, ?)""",
            (json.dumps(details, ensure_ascii=False, sort_keys=True),),
        )
        conn.commit()
        return int(cursor.lastrowid)
    finally:
        conn.close()


def source_ui_meta(
    bank_id_or_name: str,
    source: str | None,
    external_url: str | None = None,
    *,
    config: dict | None = None,
) -> dict:
    """Describe actual row provenance for UI; never infer sravni from batch state."""
    source_text = str(source or "").strip()
    evidence = f"{source_text} {external_url or ''}".casefold()
    if source_text.casefold() == "manual":
        selected = "manual"
        confidence = 1.0
        label = "Ручной ввод"
    else:
        cfg = normalize_sources_config(config) if config is not None else load_sources_config()
        try:
            bank = bank_config(bank_id_or_name, cfg)
        except ValueError:
            bank = {"sources": {}}
        selected = "sravni_ru" if "sravni" in evidence else "bank_website"
        source_meta = bank["sources"].get(selected, {
            "confidence": DEFAULT_CONFIDENCE.get(selected, 0.95),
            "min_coverage": DEFAULT_MIN_COVERAGE,
        })
        confidence = source_meta["confidence"]
        label = "Сравни.ру" if selected == "sravni_ru" else "Сайт банка"
    return {
        "source_name": selected,
        "source_label": label,
        "confidence": confidence,
        "low_confidence": confidence < LOW_CONFIDENCE_THRESHOLD,
    }


def low_confidence_badge(data_source: dict) -> dict:
    show = _probability(data_source.get("confidence"), 1.0) < LOW_CONFIDENCE_THRESHOLD
    return {
        "show": show,
        "text": "⚠️ низкая уверенность" if show else "",
        "class_name": "source-confidence-warning" if show else "",
    }


__all__ = [
    "SourceDecision",
    "bank_config",
    "build_sqlite_coverage_provider",
    "load_sources_config",
    "low_confidence_badge",
    "normalize_sources_config",
    "record_source_decision",
    "select_source",
    "source_ui_meta",
]
