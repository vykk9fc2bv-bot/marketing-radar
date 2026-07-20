"""Deterministic legal/regulatory/brand compliance pre-check.

This is a triage baseline, not legal advice. The result intentionally carries
that limitation so downstream UI cannot present a clean score as approval.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import BASE_DIR

RULES_PATH = BASE_DIR / "data" / "compliance_rules.json"
LEVEL_WEIGHT = {"ok": 0, "warn": 1, "block": 2}


def load_compliance_rules(path: str | Path = RULES_PATH) -> list[dict[str, str]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = payload.get("rules") if isinstance(payload, dict) else None
    if not isinstance(rules, list) or not rules:
        raise ValueError("compliance rules[] is missing or empty")
    seen: set[str] = set()
    normalized: list[dict[str, str]] = []
    for index, rule in enumerate(rules, start=1):
        if not isinstance(rule, dict):
            raise ValueError(f"rule #{index} must be an object")
        required = ("id", "category", "level", "pattern", "message", "suggestion")
        missing = [key for key in required if not isinstance(rule.get(key), str) or not rule[key].strip()]
        if missing:
            raise ValueError(f"rule #{index} missing: {', '.join(missing)}")
        if rule["id"] in seen:
            raise ValueError(f"duplicate compliance rule id: {rule['id']}")
        if rule["category"] not in {"legal", "regulatory", "brand"}:
            raise ValueError(f"{rule['id']}: invalid category")
        if rule["level"] not in {"warn", "block"}:
            raise ValueError(f"{rule['id']}: invalid level")
        try:
            re.compile(rule["pattern"], re.IGNORECASE | re.UNICODE)
        except re.error as exc:
            raise ValueError(f"{rule['id']}: invalid regex: {exc}") from exc
        seen.add(rule["id"])
        normalized.append({key: rule[key].strip() for key in required})
    return normalized


def check_text(text: str, path: str | Path = RULES_PATH) -> dict[str, Any]:
    """Return transparent flags and suggested edits in under one local pass."""
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    stripped = text.strip()
    if not stripped:
        raise ValueError("text must not be empty")
    if len(stripped) > 100_000:
        raise ValueError("text exceeds 100000 characters")
    flags: list[dict[str, Any]] = []
    highest = "ok"
    for rule in load_compliance_rules(path):
        matches = list(re.finditer(rule["pattern"], stripped, re.IGNORECASE | re.UNICODE))
        if not matches:
            continue
        snippets: list[str] = []
        for match in matches[:3]:
            start = max(0, match.start() - 35)
            end = min(len(stripped), match.end() + 35)
            snippets.append(re.sub(r"\s+", " ", stripped[start:end]).strip())
        flag = {
            "id": rule["id"],
            "category": rule["category"],
            "level": rule["level"],
            "message": rule["message"],
            "suggestion": rule["suggestion"],
            "matches": snippets,
        }
        flags.append(flag)
        if LEVEL_WEIGHT[rule["level"]] > LEVEL_WEIGHT[highest]:
            highest = rule["level"]
    categories = {
        category: sum(1 for flag in flags if flag["category"] == category)
        for category in ("legal", "regulatory", "brand")
    }
    suggestions = list(dict.fromkeys(flag["suggestion"] for flag in flags))
    return {
        "level": highest,
        "flags": flags,
        "suggestions": suggestions,
        "categories": categories,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "rule_count": len(load_compliance_rules(path)),
        "disclaimer": "Автоматический pre-check; не является юридическим заключением или разрешением на публикацию.",
    }
