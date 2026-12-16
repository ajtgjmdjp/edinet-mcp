"""Taxonomy-based normalization of raw XBRL/TSV financial data.

Transforms raw parsed data into canonical Japanese financial labels,
grouping values by period (当期/前期). The normalization mappings are
loaded from ``data/taxonomy.yaml``.

Example output after normalization::

    [
        {"科目": "売上高", "当期": 45095325, "前期": 37154298},
        {"科目": "営業利益", "当期": 5352934, "前期": 2725025},
    ]
"""

from __future__ import annotations

import re
from importlib.resources import files as pkg_files
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

import yaml

from edinet_mcp.models import FinancialStatement, PeriodLabel, StatementData, StatementType

# ---------------------------------------------------------------------------
# Taxonomy loading (cached)
# ---------------------------------------------------------------------------

_taxonomy_cache: dict[str, list[dict[str, Any]]] | None = None


def _load_taxonomy() -> dict[str, list[dict[str, Any]]]:
    """Load taxonomy from YAML. Cached after first call."""
    global _taxonomy_cache
    if _taxonomy_cache is not None:
        return _taxonomy_cache

    ref = pkg_files("edinet_mcp").joinpath("data").joinpath("taxonomy.yaml")
    text = ref.read_text(encoding="utf-8")
    _taxonomy_cache = yaml.safe_load(text)
    return _taxonomy_cache


def _build_element_map(
    taxonomy_items: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Build element_name -> taxonomy_item index for fast lookup."""
    index: dict[str, dict[str, Any]] = {}
    for item in taxonomy_items:
        for elem in item["elements"]:
            index[elem] = item
    return index


# ---------------------------------------------------------------------------
# EDINET suffix stripping
# ---------------------------------------------------------------------------

# EDINET appends accounting-standard and section suffixes to XBRL element
# names.  For example ``TotalAssetsIFRSSummaryOfBusinessResults`` is really
# just ``TotalAssets``.  We strip these suffixes so that the element name
# can match the canonical taxonomy entries.

_EDINET_SUFFIXES = (
    "IFRSSummaryOfBusinessResults",
    "JGAAPSummaryOfBusinessResults",
    "USGAAPSummaryOfBusinessResults",
    "SummaryOfBusinessResults",
    "IFRSKeyFinancialData",
    "KeyFinancialData",
    "IFRS",
    "JGAAP",
    "USGAAP",
)

# Section position tags that EDINET appends *after* the standard suffix.
# CA = Current Assets, CL = Current Liabilities, NCA = Non-Current Assets,
# NCL = Non-Current Liabilities, SS = Shareholders' Equity.
# Note: OpeCF / InvCF / FinCF are intentionally excluded because they
# are already part of canonical taxonomy element names.
_EDINET_POSITION_TAGS = ("NCA", "NCL", "CA", "CL", "SS")


def _strip_edinet_suffixes(name: str) -> str:
    """Strip EDINET-specific suffixes from an XBRL element name.

    Examples:
        >>> _strip_edinet_suffixes("TotalAssetsIFRSSummaryOfBusinessResults")
        'TotalAssets'
        >>> _strip_edinet_suffixes("OtherCurrentAssetsCAIFRS")
        'OtherCurrentAssets'
        >>> _strip_edinet_suffixes("DepreciationAndAmortizationOpeCFIFRS")
        'DepreciationAndAmortizationOpeCF'
    """
    # 1. Strip standard/summary suffix
    for suffix in _EDINET_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break

    # 2. Strip position tag (only if something remains)
    for tag in _EDINET_POSITION_TAGS:
        if name.endswith(tag) and len(name) > len(tag):
            name = name[: -len(tag)]
            break

    return name


# ---------------------------------------------------------------------------
# Raw item field extraction
# ---------------------------------------------------------------------------


def _extract_element(item: dict[str, Any]) -> str | None:
    """Extract the XBRL element local name from a raw item.

    Handles multiple column name formats:
    - XBRL path: ``{"element": "Revenue", ...}``
    - EDINET TSV: ``{"要素ID": "jppfs_cor:NetSales", ...}``

    EDINET-specific suffixes (IFRS, SummaryOfBusinessResults, etc.)
    are stripped to allow matching against canonical taxonomy entries.
    """
    for key in ("element", "要素ID", "ElementId"):
        val = item.get(key)
        if val:
            s = str(val)
            # Strip namespace prefix: "jppfs_cor:NetSales" -> "NetSales"
            s = s.rsplit(":", 1)[-1] if ":" in s else s
            return _strip_edinet_suffixes(s)
    return None


def _extract_value(item: dict[str, Any]) -> int | float | None:
    """Extract the numeric value from a raw item."""
    for key in ("value", "値", "Value"):
        val = item.get(key)
        if val is None or val == "":
            continue
        if isinstance(val, int | float):
            return val
        try:
            cleaned = str(val).replace(",", "")
            return int(cleaned)
        except ValueError:
            try:
                return float(cleaned)
            except ValueError:
                pass
    return None


# "Prior1YearDuration", "Prior4YearInstant", "Prior1YTDDuration", "PriorYearDuration"
_PRIOR_CONTEXT = re.compile(r"(?:Prior|Previous)(\d*)")


def _extract_period(item: dict[str, Any]) -> PeriodLabel | None:
    """Determine the period label (当期 or 前期).

    A context with a dimension member other than ``NonConsolidatedMember``
    (segment information, for example) returns ``None``. Otherwise checks
    EDINET TSV's ``相対年度`` column first, then falls back to inspecting
    the XBRL context reference for Prior/Previous keywords.

    Returns ``None`` for non-consolidated (単体) contexts so that
    consolidated data is preferred by default, and for periods older
    than the prior one.
    """
    ctx = str(item.get("context", item.get("コンテキストID", "")))

    # A member other than the non-consolidated one marks a breakdown, not a
    # statement figure: segment information uses contexts such as
    # "CurrentYearDuration_jpcrp030000-asr_E03606-000TotalMember" (#29).
    if "Member" in ctx.replace("NonConsolidatedMember", ""):
        return None

    # EDINET TSV format
    period = str(item.get("相対年度", ""))
    if period in ("当期", "前期", "前々期"):
        return cast("PeriodLabel", period)

    # XBRL context-based detection

    # Skip non-consolidated (単体) data — consolidated figures should
    # be used for companies that report both.  Companies without
    # subsidiaries use plain context IDs without this member.
    if "NonConsolidatedMember" in ctx:
        return None

    # Only the period right before the current one is 前期: the five-year
    # summary of an annual report also has Prior2Year to Prior4Year
    # contexts, which are older (#29).
    prior = _PRIOR_CONTEXT.search(ctx)
    if prior:
        return "前期" if prior.group(1) in ("", "1") else None
    if "LastYear" in ctx:
        return "前期"
    return "当期"


# ---------------------------------------------------------------------------
# Core normalization
# ---------------------------------------------------------------------------


def _normalize_items(
    raw_items: list[dict[str, Any]],
    taxonomy_key: str,
    taxonomy: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Transform raw items into normalized rows.

    Returns:
        Ordered list of dicts ``[{"科目": "売上高", "当期": ..., "前期": ...}, ...]``.
        Returns empty list if no items match the taxonomy.
    """
    taxonomy_items = taxonomy.get(taxonomy_key, [])
    if not taxonomy_items:
        return []

    elem_map = _build_element_map(taxonomy_items)

    # Accumulate: canonical_id -> {period_label: value}
    # NOTE: When multiple values exist for the same element+period
    # (e.g. consolidated vs non-consolidated in XBRL), last-write-wins.
    # This is acceptable because the primary TSV path provides pre-separated
    # data per context, and the XBRL path is only a fallback.
    values: dict[str, dict[str, int | float]] = {}

    for item in raw_items:
        elem_name = _extract_element(item)
        if elem_name is None or elem_name not in elem_map:
            continue

        t_item = elem_map[elem_name]
        cid = t_item["id"]
        val = _extract_value(item)
        period = _extract_period(item)

        if val is not None and period is not None:
            values.setdefault(cid, {})[period] = val

    # Build output in taxonomy display order
    result: list[dict[str, Any]] = []
    for t_item in taxonomy_items:
        cid = t_item["id"]
        if cid not in values:
            continue
        row: dict[str, Any] = {"科目": t_item["label"]}
        row.update(values[cid])
        result.append(row)

    return result


def get_taxonomy_labels(
    statement_type: StatementType = "income_statement",
) -> list[dict[str, str]]:
    """Return available taxonomy labels for a statement type.

    Useful for discovering which labels can be used with
    ``StatementData["label"]`` access.

    Args:
        statement_type: One of ``"income_statement"``, ``"balance_sheet"``,
            or ``"cash_flow"``.

    Returns:
        List of ``{"id": ..., "label": ..., "label_en": ...}`` dicts
        in display order.

    Example::

        >>> from edinet_mcp import get_taxonomy_labels
        >>> labels = get_taxonomy_labels("income_statement")
        >>> labels[0]
        {'id': 'revenue', 'label': '売上高', 'label_en': 'Revenue'}
    """
    taxonomy = _load_taxonomy()
    # Map user-facing names to YAML keys
    key_map = {
        "income_statement": "income_statement",
        "balance_sheet": "balance_sheet",
        "cash_flow_statement": "cash_flow",
        "cash_flow": "cash_flow",
    }
    yaml_key = key_map.get(statement_type, statement_type)
    items = taxonomy.get(yaml_key, [])
    return [
        {"id": item["id"], "label": item["label"], "label_en": item["label_en"]} for item in items
    ]


_alias_cache: dict[str | None, tuple[Mapping[str, str], Mapping[str, str]]] = {}


def get_label_aliases(
    statement_key: str | None = None,
) -> tuple[Mapping[str, str], Mapping[str, str]]:
    """Return bilingual label maps built from the taxonomy.

    Args:
        statement_key: Taxonomy key (``"income_statement"``,
            ``"balance_sheet"``, ``"cash_flow"``) to scope the maps to a
            single statement, or ``None`` for global maps.

    Returns:
        Tuple of read-only ``(en_to_ja, ja_to_en)`` mappings where
        ``en_to_ja`` keys are lowercased English labels (e.g.
        ``"revenue"`` -> ``"売上高"``) and ``ja_to_en`` maps Japanese
        labels to their English form (e.g. ``"売上高"`` -> ``"Revenue"``).
        Cached after first call; the process-wide cache is shared, so the
        returned mappings are immutable views.

    English labels are unique across all statement types, so the global
    ``en_to_ja`` map is unambiguous. A few Japanese labels (e.g. 減損損失)
    appear in both PL and CF with different English forms — the global
    ``ja_to_en`` map prefers the first occurrence in taxonomy order (PL);
    pass ``statement_key`` for exact per-statement translations.
    """
    if statement_key in _alias_cache:
        return _alias_cache[statement_key]

    taxonomy = _load_taxonomy()
    sources = (
        list(taxonomy.values()) if statement_key is None else [taxonomy.get(statement_key, [])]
    )
    en_to_ja: dict[str, str] = {}
    ja_to_en: dict[str, str] = {}
    for items in sources:
        for item in items:
            en_to_ja[item["label_en"].lower()] = item["label"]
            ja_to_en.setdefault(item["label"], item["label_en"])
    _alias_cache[statement_key] = (MappingProxyType(en_to_ja), MappingProxyType(ja_to_en))
    return _alias_cache[statement_key]


_element_statement_cache: Mapping[str, str] | None = None


def get_element_statement_map() -> Mapping[str, str]:
    """Return a map of taxonomy element local names -> statement key.

    Keys are element names as they appear in taxonomy.yaml (already
    suffix-free); callers should apply :func:`_strip_edinet_suffixes`
    to raw instance element names before lookup. Elements listed under
    several statements keep the first occurrence in taxonomy order.
    Cached after first call; the returned mapping is read-only.
    """
    global _element_statement_cache
    if _element_statement_cache is None:
        mapping: dict[str, str] = {}
        for statement_key, items in _load_taxonomy().items():
            for item in items:
                for elem in item["elements"]:
                    mapping.setdefault(elem, statement_key)
        _element_statement_cache = MappingProxyType(mapping)
    return _element_statement_cache


def normalize_statement(stmt: FinancialStatement) -> FinancialStatement:
    """Normalize all statements in a FinancialStatement.

    Creates a new ``FinancialStatement`` where each ``StatementData``
    contains normalized items (科目 / 当期 / 前期) and preserves the
    original raw data in ``raw_items``.

    If normalization finds no matching items for a statement, the
    original raw data is kept in ``items`` as-is.
    """
    taxonomy = _load_taxonomy()

    def _norm(data: StatementData, taxonomy_key: str) -> StatementData:
        if not data or not data.items:
            return data
        normalized = _normalize_items(data.items, taxonomy_key, taxonomy)
        if not normalized:
            # Keep raw data if nothing matched
            return data
        return StatementData(
            items=normalized,
            raw_items=data.items,
            label=data.label,
        )

    return FinancialStatement(
        filing=stmt.filing,
        balance_sheet=_norm(stmt.balance_sheet, "balance_sheet"),
        income_statement=_norm(stmt.income_statement, "income_statement"),
        cash_flow_statement=_norm(stmt.cash_flow_statement, "cash_flow"),
        summary=stmt.summary,
        accounting_standard=stmt.accounting_standard,
    )
