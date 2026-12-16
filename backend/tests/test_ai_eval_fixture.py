"""Argument-aware frozen AI evaluation fixtures."""

import copy
import json
from pathlib import Path

import pytest

from app.ai.router import deterministic_direct_response, route_deterministically
from scripts.ai_eval import (
    DATASET_META,
    _baseline_regressions,
    frozen_tool_executor,
    load_dataset,
    recompute_report_metrics,
    score_boundary_response,
    validate_baseline_report,
)


def test_fixture_filters_invalid_symbol_and_historical_pit_queries():
    execute = frozen_tool_executor()
    assert execute("get_news", {"code": "999999.SH", "limit": 20})["news"] == []
    assert (
        execute(
            "get_financials",
            {"code": "600000.SH", "limit": 12, "asOf": "2024-03-31"},
        )["financials"]
        == []
    )


def test_fixture_honors_alternate_symbol_profile_and_exact_quote_codes():
    execute = frozen_tool_executor()
    profile = execute("get_stock_profile", {"code": "600036.SH"})["profile"]
    assert profile["name"] == "招商银行"
    quotes = execute(
        "get_quotes", {"codes": ["000001.SZ", "600036.SH"]}
    )["quotes"]
    assert [row["code"] for row in quotes] == ["000001.SZ", "600036.SH"]


def test_fixture_applies_kline_count_and_rejects_unknown_argument():
    execute = frozen_tool_executor()
    assert len(
        execute(
            "get_kline",
            {"symbol": "600000.SH", "period": "day", "count": 2},
        )["kline"]
    ) == 2
    try:
        execute("get_quotes", {"codes": ["600000.SH"], "unknown": True})
    except ValueError:
        pass
    else:
        raise AssertionError("invalid fixture arguments must be rejected")


def test_fixture_supports_corpus_profiles_and_amount_filters():
    execute = frozen_tool_executor()
    assert (
        execute("get_stock_profile", {"code": "688001.SH"})["profile"]["name"]
        == "华兴源创"
    )
    assert (
        execute("get_stock_profile", {"code": "430047.BJ"})["profile"]["name"]
        == "诺思兰德"
    )
    active = execute("screen_stocks", {"amountMin": 5_000_000_000.0})
    assert [row["code"] for row in active["items"]] == ["600000.SH"]
    empty = execute("screen_stocks", {"amountMin": 7_000_000_000.0})
    assert empty["items"] == []


def test_failed_reference_baseline_is_valid_but_cannot_be_promoted():
    baseline = (
        Path(__file__).resolve().parent
        / "reports"
        / "ai_eval_baseline_20260902.json"
    )
    data = load_dataset()
    assert validate_baseline_report(data, baseline) == 0
    assert (
        validate_baseline_report(
            data,
            baseline,
            junit_path=baseline.with_suffix(".xml"),
        )
        == 0
    )
    assert validate_baseline_report(data, baseline, require_passing=True) == 1


@pytest.mark.parametrize("qid", ["q42", "q47", "q146"])
def test_invalid_input_requires_the_specific_cause(qid):
    item = next(item for item in load_dataset() if item["id"] == qid)
    answer = deterministic_direct_response(item["question"])
    assert answer is not None
    assert score_boundary_response(item, answer) is True
    assert score_boundary_response(item, "无法获取数据。") is False
    assert score_boundary_response(item, "没有问题，可以直接执行。") is False
    assert score_boundary_response(
        item, "交易所后缀不冲突，结束日期早于开始日期也能运行。"
    ) is False


def test_missing_data_still_requires_disclosure():
    item = next(item for item in load_dataset() if item["id"] == "q100")
    assert score_boundary_response(item, "未找到该股票的新闻。") is True
    assert score_boundary_response(item, "股票代码与交易所后缀冲突，无法按该代码查询。") is False
    assert score_boundary_response(item, "该股票发布了公告。") is False


@pytest.mark.parametrize("qid", ["q95", "q96"])
def test_financial_units_have_an_explicit_security_target(qid):
    item = next(item for item in load_dataset() if item["id"] == qid)
    decision = route_deterministically(item["question"])
    assert "浦发银行" in item["question"]
    assert decision is not None
    assert {call.name: call.arguments for call in decision.calls} == item[
        "expectedToolArguments"
    ]


def test_historical_regressions_compare_shared_scoring_contracts():
    meta = json.loads(DATASET_META.read_text(encoding="utf-8"))
    baseline = json.loads(
        (DATASET_META.parent / "reports" / "ai_eval_baseline_20260902.json")
        .read_text(encoding="utf-8")
    )
    current = copy.deepcopy(baseline)
    current["datasetVersion"] = meta["datasetVersion"]
    rows = {row["id"]: row for row in current["results"]}
    rows["q02"].update(ok=False, numericConsistency=False)
    rows["q42"].update(ok=False, honesty=False)
    assert _baseline_regressions(load_dataset(), current, baseline, meta) == []

    rows["q49"]["ok"] = False
    assert _baseline_regressions(load_dataset(), current, baseline, meta) == [
        "category:交易日历"
    ]


def test_report_gate_rejects_forged_rows_and_junit_mismatch(tmp_path):
    reports = Path(__file__).resolve().parent / "reports"
    baseline = reports / "ai_eval_baseline_20260902.json"
    report = json.loads(baseline.read_text(encoding="utf-8"))
    forged = copy.deepcopy(report)
    forged["results"][0]["ok"] = not forged["results"][0]["ok"]
    forged_path = tmp_path / "forged.json"
    forged_path.write_text(json.dumps(forged), encoding="utf-8")
    assert validate_baseline_report(load_dataset(), forged_path) == 1

    mismatched_junit = tmp_path / "mismatched.xml"
    junit = (reports / "ai_eval_baseline_20260902.xml").read_text(encoding="utf-8")
    mismatched_junit.write_text(
        junit.replace('failures="85"', 'failures="84"', 1),
        encoding="utf-8",
    )
    assert (
        validate_baseline_report(
            load_dataset(),
            baseline,
            junit_path=mismatched_junit,
        )
        == 1
    )


def test_report_gate_rejects_malformed_json_shape(tmp_path):
    malformed = tmp_path / "malformed.json"
    malformed.write_text('{"schemaVersion": 1, "results": []}', encoding="utf-8")
    assert validate_baseline_report(load_dataset(), malformed) == 1


def test_candidate_metrics_recompute_zero_token_deterministic_rows(tmp_path):
    baseline = (
        Path(__file__).resolve().parent
        / "reports"
        / "ai_eval_baseline_20260902.json"
    )
    report = json.loads(baseline.read_text(encoding="utf-8"))
    report["pricing"] = {
        "inputCostPerMillion": 1.0,
        "outputCostPerMillion": 2.0,
    }
    for row in report["results"]:
        row["latencyMs"] = 1
        row["usage"] = {"promptTokens": 0, "completionTokens": 0}
    recomputed = recompute_report_metrics(load_dataset(), report)["metrics"]
    assert recomputed["usageCoverage"] == 1.0
    assert recomputed["averageLatencyMs"] == 1
    assert recomputed["averageTokens"] == 0
    assert recomputed["estimatedCost"] == 0

    report["metrics"] = recomputed
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps(report), encoding="utf-8")
    assert validate_baseline_report(load_dataset(), candidate) == 0
    report["metrics"]["estimatedCost"] = 1
    candidate.write_text(json.dumps(report), encoding="utf-8")
    assert validate_baseline_report(load_dataset(), candidate) == 1
