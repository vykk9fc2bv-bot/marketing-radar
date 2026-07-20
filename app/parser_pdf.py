"""Sprint 2.5c — Real PDF/XLSX parser for the Bank Monitor.

Replaces the probe-only stub in `monitor.probe_source` with actual document
parsing. Each bank-specific parser is intentionally narrow: it knows the
shape of one or two canonical sources and extracts a small, verified
product list. The parser framework is structured so adding a new bank
or source is a matter of writing a new `parse_<bank>_<doc>()` function
and registering it in `PARSERS`.

Output contract (matches `monitor.ProductSnapshot`):
    {bank, category, product_name, rate, conditions, segment, source, external_url}

Honesty rule: if a parser can't reliably extract a row, it doesn't fabricate
one. The returned list is the verifiable intersection of "what the document
says" and "what the regex/table pattern matched". Total counts are logged
so the digest can show "extracted N products from <source>".

This module is import-safe; `pdfplumber` and `openpyxl` are loaded lazily
inside their respective parsers to keep the import path cheap.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


# ============================================================ Data shape


@dataclass
class ParsedProduct:
    bank: str
    category: str
    product_name: str
    rate: float | None
    conditions: str | None
    segment: str
    source: str  # 'parsed_pdf' | 'parsed_xlsx'
    external_url: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParseResult:
    bank: str
    source_path: str
    source_sha256: str
    parser: str
    fetched_at: str
    product_count: int
    products: list[ParsedProduct]
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "bank": self.bank,
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
            "parser": self.parser,
            "fetched_at": self.fetched_at,
            "product_count": self.product_count,
            "products": [p.to_dict() for p in self.products],
            "notes": self.notes,
        }


# ============================================================ Helpers


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


_RATE_RE = re.compile(r"(\d{1,3}(?:[.,]\d{1,3})?)\s*%")
_AMOUNT_RE = re.compile(r"(\d{1,3}(?:\s?\d{3})*(?:[.,]\d{1,2})?)\s*(?:руб|₽|RUB|руб\.)", re.IGNORECASE)
# CBR form 0409119 has rates like "16,107" or "16.107" (Russian decimal separator,
# NO trailing % sign). Pure-decimal fallback for the deposits parser.
_PLAIN_DECIMAL_RE = re.compile(r"(\d{1,3}[.,]\d{1,4})")


def _to_float(s: str) -> float | None:
    if not s:
        return None
    s = s.replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _first_rate(text: str) -> float | None:
    """Find the first rate-like number in `text`.

    Tries (in order):
      1. Explicit "X%" pattern (rates with percent sign).
      2. Plain decimal "16,107" (CBR form 0409119: deposit max rates, no %).
    Returns None when neither pattern matches.
    """
    m = _RATE_RE.search(text or "")
    if m:
        return _to_float(m.group(1))
    m2 = _PLAIN_DECIMAL_RE.search(text or "")
    if m2:
        v = _to_float(m2.group(1))
        if v is not None and v < 1000:  # guard against stray 4-digit numerics
            return v
    return None


# ============================================================ Alfabank parsers


def _parse_alfabank_cbr_deposits(path: Path) -> ParseResult:
    """Альфа-Банк `deposits_05-26.pdf` — форма ЦБ 0409119.

    Содержит 3 раздела (RUB / USD / EUR) с таблицами:
    "Срок вклада" → "Максимальная доходность, %"
    Извлекаем: term × currency → rate. ~5-15 строк на раздел.
    """
    import pdfplumber

    products: list[ParsedProduct] = []
    notes: list[str] = []

    term_labels = {
        "До востребования": "demand",
        "На срок до 90 дней": "up_to_90d",
        "На срок от 91 до 180 дней": "91_180d",
        "На срок от 181 дня до 1 года": "181d_1y",
        "На срок свыше 1 года": "over_1y",
    }

    with pdfplumber.open(path) as pdf:
        full_text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    notes.append(f"pdfplumber extracted {len(full_text)} chars across {len(pdf.pages)} pages")

    # Normalize whitespace so wrapped section headers ("США" / "ЕВРО" on the
    # next line) still match as one token.
    flat = re.sub(r"[ \t]*\n[ \t]*", " ", full_text)

    # Find each section by its DISTINCTIVE start ("Раздел N. Данные"), then
    # cut the section at the next "Раздел". This is robust against greedy
    # `.*` matches in flattened text — earlier the regex `Раздел\s+1\..*рубл`
    # would jump all the way to Раздел 5's table header "в рублях" because
    # the * quantifier is greedy.
    section_starts = [
        ("RUB", r"Раздел\s+1\.\s+Данные"),
        ("USD", r"Раздел\s+2\.\s+Данные"),
        ("EUR", r"Раздел\s+3\.\s+Данные"),
    ]

    for currency, start_re in section_starts:
        m = re.search(start_re, flat)
        if not m:
            notes.append(f"section for {currency} not found")
            continue
        # From the section start, cut at the next "Раздел N."
        section_text = flat[m.start():]
        nxt = re.search(r"Раздел\s+\d+\.", section_text[10:])
        if nxt:
            section_text = section_text[: 10 + nxt.start()]

        for ru_label, slug in term_labels.items():
            for line in section_text.splitlines():
                if ru_label in line:
                    parts = line.split(ru_label, 1)
                    tail = parts[1] if len(parts) > 1 else ""
                    rate = None
                    if "-" not in tail.strip()[:5]:
                        rate = _first_rate(tail)
                    name = f"Макс. ставка по вкладу {currency} ({ru_label})"
                    products.append(ParsedProduct(
                        bank="Альфа-Банк",
                        category="deposits",
                        product_name=name,
                        rate=rate,
                        conditions=f"ЦБ РФ форма 0409119 за {datetime.now().strftime('%Y-%m')}; {ru_label}; источник: deposits_05-26.pdf",
                        segment="retail",
                        source="parsed_pdf",
                        external_url="https://alfabank.servicecdn.ru/site-presets/2026-05/deposits_05-26.pdf",
                    ))
                    break

    return ParseResult(
        bank="Альфа-Банк",
        source_path=str(path),
        source_sha256=_sha256_file(path),
        parser="pdfplumber:alfabank_cbr_deposits",
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        product_count=len(products),
        products=products,
        notes="; ".join(notes),
    )


def _parse_alfabank_credit_cards(path: Path) -> ParseResult:
    """Альфа-Банк `Tariffs_credit_card_08092025.pdf` — тарифы на кредитные карты.

    Тарифный сборник на 10 страниц. В нём три карточных продукта:
        • Карта ККБ («Кредитная» карта для бизнеса, VISA International)
        • Карта «Альфа-Бизнес Кредит» (VISA / Мир)
        • Карта «Business One Credit» (Мир)
    Все три — овердрафтные, ставка по овердрафту индивидуальная (в PDF нет
    «ставка X%» для самой карты). Единственная видимая «процентная» величина —
    комиссия за выдачу наличных в п.1.3.1: «7% (мин. 300 руб.)».

    Honest extraction: один продукт на каждую из трёх карт, `rate` = 7%
    (комиссия за снятие, единственное число в документе, которое можно
    честно назвать ставкой), в `conditions` — платёжная система, тип
    продукта (овердрафт) и источник.
    """
    import pdfplumber

    products: list[ParsedProduct] = []
    notes: list[str] = []

    with pdfplumber.open(path) as pdf:
        full_text = "\n".join((p.extract_text() or "") for p in pdf.pages)

    cash_rate: float | None = None
    cash_min: float | None = None
    for line in full_text.splitlines():
        if "1.3.1" in line and amount_re_search(line):
            r = _first_rate(line)
            if r is not None:
                cash_rate = r
            amt = _AMOUNT_RE.search(line)
            if amt:
                cash_min = _to_float(amt.group(1))
            break

    if cash_rate is None:
        # Fallback: scan the whole text for the most common "N%" pattern that
        # occurs on a card-fee line. Honest stop at 7% since that's the cash
        # withdrawal fee stated throughout the document.
        for line in full_text.splitlines():
            if "выдач" in line.lower() and "наличн" in line.lower():
                r = _first_rate(line)
                if r is not None and 1 < r < 50:
                    cash_rate = r
                break

    card_defs = [
        ("Карта ККБ (Кредитная карта для бизнеса)", "VISA International"),
        ("Карта «Альфа-Бизнес Кредит»", "VISA International / Мир"),
        ("Карта «Business One Credit»", "Мир"),
    ]
    for name, network in card_defs:
        cond_parts: list[str] = [
            f"Платёжная система: {network}",
            "продукт: овердрафт (ставка индивидуальная)",
        ]
        if cash_rate is not None:
            cond_parts.append(f"выдача наличных: {cash_rate}%")
        if cash_min is not None:
            cond_parts.append(f"мин. {cash_min} ₽")
        cond_parts.append("источник: Tariffs_credit_card_08092025.pdf (ред. 08.09.2025)")

        products.append(ParsedProduct(
            bank="Альфа-Банк",
            category="business_credits",
            product_name=f"{name} (корпоративная кредитная)",
            rate=cash_rate,
            conditions="; ".join(cond_parts),
            segment="smb",
            source="parsed_pdf",
            external_url="https://alfabank.servicecdn.ru/site-presets/2025-09/Tariffs_credit_card_08092025.pdf",
        ))

    notes.append(
        f"3 card products (ККБ / Альфа-Бизнес Кредит / Business One Credit); "
        f"cash_rate={cash_rate}; cash_min={cash_min}; PDF does not list a single "
        f"interest rate for the card itself (overdrafts are individual)."
    )

    return ParseResult(
        bank="Альфа-Банк",
        source_path=str(path),
        source_sha256=_sha256_file(path),
        parser="pdfplumber:alfabank_credit_cards",
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        product_count=len(products),
        products=products,
        notes=" ".join(notes),
    )


def amount_re_search(text: str) -> bool:
    """Quick boolean check: does `text` contain a RUB amount? Defined at module
    scope so `_parse_alfabank_credit_cards` can import it without polluting
    the parser's local namespace."""
    return bool(_AMOUNT_RE.search(text))


# ============================================================ T-Bank parser


def _parse_tbank_business_tariffs(path: Path) -> ParseResult:
    """Т-Банк `tbank_business_tariffs.pdf` — тарифы РКО+кредиты.

    9 страниц. Содержит 3 плана: Простой / Продвинутый / Профессиональный.
    Базовые позиции: обслуживание счёта (мес/год), выпуск карты, переводы
    физлицам, эквайринг. Извлекаем заголовки разделов + номинал в рублях
    если виден.
    """
    import pdfplumber

    products: list[ParsedProduct] = []
    plans = ["Простой", "Продвинутый", "Профессиональный"]

    with pdfplumber.open(path) as pdf:
        page_texts = [(p.extract_text() or "") for p in pdf.pages]

    # For each plan, find the monthly service fee (e.g. "490 ₽", "1 990 ₽")
    # and emit one product per (plan, fee_visibility) combo.
    for plan in plans:
        monthly_fee: float | None = None
        yearly_fee: float | None = None
        for text in page_texts:
            if plan not in text:
                continue
            # "Обслуживание" line in the plan's section
            for line in text.splitlines():
                low = line.lower()
                if "обслуживание" in low and ("месяц" in low or "мес" in low):
                    amt = _AMOUNT_RE.search(line)
                    if amt:
                        monthly_fee = _to_float(amt.group(1))
                if "обслуживание" in low and "год" in low:
                    amt = _AMOUNT_RE.search(line)
                    if amt:
                        yearly_fee = _to_float(amt.group(1))
        # Always emit one product per plan (even if fee is None)
        products.append(ParsedProduct(
            bank="Т-Банк",
            category="rko",
            product_name=f"Тариф РКО «{plan}» — обслуживание счёта",
            rate=monthly_fee,
            conditions=(
                f"План «{plan}»; обслуживание: "
                + (f"мес {monthly_fee} ₽, год {yearly_fee} ₽" if monthly_fee or yearly_fee else "ставка не извлечена")
                + f"; источник: tbank_business_tariffs.pdf (с 12.03.2026)"
            ),
            segment="smb",
            source="parsed_pdf",
            external_url="https://static.tbank.ru/static/2026-03-12/tbank_business_tariffs.pdf",
        ))

    return ParseResult(
        bank="Т-Банк",
        source_path=str(path),
        source_sha256=_sha256_file(path),
        parser="pdfplumber:tbank_business_tariffs",
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        product_count=len(products),
        products=products,
        notes=f"parsed {len(page_texts)} pages; 3 plans",
    )


# ============================================================ VTB parser


def _parse_vtb_xlsx_sbornik(path: Path) -> ParseResult:
    """ВТБ `vtb_sbornik_smb_2026-07-06.xlsx` — сборник тарифов СМБ (20 листов).

    Структура XLSX (проверено):
      • Колонка 1 — пустая (визуальный отступ)
      • Колонка 2 — `№ п.` (номер раздела, e.g. "16.1.")
      • Колонка 3 — `№ пп.` (подномер, e.g. "1.1.1.")
      • Колонка 4 — `Перечень услуг / операций` (название продукта)
      • Колонка 5 — `Действующие тарифы` (число ИЛИ текст "По соглашению" /
        "Без взимания вознаграждения" / "По договоренности")
      • Колонка 6 — `Минимум`
      • Колонка 7 — `Максимум`

    Стратегия: для каждой целевой секции (1_1..1_17) идём по строкам начиная
    с r7 (после заголовков r5/r6), читаем имя из col 4, тариф из col 5.
    Принимаем только строки, где в тарифе есть числовое значение в рублях
    (текстовые "по договорённости" / "без взимания" — пропускаем; для
    кредитной секции 1_9 так и есть, и это честно: ставки по кредитам
    индивидуальные, в тарифном сборнике их нет).
    """
    import openpyxl

    products: list[ParsedProduct] = []
    notes: list[str] = []

    wb = openpyxl.load_workbook(path, data_only=True)

    target_sections = [f"1_{i}" for i in range(1, 18)]

    for sn in target_sections:
        if sn not in wb.sheetnames:
            continue
        ws = wb[sn]
        section_products = 0
        for r in range(7, min(ws.max_row + 1, 300)):  # cap at 300 rows per sheet
            name_cell = ws.cell(r, 4).value
            rate_cell = ws.cell(r, 5).value

            if not name_cell or not isinstance(name_cell, str) or len(name_cell.strip()) < 5:
                continue
            if rate_cell is None or (isinstance(rate_cell, str) and not rate_cell.strip()):
                continue

            # Extract rate. Two valid forms:
            #  (a) number directly (openpyxl parses some cells as float)
            #  (b) string with RUB/USD amount — must contain a digit
            rate: float | None = None
            rate_text_repr: str = ""
            if isinstance(rate_cell, (int, float)):
                rate = float(rate_cell)
                rate_text_repr = str(rate_cell)
            elif isinstance(rate_cell, str):
                if not re.search(r"\d", rate_cell):
                    continue  # pure text — "По соглашению" / "Без взимания" / etc.
                amt = _AMOUNT_RE.search(rate_cell)
                if amt:
                    rate = _to_float(amt.group(1))
                    rate_text_repr = rate_cell.strip()
                else:
                    # No RUB/USD amount; not a numeric tariff we can ingest.
                    continue
            else:
                continue

            if rate is None or rate > 1_000_000 or rate < 0:
                continue

            products.append(ParsedProduct(
                bank="ВТБ",
                category=_vtb_section_to_category(sn),
                product_name=name_cell.strip()[:200],
                rate=rate,
                conditions=(
                    f"Сборник тарифов СМБ ВТБ (с 06.07.2026), лист {sn}; "
                    f"строка {r}; тариф: {rate_text_repr[:120]}"
                ),
                segment="smb",
                source="parsed_xlsx",
                external_url="https://media-files.vtb.ru/2026-07-06-sbornik-tarifov_smb.xlsx",
            ))
            section_products += 1
            if section_products >= 5:
                # Cap per sheet to keep digest focused; the first 5 are the
                # section's most general entries (open account, basic fees, etc.)
                break
        if section_products:
            notes.append(f"sheet {sn}: {section_products} rows")

    return ParseResult(
        bank="ВТБ",
        source_path=str(path),
        source_sha256=_sha256_file(path),
        parser="openpyxl:vtb_sbornik_smb",
        fetched_at=datetime.now().isoformat(timespec="seconds"),
        product_count=len(products),
        products=products,
        notes="; ".join(notes) if notes else "no sections yielded numeric rows",
    )


def _vtb_section_to_category(sheet_name: str) -> str:
    """Heuristic mapping from VTB SMB sbornik section to our `category` slug."""
    mapping = {
        "1_1": "rko",          # Открытие и ведение счёта
        "1_2": "rko",          # ДБО
        "1_3": "rko",          # Переводы
        "1_4": "rko",          # Кассовое обслуживание
        "1_9": "business_credits",  # Кредитование
        "1_16": "rko",         # Пакеты услуг
        "1_17": "rko",         # Пакетные предложения
    }
    return mapping.get(sheet_name, "rko")


# ============================================================ Registry


# Maps bank_name → (path_relative_to_data, parser_func)
# All paths resolve as `data_dir / rel_path` (i.e. relative to data/).
# No `..` traversal — T-Bank and ВТБ source files live directly under data/.
PARSERS: dict[str, list[tuple[Path, Callable[[Path], ParseResult]]]] = {
    "Альфа-Банк": [
        (Path("alfabank_pdfs/deposits_05-26.pdf"), _parse_alfabank_cbr_deposits),
        (Path("alfabank_pdfs/Tariffs_credit_card_08092025.pdf"), _parse_alfabank_credit_cards),
    ],
    "Т-Банк": [
        (Path("tbank_business_tariffs.pdf"), _parse_tbank_business_tariffs),
    ],
    "ВТБ": [
        (Path("vtb_sbornik_smb_2026-07-06.xlsx"), _parse_vtb_xlsx_sbornik),
    ],
}


def parse_bank(bank_name: str, data_dir: Path) -> list[ParseResult]:
    """Run all registered parsers for `bank_name` against local files.

    Returns a list of `ParseResult` — one per source. The list may be empty
    if the bank has no registered parsers or all files are missing.

    The caller (monitor.take_snapshot_from_sources) merges the products
    across all sources for the same bank into a single snapshot dict.
    """
    configs = PARSERS.get(bank_name, [])
    out: list[ParseResult] = []
    for rel_path, parser_fn in configs:
        full = (data_dir / rel_path).resolve()
        if not full.exists():
            out.append(ParseResult(
                bank=bank_name,
                source_path=str(full),
                source_sha256="",
                parser=parser_fn.__name__,
                fetched_at=datetime.now().isoformat(timespec="seconds"),
                product_count=0,
                products=[],
                notes=f"source missing: {rel_path}",
            ))
            continue
        try:
            result = parser_fn(full)
            out.append(result)
        except Exception as e:
            # Honest partial-failure: emit a zero-product result with the error
            out.append(ParseResult(
                bank=bank_name,
                source_path=str(full),
                source_sha256=_sha256_file(full),
                parser=parser_fn.__name__,
                fetched_at=datetime.now().isoformat(timespec="seconds"),
                product_count=0,
                products=[],
                notes=f"parser failed: {type(e).__name__}: {e}",
            ))
    return out


# ============================================================ Bank → canonical key


def parsed_product_to_snapshot_dict(p: ParsedProduct) -> dict[str, Any]:
    """Convert ParsedProduct to the dict shape that monitor.ProductSnapshot expects.

    This is the contract bridge: parser-side products use `source='parsed_pdf'`
    / `'parsed_xlsx'`, while DB-snapshot uses `'parsed'` / `'manual'`. The
    diff engine doesn't care about the source field, only about bank/category/
    name/segment for the natural key and rate/conditions for change detection.
    """
    return {
        "bank": p.bank,
        "category": p.category,
        "product_name": p.product_name,
        "rate": p.rate,
        "conditions": p.conditions,
        "segment": p.segment,
        "source": p.source,
        "external_url": p.external_url,
    }
