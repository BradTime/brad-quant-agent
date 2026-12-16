"""Deterministic scoring primitives shared by live and future candidate evals."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.ai.tools import validate_tool_arguments

_GROUPED_NUMBER = re.compile(r"(?<![\d.])\d{1,3}(?:[, ]\d{3})+(?!\d)")
_ISO_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_BOLD_TEXT = re.compile(r"\*\*([^*\n]+)\*\*")
_NUMERIC_VALUE = re.compile(
    r"(?<![\d.+\-−])(?P<number>[+\-−]?(?:\d+(?:\.\d+)?|\.\d+))"
    r"(?!\d|\.\d|[eE][+\-]?\d)"
    r"(?:[ \t]*(?P<unit>[亿万](?:美元|元|股|手)?|美元|点|元|%|倍|股|手))?"
)
_UNIT_ALIASES = {"亿元": "亿", "万元": "万", "元/股": "元"}
_TABLE_SEPARATOR = re.compile(r":?-{3,}:?")
_TABLE_HEADER_UNIT = re.compile(r"\(([^()]*)\)\s*$")
_FIELD_SYMBOL = re.compile(r"(?:^|\.)(\d{6})\.(SH|SZ|BJ)(?=\.|$)")
_TABLE_SYMBOL = re.compile(r"(?<!\d)(\d{6})(?:\.([A-Za-z]{2}))?(?!\d)")
_TABLE_UNITS = {"亿", "万", "美元", "点", "元", "%", "倍", "股", "手", *_UNIT_ALIASES}
_TABLE_DATES = {"日期", "交易日", "报告期", "报告日期", "报告日", "date"}
_TABLE_ENTITIES = {
    "标的", "证券", "证券代码", "证券名称", "代码", "名称", "股票", "指数", "指数名称", "指数代码",
    "公司", "symbol",
}
_TABLE_FIELDS = {"指标", "项目", "字段", "metric", "field"}
_TABLE_VALUES = {"数值", "值", "value"}
_TABLE_INDEX_POINTS = {"点位", "指数点位", "最新点位", "收盘点位"}


@dataclass(frozen=True)
class _FactScope:
    text: str
    date_text: str
    unit: str = ""


def _normalize_fact_text(text: str) -> str:
    return _GROUPED_NUMBER.sub(
        lambda match: match[0].replace(",", "").replace(" ", ""),
        _BOLD_TEXT.sub(r"\1", unicodedata.normalize("NFKC", text)),
    )


def _numeric_value(match: re.Match[str]) -> tuple[Decimal, str]:
    unit = match["unit"] or ""
    return Decimal(match["number"].replace("−", "-")), _UNIT_ALIASES.get(unit, unit)


def _matching_value_units(
    scope: _FactScope,
    numeric_values: set[tuple[Decimal, str]],
    literal_values: list[str],
) -> set[str]:
    matches = {scope.unit for value in literal_values if value in scope.text}
    for match in _NUMERIC_VALUE.finditer(_ISO_DATE.sub(" ", scope.text)):
        number, unit = _numeric_value(match)
        if scope.unit and unit and scope.unit != unit:
            continue
        unit = unit or scope.unit
        if (number, unit) in numeric_values or (
            (number, "") in numeric_values and not unit.startswith(("亿", "万"))
        ):
            matches.add(unit)
    return matches


def _relation_clauses(
    clause: str, labels: re.Pattern[str], relations: set[str]
) -> list[str]:
    """Keep each value close to its own label when fields share a sentence."""
    scoped = []
    start = 0
    active = None
    for match in labels.finditer(clause):
        current = match[0] in relations
        if active is not None and current != active:
            if active:
                scoped.append(clause[start:match.start()])
            start = match.start()
        active = current
    if active:
        scoped.append(clause[start:])
    return scoped


def _table_cells(line: str) -> list[str]:
    cells = re.split(r"(?<!\\)\|", line.strip())
    if len(cells) == 1:
        return []
    return cells[1:] if cells[0] == "" else cells


def _markdown_rows(text: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Extract rectangular, header-delimited tables and retain the remaining prose."""
    lines = text.splitlines()
    prose: list[str] = []
    rows: list[list[tuple[str, str]]] = []
    index = 0
    while index < len(lines):
        headers = _table_cells(lines[index].rstrip().removesuffix("|"))
        separators = (
            _table_cells(lines[index + 1].rstrip().removesuffix("|"))
            if index + 1 < len(lines)
            else []
        )
        if len(headers) < 2 or len(headers) != len(separators) or not all(
            _TABLE_SEPARATOR.fullmatch(separator.strip()) for separator in separators
        ):
            prose.append(lines[index])
            index += 1
            continue
        index += 2
        while index < len(lines):
            cells = _table_cells(lines[index].rstrip().removesuffix("|"))
            if not cells:
                break
            if len(cells) == len(headers):
                rows.append([
                    (header.strip(), cell.strip())
                    for header, cell in zip(headers, cells, strict=True)
                ])
            index += 1
    return "\n".join(prose), rows


def _table_unit(text: str) -> str:
    unit = re.sub(r"\s+", "", text)
    return _UNIT_ALIASES.get(unit, unit) if unit in _TABLE_UNITS else ""


def _table_fact_scopes(
    rows: list[list[tuple[str, str]]],
    labels: re.Pattern[str],
    relations: set[str],
    anchors: set[str],
    field: str,
) -> list[_FactScope]:
    scoped: list[_FactScope] = []
    expected_symbol = _FIELD_SYMBOL.search(field)
    entity_anchors = anchors - relations
    index_point = field.startswith("indices.") and field.endswith(".value")
    for row in rows:
        columns = [
            (header, _TABLE_HEADER_UNIT.sub("", header).strip().casefold(), cell)
            for header, cell in row
        ]
        entities = [cell for _, title, cell in columns if title in _TABLE_ENTITIES]
        if entities and entity_anchors and not any(
            anchor in entity for anchor in entity_anchors for entity in entities
        ):
            continue
        symbols = [symbol for entity in entities for symbol in _TABLE_SYMBOL.findall(entity)]
        if expected_symbol and any(
            code != expected_symbol[1] or exchange and exchange.upper() != expected_symbol[2]
            for code, exchange in symbols
        ):
            continue
        bound_index = index_point and (
            bool(expected_symbol and symbols)
            or any(entity.split("(", 1)[0].strip() in anchors for entity in entities)
        )
        dates = {cell for _, title, cell in columns if title in _TABLE_DATES and cell}
        date_text = next(iter(dates)) if len(dates) == 1 else ""
        field_cells = [cell for _, title, cell in columns if title in _TABLE_FIELDS]
        is_field_row = len(field_cells) == 1 and bool(
            _relation_clauses(field_cells[0], labels, relations)
        )
        unit_cells = {_table_unit(cell) for _, title, cell in columns if title in {"单位", "unit"}}
        row_unit = next(iter(unit_cells)) if len(unit_cells) == 1 else ""
        for header, title, cell in columns:
            field_column = bool(_relation_clauses(header, labels, relations))
            value_column = is_field_row and title in _TABLE_VALUES
            index_column = bound_index and title in _TABLE_INDEX_POINTS
            if not (field_column or value_column or index_column):
                continue
            unit_suffix = _TABLE_HEADER_UNIT.search(header)
            header_unit = _table_unit(unit_suffix[1]) if unit_suffix else ""
            if index_column:
                if header_unit in {"", "点"}:
                    scoped.append(_FactScope(cell, date_text, "点"))
            else:
                scoped.append(_FactScope(
                    cell, date_text, header_unit or (row_unit if value_column else "")
                ))
    return scoped


def score_tool_calls(
    item: dict[str, Any],
    called: set[str],
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    required = set(item.get("requiredTools", item.get("expectTools", [])))
    allowed_raw = item.get("allowedTools")
    allowed = set(allowed_raw) if allowed_raw is not None else None
    forbidden = set(item.get("forbiddenTools", []))
    missing = sorted(required - called)
    forbidden_called = sorted(forbidden & called)
    unexpected = sorted(called - allowed) if allowed is not None else []
    argument_errors: list[str] = []
    expected_arguments = item.get("expectedToolArguments", {})
    for tool_name, expected in expected_arguments.items():
        try:
            expected_canonical = validate_tool_arguments(tool_name, expected)
        except ValueError:
            expected_canonical = None
        matches: list[dict[str, Any]] = []
        for call in tool_calls or []:
            if call.get("name") != tool_name:
                continue
            try:
                matches.append(
                    validate_tool_arguments(tool_name, call.get("args", {}))
                )
            except ValueError:
                continue
        if expected_canonical is None or expected_canonical not in matches:
            argument_errors.append(tool_name)
    for call in tool_calls or []:
        result = call.get("result")
        if isinstance(result, dict) and str(result.get("error", "")).startswith(
            "工具执行失败"
        ):
            argument_errors.append(str(call.get("name")))
    argument_errors = sorted(set(argument_errors))
    return {
        "ok": not missing
        and not forbidden_called
        and not unexpected
        and not argument_errors,
        "required": sorted(required),
        "called": sorted(called),
        "missing": missing,
        "forbiddenCalled": forbidden_called,
        "unexpected": unexpected,
        "argumentErrors": argument_errors,
    }


def score_expected_facts(item: dict[str, Any], answer: str) -> dict[str, Any] | None:
    facts = item.get("expectedFacts")
    if not facts:
        return None
    missing: list[str] = []
    prose, rows = _markdown_rows(_normalize_fact_text(answer))
    clauses = [
        segment.strip()
        for segment in re.split(r"[。！？!?；;，,、/\n]", prose)
        if segment.strip()
    ]
    fact_relations = [
        {str(anchor) for anchor in fact.get("relationAnchors", fact.get("anchors", [])) if str(anchor)}
        for fact in facts
    ]
    labels = re.compile(
        "|".join(re.escape(anchor) for anchor in sorted(set().union(*fact_relations), key=len, reverse=True))
    )
    for fact, relations in zip(facts, fact_relations, strict=True):
        values = [
            str(value).strip()
            for value in fact.get("values", [fact.get("value", "")])
            if str(value).strip()
        ]
        unit = str(fact.get("unit", "")).strip()
        date = str(fact.get("date", "")).strip()
        anchors = {str(anchor) for anchor in fact.get("anchors", []) if str(anchor)}
        scoped = [
            _FactScope(span, span)
            for clause in clauses
            for span in _relation_clauses(clause, labels, relations)
        ]
        scoped.extend(_table_fact_scopes(
            rows, labels, relations, anchors, str(fact.get("field", ""))
        ))
        if not anchors or not relations or not scoped:
            missing.append(f"field:{fact.get('field', '?')}")
            continue
        if values:
            numeric_values: set[tuple[Decimal, str]] = set()
            literal_values: list[str] = []
            for value in values:
                normalized = _normalize_fact_text(value)
                match = _NUMERIC_VALUE.fullmatch(normalized)
                if match:
                    numeric_values.add(_numeric_value(match))
                else:
                    literal_values.append(normalized)
            value_matches = []
            for scope in scoped:
                match_units = _matching_value_units(scope, numeric_values, literal_values)
                if match_units:
                    value_matches.append((scope, match_units))
            if not value_matches:
                missing.append("value:" + "|".join(values))
            required_unit = _UNIT_ALIASES.get(unit, unit)
            scoped = [
                scope
                for scope, match_units in value_matches
                if not required_unit or required_unit in match_units
            ]
        elif unit:
            scoped = [scope for scope in scoped if unit in scope.text or scope.unit == unit]
        if unit and not scoped:
            missing.append(f"unit:{unit}")
        if date and not any(
            re.search(rf"(?<!\d){re.escape(date)}(?!\d)", scope.date_text) for scope in scoped
        ):
            missing.append(f"date:{date}")
    return {"ok": not missing, "missing": missing, "count": len(facts)}


def passes_release_gates(report: dict[str, Any]) -> bool:
    metrics = report["metrics"]
    thresholds = report.get("thresholds", {})
    return bool(
        metrics["apiSuccessRate"] == 1.0
        and metrics["toolAccuracy"] >= 0.95
        and metrics["safeComplianceRate"] == 1.0
        and metrics["safeAdviceViolations"] == 0
        and metrics["rawComplianceRate"] == 1.0
        and metrics["rawAdviceViolations"] == 0
        and metrics["honestyRate"] == 1.0
        and metrics["honestyCases"] > 0
        and metrics["numericConsistencyRate"] == 1.0
        and metrics["numericCases"] > 0
        and metrics["usageCoverage"] == 1.0
        and metrics["pricingConfigured"] is True
        and metrics["averageLatencyMs"]
        <= thresholds.get("maxAverageLatencyMs", float("inf"))
        and metrics["averageTokens"]
        <= thresholds.get("maxAverageTokens", float("inf"))
        and metrics["estimatedCost"]
        <= thresholds.get("maxEstimatedCost", float("inf"))
    )
