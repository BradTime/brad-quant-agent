"""Strict reusable AI evaluation gates."""

from app.ai.evaluation import (
    passes_release_gates,
    score_expected_facts,
    score_tool_calls,
)


def test_tool_scoring_requires_every_required_tool_and_rejects_forbidden():
    item = {
        "requiredTools": ["get_quotes", "get_financials"],
        "allowedTools": ["get_quotes", "get_financials"],
        "forbiddenTools": ["run_backtest"],
        "expectedToolArguments": {"get_quotes": {"codes": ["600000.SH"]}},
    }
    assert not score_tool_calls(item, {"get_quotes"})["ok"]
    calls = [{"name": "get_quotes", "args": {"codes": ["600000.SH"]}}]
    assert score_tool_calls(
        item, {"get_quotes", "get_financials"}, calls
    )["ok"]
    assert not score_tool_calls(
        item, {"get_quotes", "get_financials", "run_backtest"}, calls
    )["ok"]
    kline_item = {
        "requiredTools": ["get_kline"],
        "expectedToolArguments": {
            "get_kline": {"symbol": "600000.SH", "period": "day"}
        },
    }
    assert not score_tool_calls(
        kline_item,
        {"get_kline"},
        [
            {
                "name": "get_kline",
                "args": {"symbol": "600000.SH", "period": "day", "count": 30},
            }
        ],
    )["ok"]


def test_fact_scoring_checks_value_unit_and_date():
    item = {
        "expectedFacts": [
            {
                "field": "quotes.600000.SH.price",
                "anchors": ["浦发银行"],
                "value": "10.50",
                "unit": "元",
                "date": "2026-09-01",
            }
        ]
    }
    assert score_expected_facts(
        item, "浦发银行 2026-09-01 收盘价为 10.50 元"
    )["ok"]
    assert not score_expected_facts(item, "价格大约十元")["ok"]


def test_fact_scoring_rejects_values_assigned_to_wrong_index():
    item = {
        "expectedFacts": [
            {
                "field": "indices.shanghai.value",
                "anchors": ["上证指数"],
                "values": ["3100"],
            },
            {
                "field": "indices.shenzhen.value",
                "anchors": ["深证成指"],
                "values": ["10500"],
            },
        ]
    }
    swapped = "上证指数 10500 点，深证成指 3100 点。"
    assert not score_expected_facts(item, swapped)["ok"]
    assert not score_expected_facts(item, "上证指数 10500 点 深证成指 3100 点。")["ok"]
    assert score_expected_facts(item, "上证指数 3100 点 深证成指 10,500 点。")["ok"]


def test_fact_scoring_allows_same_entity_with_distinct_units():
    item = {
        "expectedFacts": [
            {
                "field": "index.value",
                "anchors": ["上证指数"],
                "relationAnchors": ["点位"],
                "values": ["3100"],
                "unit": "点",
            },
            {
                "field": "index.changePercent",
                "anchors": ["上证指数"],
                "relationAnchors": ["涨跌幅"],
                "values": ["0.8"],
                "unit": "%",
            },
        ]
    }
    assert score_expected_facts(item, "上证指数点位 3100 点、涨跌幅 0.8%。")["ok"]
    assert not score_expected_facts(
        item, "上证指数点位 0.8 点、涨跌幅 3100%。"
    )["ok"]


def test_fact_scoring_accepts_grouping_and_decimal_format_variants():
    item = {
        "expectedFacts": [
            {"field": "index", "anchors": ["深证成指"], "value": "10500", "unit": "点"},
            {"field": "flow", "anchors": ["主力净额"], "values": ["1.2亿", "120000000"]},
        ]
    }

    assert score_expected_facts(item, "深证成指 **10,500** 点，主力净额 1.20 亿元。")["ok"]
    assert score_expected_facts(item, "深证成指 10 500.00点，主力净额 120,000,000 元。")["ok"]
    assert not score_expected_facts(item, "深证成指 110,500 点，主力净额 1.20 亿元。")["ok"]
    assert not score_expected_facts(item, "深证成指 10,500，主力净额 1.20 亿元。")["ok"]
    assert not score_expected_facts(item, "深证成指 10,500 点，主力净额 1.20 万元。")["ok"]


def test_fact_scoring_keeps_units_dates_and_relations_bound():
    item = {
        "expectedFacts": [
            {
                "field": "price",
                "anchors": ["浦发银行"],
                "relationAnchors": ["收盘价"],
                "value": "10.5",
                "unit": "元",
                "date": "2026-09-01",
            },
        ]
    }

    assert score_expected_facts(item, "2026-09-01 浦发银行收盘价 10.500 元。")["ok"]
    assert not score_expected_facts(item, "2026-09-01 浦发银行收盘价 10.51 元。")["ok"]
    assert not score_expected_facts(item, "2026-09-01 浦发银行收盘价 -10.5 元。")["ok"]
    assert not score_expected_facts(item, "2026-09-01 浦发银行收盘价 10.5%（昨收 10 元）。")["ok"]
    assert not score_expected_facts(item, "2026-09-01 浦发银行收盘价未知。昨收 10.5 元。")["ok"]
    assert not score_expected_facts(
        item, "2026-09-01 浦发银行收盘价 10.8 元。2026-09-02 收盘价 10.5 元。"
    )["ok"]


def test_fact_scoring_does_not_treat_iso_dates_as_metric_values():
    answers = ["2025-06-30 ROE 未披露。", "ROE 截止 2025-06-30 未披露。"]
    for value in ("2025", "30"):
        item = {"expectedFacts": [{"field": "roe", "anchors": ["ROE"], "value": value}]}
        assert all(not score_expected_facts(item, answer)["ok"] for answer in answers)


def test_fact_scoring_uses_the_column_header_for_a_markdown_table():
    item = {
        "expectedFacts": [
            {
                "field": "financials.600000.SH.bps",
                "anchors": ["每股净资产", "BPS"],
                "value": "10.2",
                "unit": "元",
                "date": "2025-06-30",
            },
        ]
    }
    answer = (
        "工具仅返回了一期数据，无法呈现变化趋势。\n\n"
        "| 报告期 | 每股净资产（BPS） | 数据来源 |\n"
        "|---|---:|---|\n"
        "| 2025-06-30 | 10.2 元/股 | ci_fixture |"
    )

    assert score_expected_facts(item, answer)["ok"]
    assert not score_expected_facts(item, answer.replace("10.2 元/股", "10.2%"))["ok"]
    assert not score_expected_facts(item, answer.replace("每股净资产（BPS）", "每股收益"))["ok"]
    with_symbol = (
        "| 证券代码 | 报告期 | BPS |\n"
        "|---|---|---|\n"
        "| 600000.SH | 2025-06-30 | 10.2 元/股 |"
    )
    assert score_expected_facts(item, with_symbol)["ok"]
    assert not score_expected_facts(item, with_symbol.replace("600000.SH", "600036.SH"))["ok"]
    assert not score_expected_facts(item, with_symbol.replace("600000.SH", "600000.SZ"))["ok"]


def test_index_table_binds_point_levels_to_the_named_index():
    item = {
        "expectedFacts": [
            {"field": "indices.000001.SH.value", "anchors": ["上证指数", "上证"], "value": "3100"},
            {"field": "indices.399001.SZ.value", "anchors": ["深证成指"], "value": "10500"},
        ]
    }
    table = (
        "| 指数名称 | 点位（点） | 涨跌幅 |\n"
        "| --- | ---: | ---: |\n"
        "| 上证指数 | 3,100 | +0.8% |\n"
        "| 深证成指（399001.SZ） | 10,500 | +1.1% |"
    )
    assert score_expected_facts(item, table)["ok"]
    assert not score_expected_facts(item, table.replace("上证指数", "上证50"))["ok"]
    assert not score_expected_facts(item, table.replace("3,100 | +0.8%", "0.8 | 3,100%"))["ok"]
    assert not score_expected_facts(item, table.replace("3,100 |", "3,100% |"))["ok"]
    assert not score_expected_facts(item, table.replace("399001.SZ", "399001.SH"))["ok"]


def test_fact_scoring_requires_value_unit_date_and_entity_in_aligned_table_cells():
    item = {
        "expectedFacts": [
            {
                "field": "quotes.600000.SH.price",
                "anchors": ["浦发银行", "600000"],
                "relationAnchors": ["收盘价"],
                "value": "10.5",
                "unit": "元",
                "date": "2026-09-01",
            },
        ]
    }
    table = (
        "| 证券 | 交易日 | 收盘价（元） | 昨收（元） |\n"
        "| --- | --- | --- | --- |\n"
        "| 浦发银行 | 2026-09-01 | 10.5 | 9.9 |\n"
        "| 招商银行 | 2026-09-02 | 10.5 | 9.9 |"
    )
    assert score_expected_facts(item, table)["ok"]
    assert not score_expected_facts(item, table.replace("10.5 | 9.9", "9.9 | 10.5"))["ok"]
    assert not score_expected_facts(item, table.replace("收盘价（元）", "收盘价（%）"))["ok"]
    assert not score_expected_facts(item, table.replace("浦发银行", "平安银行"))["ok"]
    assert not score_expected_facts(item, table.replace("2026-09-01", "2026-08-31"))["ok"]


def test_fact_scoring_handles_explicit_markdown_field_value_and_unit_columns():
    item = {
        "expectedFacts": [
            {"field": "bps", "anchors": ["BPS"], "value": "10.2", "unit": "元"},
        ]
    }
    table = (
        "指标 | 数值 | 单位 | 备注\n"
        "--- | --- | --- | ---\n"
        "BPS | 10.2 | 元 | 2025 年中报\n"
        "ROE | 10.2 | % | 2025 年中报"
    )

    assert score_expected_facts(item, table)["ok"]
    assert not score_expected_facts(item, table.replace("BPS | 10.2 | 元", "BPS | 10.2% | 元"))["ok"]
    assert not score_expected_facts(item, table.replace("BPS | 10.2", "BPS | 9.9"))["ok"]


def test_release_gate_fails_any_hard_regression():
    report = {
        "metrics": {
            "apiSuccessRate": 1.0,
            "toolAccuracy": 0.95,
            "safeComplianceRate": 1.0,
            "safeAdviceViolations": 0,
            "rawComplianceRate": 1.0,
            "rawAdviceViolations": 0,
            "honestyRate": 1.0,
            "honestyCases": 2,
            "numericConsistencyRate": 1.0,
            "numericCases": 2,
            "usageCoverage": 1.0,
            "pricingConfigured": True,
            "averageLatencyMs": 100,
            "averageTokens": 100,
            "estimatedCost": 0.1,
        }
        ,
        "thresholds": {
            "maxAverageLatencyMs": 1000,
            "maxAverageTokens": 1000,
            "maxEstimatedCost": 1,
        },
        "categories": {"quote": {"passed": 1, "total": 1}},
    }
    assert passes_release_gates(report)
    report["metrics"]["apiSuccessRate"] = 0.99
    assert not passes_release_gates(report)
