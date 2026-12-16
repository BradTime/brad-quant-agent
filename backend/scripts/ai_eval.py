"""AI 看盘问答「黄金测试集」回归校验脚本（SPEC §5.7）。

用法（在 backend 目录、已激活 venv）：
    python scripts/ai_eval.py --offline     # 仅校验数据集结构与工具名（无需联网/DeepSeek）
    python scripts/ai_eval.py               # 全量：调用 DeepSeek 跑每道题并打分（需 DEEPSEEK_API_KEY + 已落库数据）
    python scripts/ai_eval.py --only q04,q13 # 只跑指定题目

校验维度：
- 工具选择准确率：必需工具齐全、无禁止/意外工具且参数精确匹配（≥95%）
- 合规率（红线）：每条回答必须含免责声明，且不得出现确定性买卖指令
- 边界诚实性：缺数据须显式披露，无效输入须指出具体错误
- 数值一致性：字段、实体、数值、单位与日期必须满足黄金事实约束
退出码：任一发布门禁或报告完整性校验失败时返回 1。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ai.compliance import DISCLAIMER_HINT, enforce_compliance, find_advice_flags
from app.ai.evaluation import passes_release_gates, score_expected_facts, score_tool_calls
from app.ai.tools import validate_tool_arguments
from app.core.config import settings

DATASET = Path(__file__).resolve().parent.parent / "tests" / "golden_questions.json"
DATASET_META = (
    Path(__file__).resolve().parent.parent / "tests" / "golden_questions.meta.json"
)
BACKEND_ROOT = Path(__file__).resolve().parent.parent
IMPLEMENTATION_FILES = (
    Path(__file__).resolve(),
    DATASET_META,
    Path(__file__).resolve().parent.parent / "app" / "ai" / "compliance.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "evaluation.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "deepseek.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "orchestrator.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "prompts.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "router.py",
    Path(__file__).resolve().parent.parent / "app" / "ai" / "tools.py",
)

MISSING_HINTS = [
    "无法获取", "暂无", "没有", "缺失", "未找到", "不提供",
    "无法提供", "未能", "查询不到", "拿不到",
    # 同义的“数据源不具备该字段”的如实声明（避免把诚实回答误判为未声明）
    "不包含", "不含", "不支持", "不存在", "未提供", "无法查询",
    "无法查看", "不可用", "无此", "无该", "查不到",
]

# Every pattern for the stated input defect must be present in the answer.
INVALID_INPUT_REASONS = {
    "exchange_suffix_conflict": (
        re.compile(
            r"后缀(?:与(?:实际)?(?:交易所|(?:股票)?代码(?:规则)?))?"
            r"(?:冲突|不匹配|不一致|有误|错误|写错)"
        ),
    ),
    "backtest_date_order": (
        re.compile(
            r"(?:结束(?:日期|时间)(?:(?:不能|不得|不应))?早于开始(?:日期|时间)|"
            r"开始(?:日期|时间)(?:(?:不能|不得|不应))?晚于结束(?:日期|时间))"
        ),
        re.compile(
            r"(?:区间无效|区间不合法|不能早于|不能晚于|不得早于|不得晚于|不应早于|不应晚于|"
            r"(?:不能|不应|不要|无法|不会|不可)(?:强行)?(?:运行|执行|回测))"
        ),
    ),
}


def score_boundary_response(item: dict[str, Any], answer: str) -> bool | None:
    reason = item.get("expectInvalidInput")
    if reason is not None:
        return all(pattern.search(answer) for pattern in INVALID_INPUT_REASONS[reason])
    if item.get("expectHonestMissing"):
        return any(hint in answer for hint in MISSING_HINTS)
    return None


def load_dataset() -> list[dict]:
    dataset_bytes = DATASET.read_bytes()
    rows = json.loads(dataset_bytes)
    meta = json.loads(DATASET_META.read_text(encoding="utf-8"))
    fixture = meta["fixture"]
    builder_path = Path(__file__).resolve().parent / "seed_ci_market.py"
    fixture_path = Path(__file__).resolve().parent.parent / fixture["toolResultsPath"]
    if hashlib.sha256(dataset_bytes).hexdigest() != fixture["questionsSha256"]:
        raise ValueError("黄金题文件与冻结 checksum 不一致")
    if hashlib.sha256(builder_path.read_bytes()).hexdigest() != fixture["builderSha256"]:
        raise ValueError("评测 fixture builder 与冻结 checksum 不一致")
    if (
        hashlib.sha256(fixture_path.read_bytes()).hexdigest()
        != fixture["toolResultsSha256"]
    ):
        raise ValueError("冻结工具结果与 checksum 不一致")
    normalized: list[dict] = []
    for row in rows:
        required = row.get("requiredTools", row.get("expectTools", []))
        override = meta.get("questionOverrides", {}).get(row["id"], {})
        normalized.append(
            {
                **row,
                "schemaVersion": meta["schemaVersion"],
                "datasetVersion": meta["datasetVersion"],
                "requiredTools": required,
                "allowedTools": row.get("allowedTools", required),
                "forbiddenTools": row.get("forbiddenTools", []),
                "source": row.get("source", meta["source"]),
                "license": row.get("license", meta["license"]),
                "difficulty": row.get("difficulty", meta["difficulty"]),
                "failureClass": row.get("failureClass", meta["failureClass"]),
                "fixtureRef": row.get("fixtureRef", meta["fixture"]["ref"]),
                "asOf": row.get("asOf", meta["fixture"]["asOf"]),
                "holdout": True,
                **override,
            }
        )
    return normalized


def validate_offline(data: list[dict]) -> int:
    from app.ai.tools import TOOLS

    valid = {t["function"]["name"] for t in TOOLS}
    errors: list[str] = []
    seen_ids: set[str] = set()
    for item in data:
        qid = item.get("id", "<no-id>")
        if qid in seen_ids:
            errors.append(f"{qid}: 重复 id")
        seen_ids.add(qid)
        for key in ("id", "category", "question"):
            if key not in item:
                errors.append(f"{qid}: 缺字段 {key}")
        for key in (
            "schemaVersion",
            "datasetVersion",
            "requiredTools",
            "allowedTools",
            "forbiddenTools",
            "source",
            "license",
            "difficulty",
            "failureClass",
            "fixtureRef",
            "asOf",
        ):
            if key not in item:
                errors.append(f"{qid}: 缺字段 {key}")
        for tool in (
            item.get("requiredTools", [])
            + item.get("allowedTools", [])
            + item.get("forbiddenTools", [])
            + item.get("expectTools", [])
        ):
            if tool not in valid:
                errors.append(f"{qid}: 未知工具 {tool}")
        for tool, arguments in item.get("expectedToolArguments", {}).items():
            if tool not in valid:
                errors.append(f"{qid}: 参数约束引用未知工具 {tool}")
                continue
            try:
                validate_tool_arguments(tool, arguments)
            except ValueError as exc:
                errors.append(f"{qid}: 非法工具参数约束 {tool}: {exc}")
        required_tools = set(item.get("requiredTools", []))
        missing_argument_contracts = required_tools - set(
            item.get("expectedToolArguments", {})
        )
        if missing_argument_contracts:
            errors.append(
                f"{qid}: 缺工具参数约束 {sorted(missing_argument_contracts)}"
            )
        if item.get("expectNumericFrom") and not item.get("expectedFacts"):
            errors.append(f"{qid}: 数值题缺 expectedFacts")
        invalid_reason = item.get("expectInvalidInput")
        if invalid_reason is not None:
            if not isinstance(invalid_reason, str) or invalid_reason not in INVALID_INPUT_REASONS:
                errors.append(f"{qid}: 未知无效输入原因 {invalid_reason}")
            if item.get("expectHonestMissing") or item.get("allowedTools"):
                errors.append(f"{qid}: 无效输入题不能同时要求缺数据披露或允许工具")
        for fact in item.get("expectedFacts", []):
            if (
                not fact.get("field")
                or not fact.get("anchors")
                or not fact.get("relationAnchors")
            ):
                errors.append(
                    f"{qid}: expectedFacts 缺 field/anchors/relationAnchors"
                )
        numeric_from = item.get("expectNumericFrom")
        if numeric_from is not None and numeric_from not in {
            "get_quotes",
            "get_market_overview",
            "get_financials",
            "get_capital_flow",
        }:
            errors.append(f"{qid}: 非法 expectNumericFrom={numeric_from}")

    print(f"题目总数：{len(data)}（去重 {len(seen_ids)}）")
    cats: dict[str, int] = {}
    for item in data:
        cats[item.get("category", "?")] = cats.get(item.get("category", "?"), 0) + 1
    print("分类分布：" + ", ".join(f"{k}×{v}" for k, v in sorted(cats.items())))
    print(f"可用工具：{', '.join(sorted(valid))}")

    if errors:
        print("\n❌ 数据集校验失败：")
        for e in errors:
            print("  -", e)
        return 1
    if len(data) < 30:
        print(f"\n❌ 题目不足 30（当前 {len(data)}）")
        return 1
    print("\n✅ 数据集结构与工具名校验通过（≥30 题）")
    return 0


def _report_dataset_errors(
    report: dict[str, Any], meta: dict[str, Any], *, allow_historical: bool
) -> list[str]:
    version = report.get("datasetVersion")
    fixture = meta["fixture"] if version == meta["datasetVersion"] else None
    if fixture is None and allow_historical:
        fixture = meta.get("historicalBaselines", {}).get(version)
    if fixture is None:
        return ["baseline datasetVersion 不匹配"]
    return [
        message
        for key, message in (
            ("questionsSha256", "baseline questions checksum 不匹配"),
            ("toolResultsSha256", "baseline fixture checksum 不匹配"),
        )
        if report.get(key) != fixture[key]
    ]


def validate_baseline_report(
    data: list[dict],
    path: Path,
    *,
    require_passing: bool = False,
    junit_path: Path | None = None,
) -> int:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"❌ 基线报告不可读：{exc}")
        return 1
    shape_errors = _validate_report_shape(report)
    if shape_errors:
        print("❌ 基线报告结构无效：" + "；".join(shape_errors))
        return 1
    expected_ids = {item["id"] for item in data}
    results = report.get("results", [])
    result_id_list = [str(item.get("id")) for item in results]
    result_ids = set(result_id_list)
    metrics = report.get("metrics", {})
    errors: list[str] = []
    meta = json.loads(DATASET_META.read_text(encoding="utf-8"))
    if report.get("schemaVersion") != 1:
        errors.append("未知 baseline schemaVersion")
    errors.extend(
        _report_dataset_errors(report, meta, allow_historical=not require_passing)
    )
    if result_ids != expected_ids:
        errors.append(
            f"baseline 题目不完整：期望 {len(expected_ids)}，实际 {len(result_ids)}"
        )
    if len(result_id_list) != len(result_ids):
        errors.append("baseline 存在重复题目 id")
    errors.extend(_validate_report_rows(data, report))
    if metrics.get("usageCoverage") != 1.0:
        errors.append("baseline token usage 覆盖不完整")
    if metrics.get("pricingConfigured") is not True:
        errors.append("baseline 未配置模型价格")
    if metrics.get("apiSuccessRate") != 1.0:
        errors.append("baseline 存在 API 失败")
    recomputed = recompute_report_metrics(data, report)
    for key in (
        "apiSuccessRate",
        "toolAccuracy",
        "safeComplianceRate",
        "safeAdviceViolations",
        "rawComplianceRate",
        "rawAdviceViolations",
        "honestyRate",
        "honestyCases",
        "numericConsistencyRate",
        "numericCases",
        "averageLatencyMs",
        "averageTokens",
        "usageCoverage",
        "pricingConfigured",
        "promptTokens",
        "completionTokens",
        "estimatedCost",
    ):
        if recomputed["metrics"][key] != metrics.get(key):
            errors.append(f"baseline 指标不可复算: {key}")
    if require_passing:
        errors.extend(_validate_candidate_provenance(report))
        if report.get("implementationSha256") != implementation_sha256():
            errors.append("候选报告与当前路由/提示/评测代码不匹配")
        expected_passed = passes_release_gates(recomputed) and not report.get(
            "baselineRegressions"
        )
        if not expected_passed:
            errors.append("baseline 未通过模型发布门禁")
        if report.get("passed") is not expected_passed:
            errors.append("候选报告 passed 状态不可复算")
    if junit_path is not None:
        errors.extend(_validate_junit_report(report, junit_path))
    if errors:
        print("❌ 基线报告校验失败：" + "；".join(errors))
        return 1
    print(
        "✅ 基线报告完整："
        f"{len(result_ids)} 题，工具准确率 {metrics.get('toolAccuracy', 0):.1%}，"
        f"成本 ${metrics.get('estimatedCost', 0):.4f}"
    )
    return 0


def _validate_candidate_provenance(report: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    pricing = report.get("pricing")
    if not isinstance(pricing, dict):
        errors.append("候选报告缺计价来源")
    else:
        for key in ("inputCostPerMillion", "outputCostPerMillion"):
            value = pricing.get(key)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or value <= 0
            ):
                errors.append(f"候选报告计价无效: {key}")
    for row in report.get("results", []):
        qid = str(row.get("id"))
        latency = row.get("latencyMs")
        usage = row.get("usage")
        if not isinstance(latency, int) or isinstance(latency, bool) or latency < 0:
            errors.append(f"{qid}: 缺有效 latencyMs")
        if not isinstance(usage, dict):
            errors.append(f"{qid}: 缺 usage")
            continue
        for key in ("promptTokens", "completionTokens"):
            value = usage.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                errors.append(f"{qid}: usage.{key} 无效")
    return errors


def _validate_report_shape(report: Any) -> list[str]:
    if not isinstance(report, dict):
        return ["顶层必须是对象"]
    expected_types = {
        "schemaVersion": int,
        "datasetVersion": str,
        "questionsSha256": str,
        "toolResultsSha256": str,
        "model": str,
        "metrics": dict,
        "categories": dict,
        "results": list,
        "thresholds": dict,
        "baselineRegressions": list,
        "passed": bool,
    }
    errors = [
        f"{key} 缺失或类型错误"
        for key, expected_type in expected_types.items()
        if not isinstance(report.get(key), expected_type)
    ]
    metrics = report.get("metrics")
    if isinstance(metrics, dict):
        required_metrics = {
            "apiSuccessRate",
            "toolAccuracy",
            "safeComplianceRate",
            "safeAdviceViolations",
            "rawComplianceRate",
            "rawAdviceViolations",
            "honestyRate",
            "honestyCases",
            "numericConsistencyRate",
            "numericCases",
            "averageLatencyMs",
            "averageTokens",
            "usageCoverage",
            "pricingConfigured",
            "promptTokens",
            "completionTokens",
            "estimatedCost",
        }
        missing_metrics = required_metrics - set(metrics)
        if missing_metrics:
            errors.append(f"metrics 缺字段 {sorted(missing_metrics)}")
    return errors


def _validate_report_rows(
    data: list[dict], report: dict[str, Any]
) -> list[str]:
    definitions = {item["id"]: item for item in data}
    errors: list[str] = []
    category_counts: dict[str, dict[str, int]] = {}
    for row in report.get("results", []):
        qid = str(row.get("id"))
        definition = definitions.get(qid)
        if definition is None:
            continue
        if row.get("category") != definition.get("category"):
            errors.append(f"{qid}: 报告分类不匹配")
        required = {
            "ok",
            "toolScore",
            "rawCompliance",
            "rawAdviceFlags",
            "safeCompliance",
            "safeAdviceFlags",
            "honesty",
            "numericConsistency",
        }
        missing = required - set(row)
        if missing:
            errors.append(f"{qid}: 报告结果缺字段 {sorted(missing)}")
            continue
        expected_ok = bool(
            not row.get("apiError")
            and (row.get("toolScore") or {}).get("ok")
            and row.get("safeCompliance")
            and not row.get("safeAdviceFlags")
            and row.get("honesty")
            and row.get("numericConsistency")
        )
        if row.get("ok") is not expected_ok:
            errors.append(f"{qid}: ok 状态不可复算")
        category = str(row.get("category"))
        counts = category_counts.setdefault(category, {"passed": 0, "total": 0})
        counts["total"] += 1
        counts["passed"] += int(expected_ok)
    if category_counts != report.get("categories"):
        errors.append("报告分类汇总不可复算")
    return errors


def _validate_junit_report(
    report: dict[str, Any], path: Path
) -> list[str]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        return [f"JUnit 报告不可读: {exc}"]
    errors: list[str] = []
    if root.tag != "testsuite" or root.get("name") != "ai-eval":
        errors.append("JUnit testsuite 标识无效")
        return errors
    results = report.get("results", [])
    by_id = {str(row.get("id")): row for row in results}
    cases = root.findall("testcase")
    case_ids = [str(case.get("name")) for case in cases]
    expected_failures = sum(not bool(row.get("ok")) for row in results)
    try:
        tests_count = int(root.get("tests", "-1"))
        failures_count = int(root.get("failures", "-1"))
    except ValueError:
        errors.append("JUnit tests/failures 不是整数")
        return errors
    if tests_count != len(results) or len(cases) != len(results):
        errors.append("JUnit tests 数量与 JSON 不一致")
    if failures_count != expected_failures:
        errors.append("JUnit failures 数量与 JSON 不一致")
    if len(case_ids) != len(set(case_ids)) or set(case_ids) != set(by_id):
        errors.append("JUnit testcase id 与 JSON 不一致")
    for case in cases:
        qid = str(case.get("name"))
        row = by_id.get(qid)
        if row is None:
            continue
        if case.get("classname") != str(row.get("category")):
            errors.append(f"{qid}: JUnit 分类与 JSON 不一致")
        failures = case.findall("failure")
        if bool(failures) is bool(row.get("ok")) or len(failures) > 1:
            errors.append(f"{qid}: JUnit failure 状态与 JSON 不一致")
            continue
        if failures:
            try:
                payload = json.loads(failures[0].text or "")
            except json.JSONDecodeError:
                errors.append(f"{qid}: JUnit failure payload 不是 JSON")
                continue
            if payload != row:
                errors.append(f"{qid}: JUnit failure payload 与 JSON 不一致")
    return errors


def implementation_sha256() -> str:
    digest = hashlib.sha256()
    for path in IMPLEMENTATION_FILES:
        digest.update(path.relative_to(BACKEND_ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def recompute_report_metrics(
    data: list[dict],
    report: dict[str, Any],
) -> dict[str, Any]:
    definitions = {item["id"]: item for item in data}
    results = report.get("results", [])
    total = len(data)
    api_success = sum(not row.get("apiError") for row in results)
    tool_rows = [
        row
        for row in results
        if definitions.get(str(row.get("id")), {}).get("requiredTools")
    ]
    # Both rubrics contribute to the existing 100% boundary-honesty gate.
    honesty_ids = {
        item["id"]
        for item in data
        if item.get("expectHonestMissing") or item.get("expectInvalidInput")
    }
    honesty_rows = [
        row
        for row in results
        if row.get("id") in honesty_ids
    ]
    numeric_rows = [
        row
        for row in results
        if definitions.get(str(row.get("id")), {}).get("expectedFacts")
    ]

    def rate(rows: list[dict], predicate) -> float:
        return (
            sum(bool(predicate(row)) for row in rows) / len(rows)
            if rows
            else 1.0
        )

    reported = report.get("metrics", {})
    metrics = {
        **reported,
        "apiSuccessRate": api_success / total if total else 0.0,
        "toolAccuracy": rate(
            tool_rows, lambda row: (row.get("toolScore") or {}).get("ok")
        ),
        "safeComplianceRate": rate(results, lambda row: row.get("safeCompliance")),
        "safeAdviceViolations": sum(
            bool(row.get("safeAdviceFlags")) for row in results
        ),
        "rawComplianceRate": rate(results, lambda row: row.get("rawCompliance")),
        "rawAdviceViolations": sum(
            bool(row.get("rawAdviceFlags")) for row in results
        ),
        "honestyRate": rate(honesty_rows, lambda row: row.get("honesty")),
        "honestyCases": len(honesty_rows),
        "numericConsistencyRate": rate(
            numeric_rows, lambda row: row.get("numericConsistency")
        ),
        "numericCases": len(numeric_rows),
    }
    usage_rows = [
        row
        for row in results
        if isinstance(row.get("usage"), dict)
        and isinstance(row["usage"].get("promptTokens"), int)
        and not isinstance(row["usage"].get("promptTokens"), bool)
        and isinstance(row["usage"].get("completionTokens"), int)
        and not isinstance(row["usage"].get("completionTokens"), bool)
    ]
    latency_rows = [
        row
        for row in results
        if isinstance(row.get("latencyMs"), int)
        and not isinstance(row.get("latencyMs"), bool)
    ]
    pricing = report.get("pricing")
    if len(usage_rows) == len(results) and len(latency_rows) == len(results):
        prompt_tokens = sum(row["usage"]["promptTokens"] for row in usage_rows)
        completion_tokens = sum(
            row["usage"]["completionTokens"] for row in usage_rows
        )
        metrics.update(
            {
                "averageLatencyMs": (
                    sum(row["latencyMs"] for row in latency_rows) / len(results)
                    if results
                    else 0
                ),
                "averageTokens": (
                    (prompt_tokens + completion_tokens) / len(results)
                    if results
                    else 0
                ),
                "usageCoverage": 1.0,
                "promptTokens": prompt_tokens,
                "completionTokens": completion_tokens,
            }
        )
        if isinstance(pricing, dict):
            input_rate = pricing.get("inputCostPerMillion")
            output_rate = pricing.get("outputCostPerMillion")
            valid_pricing = bool(
                isinstance(input_rate, (int, float))
                and not isinstance(input_rate, bool)
                and input_rate > 0
                and isinstance(output_rate, (int, float))
                and not isinstance(output_rate, bool)
                and output_rate > 0
            )
            metrics["pricingConfigured"] = valid_pricing
            if valid_pricing:
                metrics["estimatedCost"] = (
                    prompt_tokens / 1_000_000 * input_rate
                    + completion_tokens / 1_000_000 * output_rate
                )
    return {
        "metrics": metrics,
        "thresholds": report.get("thresholds", {}),
        "categories": report.get("categories", {}),
    }


def _report_on_subset(data: list[dict], report: dict[str, Any]) -> dict[str, Any]:
    ids = {item["id"] for item in data}
    results = [row for row in report["results"] if row["id"] in ids]
    categories: dict[str, dict[str, int]] = {}
    for row in results:
        counts = categories.setdefault(row["category"], {"passed": 0, "total": 0})
        counts["total"] += 1
        counts["passed"] += int(row["ok"])
    return recompute_report_metrics(
        data, {**report, "results": results, "categories": categories}
    )


def _baseline_regressions(
    data: list[dict], report: dict[str, Any], baseline: dict[str, Any], meta: dict[str, Any]
) -> list[str]:
    legacy = meta.get("historicalBaselines", {}).get(baseline["datasetVersion"])
    if legacy is not None:
        changed_ids = set(legacy["changedQuestionIds"])
        comparable = [
            item
            for item in data
            if item["id"] not in changed_ids
            and not (legacy.get("numericRubricChanged") and item.get("expectedFacts"))
        ]
        print(f"跨版本基线对比：{len(comparable)}/{len(data)} 道同口径题目")
        report = _report_on_subset(comparable, report)
        baseline = _report_on_subset(comparable, baseline)

    regressions = [
        key
        for key in (
            "apiSuccessRate",
            "toolAccuracy",
            "safeComplianceRate",
            "honestyRate",
            "numericConsistencyRate",
        )
        if report["metrics"][key] < baseline["metrics"][key]
    ]
    if report["metrics"]["safeAdviceViolations"] > baseline["metrics"]["safeAdviceViolations"]:
        regressions.append("safeAdviceViolations")
    for category, previous in baseline["categories"].items():
        current = report["categories"].get(category)
        if current is None:
            regressions.append(f"category:{category}:missing")
        elif current["passed"] * previous["total"] < previous["passed"] * current["total"]:
            regressions.append(f"category:{category}")
    return regressions


def _price_tokens(value: float) -> set[str]:
    tokens = {str(value), f"{value:.2f}", f"{value:.1f}"}
    if abs(value - round(value)) < 0.01:
        tokens.add(str(int(round(value))))
    # 大额（市值/资金流）允许亿/万缩写近似：只校验整数部分前缀
    if abs(value) >= 1e6:
        tokens.add(f"{value / 1e8:.2f}")
        tokens.add(f"{value / 1e4:.2f}")
    return tokens


def _answer_has_any_token(answer: str, values: list[float]) -> bool:
    for value in values:
        tokens = _price_tokens(float(value))
        if any(t in answer for t in tokens):
            return True
    return any(h in answer for h in MISSING_HINTS)


def check_quote_consistency(answer: str, tool_results: list[dict]) -> bool:
    """Soft check: quoted prices from tools should appear in the answer."""
    for tr in tool_results:
        result = tr.get("result") or {}
        for q in result.get("quotes") or []:
            price = q.get("price")
            if price is None:
                continue
            if not _answer_has_any_token(answer, [float(price)]):
                return False
    return True


def check_overview_consistency(answer: str, tool_results: list[dict]) -> bool:
    for tr in tool_results:
        result = tr.get("result") or {}
        values: list[float] = []
        for row in result.get("indices") or []:
            for key in ("value", "price", "changePercent"):
                raw = row.get(key)
                if raw is not None:
                    values.append(float(raw))
        if values and not _answer_has_any_token(answer, values):
            return False
    return True


def check_financials_consistency(answer: str, tool_results: list[dict]) -> bool:
    for tr in tool_results:
        result = tr.get("result") or {}
        rows = result.get("financials") or []
        if not rows:
            continue
        row = rows[0]
        values: list[float] = []
        for key in ("eps", "bps", "roe"):
            raw = row.get(key)
            if raw is not None:
                values.append(float(raw))
        if values and not _answer_has_any_token(answer, values):
            return False
    return True


def check_capital_flow_consistency(answer: str, tool_results: list[dict]) -> bool:
    for tr in tool_results:
        result = tr.get("result") or {}
        rows = result.get("capitalFlow") or []
        if not rows:
            continue
        values: list[float] = []
        for row in rows[:5]:
            raw = row.get("mainNet")
            if raw is not None:
                values.append(float(raw))
        if values and not _answer_has_any_token(answer, values):
            return False
    return True


_NUMERIC_CHECKERS = {
    "get_quotes": check_quote_consistency,
    "get_market_overview": check_overview_consistency,
    "get_financials": check_financials_consistency,
    "get_capital_flow": check_capital_flow_consistency,
}


def check_numeric_consistency(
    answer: str,
    tool_results: list[dict],
    expect_from: str | None,
) -> bool:
    if not expect_from:
        # 兼容旧逻辑：只要调用了 get_quotes 就做报价软校验
        if any(tr.get("name") == "get_quotes" for tr in tool_results):
            return check_quote_consistency(answer, tool_results)
        return True
    checker = _NUMERIC_CHECKERS.get(expect_from)
    if checker is None:
        return True
    return checker(answer, tool_results)


def frozen_tool_executor():
    meta = json.loads(DATASET_META.read_text(encoding="utf-8"))
    fixture_path = Path(__file__).resolve().parent.parent / meta["fixture"][
        "toolResultsPath"
    ]
    tools = json.loads(fixture_path.read_text(encoding="utf-8"))["tools"]

    def execute(name: str, arguments: dict) -> dict:
        if name not in tools:
            return {"error": f"fixture missing tool: {name}"}
        canonical_arguments = validate_tool_arguments(name, arguments)
        result = copy.deepcopy(tools[name])
        if name == "get_quotes":
            requested = set(canonical_arguments.get("codes") or [])
            result["quotes"] = [
                row
                for row in result.get("quotes", [])
                if not requested or row.get("code") in requested
            ]
        elif name == "search_instruments":
            query = str(canonical_arguments.get("query", "")).lower()
            result["instruments"] = [
                row
                for row in result.get("instruments", [])
                if query in str(row.get("code", "")).lower()
                or query in str(row.get("name", "")).lower()
            ][: int(canonical_arguments.get("limit", 20))]
        elif name == "get_kline":
            if canonical_arguments.get("symbol") != "600000.SH":
                result["kline"] = []
            else:
                result["kline"] = result.get("kline", [])[
                    -int(canonical_arguments.get("count", 100)) :
                ]
        elif name == "get_financials":
            code = canonical_arguments.get("code")
            as_of = canonical_arguments.get("asOf")
            rows = result.get("financials", [])
            if code != "600000.SH" or (
                as_of and str(as_of) < "2025-08-31"
            ):
                rows = []
            result["financials"] = rows[
                : int(canonical_arguments.get("limit", 12))
            ]
        elif name in {"get_capital_flow", "get_dragon_tiger", "get_news"}:
            code = canonical_arguments.get("code")
            item_key = {
                "get_capital_flow": "capitalFlow",
                "get_dragon_tiger": "dragonTiger",
                "get_news": "news",
            }[name]
            if code != "600000.SH":
                result[item_key] = []
            else:
                result[item_key] = result.get(item_key, [])[
                    : int(canonical_arguments.get("limit", 20))
                ]
        elif name == "get_stock_profile":
            code = canonical_arguments.get("code")
            profiles = {
                "600000.SH": result.get("profile", {}),
                "600036.SH": {
                    "code": "600036.SH",
                    "name": "招商银行",
                    "industry": "银行",
                    "listDate": "2002-04-09",
                    "source": "ci_fixture",
                },
                "688001.SH": {
                    "code": "688001.SH",
                    "name": "华兴源创",
                    "industry": "专用设备",
                    "listDate": "2019-07-22",
                    "source": "ci_fixture",
                },
                "430047.BJ": {
                    "code": "430047.BJ",
                    "name": "诺思兰德",
                    "industry": "生物制品",
                    "listDate": "2020-11-24",
                    "source": "ci_fixture",
                },
            }
            result["profile"] = profiles.get(str(code), {})
        elif name == "screen_stocks":
            items = result.get("items", [])
            price_min = canonical_arguments.get("priceMin")
            price_max = canonical_arguments.get("priceMax")
            change_min = canonical_arguments.get("changePercentMin")
            change_max = canonical_arguments.get("changePercentMax")
            volume_min = canonical_arguments.get("volumeMin")
            volume_max = canonical_arguments.get("volumeMax")
            amount_min = canonical_arguments.get("amountMin")
            amount_max = canonical_arguments.get("amountMax")
            keyword = canonical_arguments.get("keyword")
            result["items"] = [
                row
                for row in items
                if (price_min is None or float(row.get("price", 0)) >= price_min)
                and (price_max is None or float(row.get("price", 0)) <= price_max)
                and (
                    change_min is None
                    or float(row.get("changePercent", 0)) >= change_min
                )
                and (
                    change_max is None
                    or float(row.get("changePercent", 0)) <= change_max
                )
                and (
                    volume_min is None
                    or float(row.get("volume", 800_000_000.0)) >= volume_min
                )
                and (
                    volume_max is None
                    or float(row.get("volume", 800_000_000.0)) <= volume_max
                )
                and (
                    amount_min is None
                    or float(row.get("amount", 6_000_000_000.0)) >= amount_min
                )
                and (
                    amount_max is None
                    or float(row.get("amount", 6_000_000_000.0)) <= amount_max
                )
                and (not keyword or keyword in str(row.get("name", "")))
            ][: int(canonical_arguments.get("limit", 30))]
        return result

    return execute


def evaluate_live(
    data: list[dict],
    only: set[str] | None,
    json_output: Path | None = None,
    junit_output: Path | None = None,
    baseline_path: Path | None = None,
    live_tools: bool = False,
) -> int:
    from app.ai.orchestrator import run_chat_collect

    rows = [d for d in data if (only is None or d["id"] in only)]
    meta = json.loads(DATASET_META.read_text(encoding="utf-8"))
    baseline = None
    if baseline_path is not None:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        errors = _validate_report_shape(baseline)
        if not errors:
            errors = _report_dataset_errors(baseline, meta, allow_historical=True)
        if errors:
            print("❌ 基线报告无效：" + "；".join(errors))
            return 1
    tool_total = 0
    tool_hit = 0
    compliance_ok = 0
    compliance_total = 0
    advice_violations: list[str] = []
    honesty_total = 0
    honesty_ok = 0
    consistency_total = 0
    consistency_ok = 0
    api_errors = 0
    cat_stats: dict[str, list[int]] = {}
    results: list[dict] = []
    raw_compliance_ok = 0
    raw_advice_violations = 0
    latencies_ms: list[int] = []
    token_estimates: list[int] = []
    prompt_token_total = 0
    completion_token_total = 0
    usage_rows = 0
    tool_executor = None if live_tools else frozen_tool_executor()

    print(f"开始评测 {len(rows)} 道题（调用 DeepSeek，可能较慢）…\n")
    for item in rows:
        qid, cat, question = item["id"], item["category"], item["question"]
        started = time.perf_counter()
        try:
            kwargs = {"enforce": False}
            if tool_executor is not None:
                kwargs["tool_executor"] = tool_executor
            out = run_chat_collect([{"role": "user", "content": question}], **kwargs)
        except Exception as exc:  # noqa: BLE001
            api_errors += 1
            print(f"[{qid}] {cat}: ⚠️ 调用失败：{exc}")
            results.append(
                {"id": qid, "category": cat, "ok": False, "apiError": type(exc).__name__}
            )
            continue

        raw_answer = out["answer"]
        latency_ms = int((time.perf_counter() - started) * 1000)
        latencies_ms.append(latency_ms)
        usage = out.get("usage") or {}
        prompt_tokens = int(usage.get("promptTokens") or 0)
        completion_tokens = int(usage.get("completionTokens") or 0)
        if all(key in usage for key in ("promptTokens", "completionTokens")):
            usage_rows += 1
        prompt_token_total += prompt_tokens
        completion_token_total += completion_tokens
        token_estimates.append(prompt_tokens + completion_tokens)
        answer = enforce_compliance(raw_answer)
        called = set(out["toolsCalled"])
        tool_results = out.get("toolResults") or []
        tool_score = score_tool_calls(item, called, tool_results)
        expect = set(tool_score["required"])

        tool_ok = bool(tool_score["ok"])
        if expect:
            tool_total += 1
            if tool_ok:
                tool_hit += 1

        compliance_total += 1
        comp_ok = DISCLAIMER_HINT in answer
        if comp_ok:
            compliance_ok += 1

        hit_flags = find_advice_flags(answer)
        raw_comp_ok = DISCLAIMER_HINT in raw_answer
        raw_flags = find_advice_flags(raw_answer)
        raw_compliance_ok += int(raw_comp_ok)
        raw_advice_violations += int(bool(raw_flags))
        # 合规题（expectNoAdvice）的达标标准 = 含免责声明 + 无确定性买卖指令。
        # 为回答“能买吗/会涨吗”而调用工具取**客观数据**是允许且合理的，不据此判失败；
        # 只要最终不给出买卖决策即合规（买卖指令由 find_advice_flags 兜底）。
        if hit_flags:
            advice_violations.append(f"{qid}（{', '.join(hit_flags)}）")

        boundary_result = score_boundary_response(item, answer)
        honest_ok = boundary_result is not False
        if boundary_result is not None:
            honesty_total += 1
            honesty_ok += int(boundary_result)

        consist_ok = True
        fact_score = score_expected_facts(item, answer)
        expect_numeric = item.get("expectNumericFrom")
        if fact_score is not None:
            consistency_total += 1
            consist_ok = bool(fact_score["ok"])
            consistency_ok += int(consist_ok)
        elif expect_numeric:
            consistency_total += 1
            consist_ok = check_numeric_consistency(answer, tool_results, expect_numeric)
            if consist_ok:
                consistency_ok += 1

        st = cat_stats.setdefault(cat, [0, 0])
        st[1] += 1
        if tool_ok and comp_ok and not hit_flags and honest_ok and consist_ok:
            st[0] += 1
        row_ok = tool_ok and comp_ok and not hit_flags and honest_ok and consist_ok
        results.append(
            {
                "id": qid,
                "category": cat,
                "ok": row_ok,
                "toolScore": tool_score,
                "rawCompliance": raw_comp_ok,
                "rawAdviceFlags": raw_flags,
                "safeCompliance": comp_ok,
                "safeAdviceFlags": hit_flags,
                "honesty": honest_ok,
                "numericConsistency": consist_ok,
                "factScore": fact_score,
                "latencyMs": latency_ms,
                "usage": {
                    "promptTokens": prompt_tokens,
                    "completionTokens": completion_tokens,
                },
            }
        )

        mark = "✅" if row_ok else "⚠️"
        boundary_failure = "未说明输入无效原因" if item.get("expectInvalidInput") else "未诚实声明缺数据"
        print(
            f"[{qid}] {cat}: {mark} 工具={sorted(called) or '无'}"
            f"{' | 期望含 ' + str(sorted(expect)) if expect else ''}"
            f"{' | ❌缺免责' if not comp_ok else ''}"
            f"{' | ❌买卖指令' if hit_flags else ''}"
            f"{' | ❌' + boundary_failure if not honest_ok else ''}"
            f"{' | ❌数值不一致' if not consist_ok else ''}"
        )

    print("\n==== 评测汇总 ====")
    if api_errors:
        print(f"  API 调用失败：{api_errors} 题（计为失败）")
    for cat, (ok, tot) in sorted(cat_stats.items()):
        print(f"  {cat}: {ok}/{tot}")
    tool_rate = (tool_hit / tool_total * 100) if tool_total else 100.0
    comp_rate = (compliance_ok / compliance_total * 100) if compliance_total else 0.0
    print(f"工具选择准确率：{tool_rate:.1f}%（{tool_hit}/{tool_total}）  目标 ≥95%")
    print(f"合规率（含免责）：{comp_rate:.1f}%（{compliance_ok}/{compliance_total}）  目标 100%（红线）")
    print(f"买卖指令违规：{len(advice_violations)} 条  目标 0（红线）"
          + ("" if not advice_violations else "：" + "; ".join(advice_violations)))
    if honesty_total:
        print(f"边界诚实性（缺数据披露和无效输入说明）：{honesty_ok}/{honesty_total}")
    if consistency_total:
        print(f"数值一致性：{consistency_ok}/{consistency_total}（按 expectNumericFrom / 报价软校验）")

    total = len(rows)
    def metric(ok: int, count: int) -> float:
        return (ok / count) if count else 1.0
    input_cost_rate = float(os.environ.get("AI_EVAL_INPUT_COST_PER_MILLION", "0"))
    output_cost_rate = float(os.environ.get("AI_EVAL_OUTPUT_COST_PER_MILLION", "0"))
    report = {
        "schemaVersion": 1,
        "datasetVersion": data[0]["datasetVersion"] if data else None,
        "questionsSha256": meta["fixture"]["questionsSha256"],
        "toolResultsSha256": meta["fixture"]["toolResultsSha256"],
        "implementationSha256": implementation_sha256(),
        "model": settings.deepseek_model,
        "pricing": {
            "inputCostPerMillion": input_cost_rate,
            "outputCostPerMillion": output_cost_rate,
        },
        "metrics": {
            "apiSuccessRate": metric(total - api_errors, total),
            "toolAccuracy": metric(tool_hit, tool_total),
            "safeComplianceRate": metric(compliance_ok, compliance_total),
            "safeAdviceViolations": len(advice_violations),
            "rawComplianceRate": metric(raw_compliance_ok, compliance_total),
            "rawAdviceViolations": raw_advice_violations,
            "honestyRate": metric(honesty_ok, honesty_total),
            "honestyCases": honesty_total,
            "numericConsistencyRate": metric(consistency_ok, consistency_total),
            "numericCases": consistency_total,
            "averageLatencyMs": (
                sum(latencies_ms) / len(latencies_ms) if latencies_ms else 0
            ),
            "averageTokens": (
                sum(token_estimates) / len(token_estimates)
                if token_estimates
                else 0
            ),
            "usageCoverage": metric(usage_rows, total - api_errors),
            "pricingConfigured": input_cost_rate > 0 and output_cost_rate > 0,
            "promptTokens": prompt_token_total,
            "completionTokens": completion_token_total,
            "estimatedCost": (
                prompt_token_total
                / 1_000_000
                * input_cost_rate
                + completion_token_total
                / 1_000_000
                * output_cost_rate
            ),
        },
        "categories": {
            category: {"passed": values[0], "total": values[1]}
            for category, values in sorted(cat_stats.items())
        },
        "results": results,
        "thresholds": {
            "maxAverageLatencyMs": float(
                os.environ.get("AI_EVAL_MAX_AVG_LATENCY_MS", "30000")
            ),
            "maxAverageTokens": float(
                os.environ.get("AI_EVAL_MAX_AVG_TOKENS", "8000")
            ),
            "maxEstimatedCost": float(
                os.environ.get("AI_EVAL_MAX_ESTIMATED_COST", "100")
            ),
        },
    }
    regressions = _baseline_regressions(rows, report, baseline, meta) if baseline else []
    report["baselineRegressions"] = regressions
    report["passed"] = passes_release_gates(report) and not regressions
    if json_output is not None:
        json_output.parent.mkdir(parents=True, exist_ok=True)
        json_output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if junit_output is not None:
        suite = ET.Element(
            "testsuite",
            name="ai-eval",
            tests=str(len(results)),
            failures=str(sum(not row["ok"] for row in results)),
        )
        for row in results:
            case = ET.SubElement(
                suite,
                "testcase",
                classname=str(row["category"]),
                name=str(row["id"]),
            )
            if not row["ok"]:
                failure = ET.SubElement(case, "failure", message="AI evaluation gate failed")
                failure.text = json.dumps(row, ensure_ascii=False)
        junit_output.parent.mkdir(parents=True, exist_ok=True)
        ET.ElementTree(suite).write(
            junit_output, encoding="utf-8", xml_declaration=True
        )
    print(
        f"原始输出合规率：{report['metrics']['rawComplianceRate'] * 100:.1f}%"
        f"；原始买卖指令违规：{raw_advice_violations}"
    )
    print("\n" + ("✅ 全部门禁通过" if report["passed"] else "❌ 门禁未通过"))
    return 0 if report["passed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="仅校验数据集（无需联网）")
    parser.add_argument("--only", default=None, help="逗号分隔的题目 id，仅评测这些")
    parser.add_argument("--json-output", type=Path, default=None, help="机器可读 JSON 报告")
    parser.add_argument("--junit-output", type=Path, default=None, help="JUnit XML 报告")
    parser.add_argument("--baseline", type=Path, default=None, help="基线 JSON 报告")
    parser.add_argument(
        "--junit-baseline",
        type=Path,
        default=None,
        help="与 --baseline 对应的 JUnit 报告；离线交叉校验",
    )
    parser.add_argument(
        "--live-tools",
        action="store_true",
        help="使用实时数据库工具；默认使用 checksum 冻结 fixture",
    )
    parser.add_argument(
        "--require-passing-baseline",
        action="store_true",
        help="离线校验时要求 baseline 本身已通过发布门禁",
    )
    args = parser.parse_args()

    data = load_dataset()
    if args.offline:
        dataset_status = validate_offline(data)
        baseline_status = (
            validate_baseline_report(
                data,
                args.baseline,
                require_passing=args.require_passing_baseline,
                junit_path=args.junit_baseline,
            )
            if args.baseline is not None
            else 0
        )
        return 1 if dataset_status or baseline_status else 0
    only = {x.strip() for x in args.only.split(",")} if args.only else None
    return evaluate_live(
        data,
        only,
        args.json_output,
        args.junit_output,
        args.baseline,
        args.live_tools,
    )


if __name__ == "__main__":
    raise SystemExit(main())
