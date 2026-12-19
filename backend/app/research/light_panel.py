"""Deterministic light-mode panel.

The researcher and the contrarian read one server-built evidence dossier. The
contrarian does not receive the researcher's claims. A single optional model
annotation is an experiment, never a claim of independent multi-party review.
The deterministic risk officer can veto and can never approve execution.

Clients cannot supply probabilities, expected returns, positions, or risk
results. Missing and conflicting facts stay missing; nothing is imputed.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from app.ai.compliance import enforce_compliance, find_advice_flags

PROTOCOL_VERSION = "light-panel-v1"
BLOCKING = {
    "data_conflict",
    "missing_close",
    "suspended",
    "unlisted",
    "risk_excluded",
    "short_window",
    "no_intraday_range",
    "insufficient_screen",
    "evidence_mismatch",
}
EXPLAINED_STATUS = {"conflict", "suspended", "unlisted"}
FORBIDDEN_KEYS = {
    "probabilityUp",
    "probability",
    "expectedReturn",
    "returnInterval80",
    "weights",
    "amounts",
    "riskState",
    "executionApproved",
    "hypotheses",
    "claims",
    "ballots",
    "approvedCandidateWeights",
}
DOSSIER_KEYS = {"tradeDate", "poolVersion", "cutoff", "facts", "members"}
MEMBER_KEYS = {
    "code",
    "name",
    "holding",
    "watchlist",
    "quantity",
    "status",
    "reason",
    "risks",
    "riskExcluded",
    "consecutive",
    "screen",
}
SCREEN_KEYS = {"momentum", "relativeAmount", "maxRange", "amount"}
FACT_KEYS = {
    "id",
    "code",
    "field",
    "unit",
    "value",
    "source",
    "tradeDate",
    "reportDate",
    "visibleAt",
    "usable",
    "detail",
}
ANNOTATION_KEYS = {"code", "stance", "cites", "note", "counterexample", "invalidation"}
RULE_TEXT = {
    "data_conflict": "行情冲突",
    "missing_close": "缺少收盘",
    "suspended": "停牌",
    "unlisted": "不在上市区间",
    "risk_excluded": "确定性风险排除",
    "short_window": "连续行情不足",
    "no_intraday_range": "无日内价差",
    "insufficient_screen": "五日筛选输入不足",
    "evidence_mismatch": "引用了不存在的证据",
    "non_positive_momentum": "五日价格变化不是正数",
}
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def evidence_hash(dossier: dict[str, Any]) -> str:
    canonical = _canonicalize(dossier)
    return _hash(
        {
            "protocolVersion": PROTOCOL_VERSION,
            "tradeDate": canonical["tradeDate"],
            "poolVersion": canonical["poolVersion"],
            "cutoff": canonical["cutoff"],
            "facts": canonical["facts"],
            "members": canonical["members"],
        }
    )


def input_insufficient(dossier: dict[str, Any]) -> bool:
    """Missing prices with no conflict, halt, or listing explanation."""
    canonical = _canonicalize(dossier)
    if not canonical["members"]:
        return True
    if any(member["status"] in EXPLAINED_STATUS for member in canonical["members"]):
        return False
    return not any(
        fact["field"] == "close" and fact["usable"] and _number(fact["value"]) is not None
        for fact in canonical["facts"]
    )


def review(dossier: dict[str, Any], ai: dict[str, Any] | None = None) -> dict[str, Any]:
    """Replay one dossier. The same input always yields the same stage hashes."""
    canonical = _canonicalize(dossier)
    submitted = _submitted_ai(ai)
    researched = researcher(canonical)
    opposed = contrarian_blind(canonical)
    if opposed.get("receivedResearcherClaim") is not False or opposed.get("blindReview") is not True:
        raise ValueError("反证必须在看到研究员结论之前完成")
    combined = synthesize(canonical, researched, opposed)
    risk = risk_officer(canonical, researched, combined)
    accepted = _accept_ai(canonical, submitted)
    status = _status(canonical, accepted)
    ai_conclusion = status == "valid" and risk["disposition"] == "research_candidate"
    summary = _render(canonical, researched, risk, accepted, status, ai_conclusion)
    referenced = _referenced(canonical, researched, opposed, risk)
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "tradeDate": canonical["tradeDate"],
        "poolVersion": canonical["poolVersion"],
        "cutoff": canonical["cutoff"],
        "evidenceSha256": evidence_hash(canonical),
        "stageHashes": {
            "researcher": _hash(researched),
            "contrarian": _hash(opposed),
            "synthesizer": _hash(combined),
            "riskOfficer": _hash(risk),
        },
        "status": status,
        "disposition": risk["disposition"],
        "executionApproved": False,
        "veto": risk["veto"],
        "countsAsAiSample": ai_conclusion,
        "aiConclusion": ai_conclusion,
        "independentReview": False,
        "rolesBlind": True,
        "reviewMethod": (
            "deterministic_roles_plus_single_model"
            if accepted["annotation"] is not None
            else "deterministic_roles"
        ),
        "experimentalMethod": accepted["experimentalMethod"],
        "model": accepted["model"],
        "modelError": accepted["error"],
        "severeDisagreement": combined["severeDisagreement"],
        "severeDisagreementReasons": combined["severeDisagreementReasons"],
        "summary": summary,
        "hypotheses": researched["hypotheses"],
        "skipped": researched["skipped"],
        "concerns": opposed["concerns"],
        "adoptions": combined["records"],
        "noTradeAlternative": combined["noTradeAlternative"],
        "rejectionReasons": risk["rejectionReasons"],
        "candidates": risk["candidates"],
        "facts": referenced,
        "experimentalAnnotation": accepted["annotation"],
        "notice": risk["notice"],
    }


def researcher(dossier: dict[str, Any]) -> dict[str, Any]:
    """Price hypotheses only. Risk exclusion is left for the risk officer."""
    canonical = _canonicalize(dossier)
    names = {member["code"]: member for member in canonical["members"]}
    facts = _by_code(canonical["facts"])
    hypotheses = []
    skipped = []
    for code, member in names.items():
        own = facts.get(code, [])
        status_ids = _ids(own, "status")
        closes = [
            fact for fact in own if fact["field"] == "close" and fact["usable"] and _number(fact["value"]) is not None
        ]
        if member["status"] != "valid":
            skipped.append(_skip(member, member["status"], status_ids))
            continue
        if member["consecutive"] < 5 or len(closes) < 2:
            skipped.append(_skip(member, "short_window", _ids(own, "close", usable=True)))
            continue
        screen = member["screen"]
        if screen is None:
            skipped.append(_skip(member, "insufficient_screen", _ids(own, "close", usable=True)))
            continue
        if screen["maxRange"] == 0:
            skipped.append(_skip(member, "no_intraday_range", _one_word_ids(own)))
            continue
        support = sorted(
            {fact["id"] for fact in closes}
            | {
                fact["id"]
                for fact in own
                if fact["field"] in {"momentum", "relativeAmount", "maxRange"} and fact["usable"]
            }
        )
        risk_cites = _ids(own, "risk")
        direction = "up" if screen["momentum"] > 0 else "not_up"
        needs = ["目标日开盘", "目标日收盘"]
        if risk_cites:
            needs.append("风险状态是否仍然有效")
        hypotheses.append(
            {
                "code": code,
                "name": member["name"],
                "direction": direction,
                "statement": (
                    "下一交易日开盘至收盘的价格观察假设为上行。"
                    if direction == "up"
                    else "五个交易日价格变化不是正数，本次不建立上行观察假设。"
                ),
                "supportCites": support,
                "riskCites": risk_cites,
                "invalidation": "目标日停牌、行情冲突、缺失或无法区分价格时，该假设不结算。",
                "needsVerification": needs,
            }
        )
    return {
        "role": "researcher",
        "receivedContrarianClaim": False,
        "hypotheses": hypotheses,
        "skipped": skipped,
    }


def contrarian_blind(dossier: dict[str, Any]) -> dict[str, Any]:
    """Independent reading of the dossier. There is no researcher argument here."""
    canonical = _canonicalize(dossier)
    facts = _by_code(canonical["facts"])
    concerns = []
    for member in canonical["members"]:
        code = member["code"]
        own = facts.get(code, [])
        status_ids = _ids(own, "status")
        close_ids = _ids(own, "close", usable=True)
        pending = []
        status = member["status"]
        if status == "conflict":
            pending.append(("data_conflict", member["reason"] or "行情冲突", status_ids or _ids(own, "close", usable=False)))
        elif status == "missing":
            pending.append(("missing_close", member["reason"] or "缺少目标日收盘", status_ids))
        elif status == "suspended":
            pending.append(("suspended", member["reason"] or "确认停牌", status_ids))
        elif status == "unlisted":
            pending.append(("unlisted", member["reason"] or "不在上市区间", status_ids))
        if member["riskExcluded"] or member["risks"]:
            pending.append((
                "risk_excluded",
                "、".join(member["risks"]) or "确定性风险规则排除",
                _ids(own, "risk"),
            ))
        if member["consecutive"] < 5:
            pending.append(("short_window", f"连续有效行情 {member['consecutive']}/5", close_ids))
        one_word = _one_word_ids(own)
        if one_word or (member["screen"] or {}).get("maxRange") == 0:
            pending.append(("no_intraday_range", "目标日无日内价差", one_word))
        if status == "valid" and member["consecutive"] >= 5 and member["screen"] is None:
            pending.append(("insufficient_screen", "不满足五个交易日的筛选输入", close_ids))
        screen = member["screen"]
        if screen is not None and screen["momentum"] <= 0:
            pending.append(("non_positive_momentum", "五日价格变化不是正数", _ids(own, "momentum")))
        for concern, detail, fact_ids in pending:
            concerns.append(
                {
                    "code": code,
                    "concern": concern,
                    "detail": detail,
                    "factIds": fact_ids,
                    "opposeDirection": True,
                }
            )
    return {
        "role": "contrarian",
        "blindReview": True,
        "receivedResearcherClaim": False,
        "alternative": "observe_only",
        "concerns": concerns,
    }


def synthesize(
    dossier: dict[str, Any],
    researched: dict[str, Any],
    opposed: dict[str, Any],
) -> dict[str, Any]:
    fact_ids = {fact["id"] for fact in _canonicalize(dossier)["facts"]}
    hypotheses = {item["code"]: item for item in researched["hypotheses"]}
    records = []
    severe: list[str] = []
    for concern in opposed["concerns"]:
        code = concern["code"]
        direction = hypotheses.get(code, {}).get("direction")
        conflict = direction == "up" and concern["opposeDirection"]
        adopted = concern["concern"] in BLOCKING or concern["concern"] == "non_positive_momentum" or conflict
        records.append(
            {
                "code": code,
                "researcherDirection": direction,
                "concern": concern["concern"],
                "adopted": adopted,
                "reason": _adoption_reason(concern["concern"], adopted, direction),
                "detail": concern["detail"],
                "factIds": list(concern["factIds"]),
            }
        )
        if conflict and concern["concern"] in BLOCKING:
            severe.append(f"{code}:direction_conflict:{concern['concern']}")
        if concern["concern"] in {"data_conflict", "missing_close"}:
            severe.append(f"{code}:critical_evidence:{concern['concern']}")
    for hypothesis in researched["hypotheses"]:
        missing = [cite for cite in hypothesis["supportCites"] if cite not in fact_ids]
        if not missing:
            continue
        severe.append(f"{hypothesis['code']}:evidence_mismatch")
        records.append(
            {
                "code": hypothesis["code"],
                "researcherDirection": hypothesis["direction"],
                "concern": "evidence_mismatch",
                "adopted": True,
                "reason": "引用了证据包中不存在的字段",
                "detail": "引用了证据包中不存在的字段",
                "factIds": missing,
            }
        )
    return {
        "role": "synthesizer",
        "receivedBlindReview": True,
        "crossExaminationRounds": 0,
        "noTradeAlternative": {
            "alternative": "observe_only",
            "adopted": True,
            "reason": "轻量评议不产生交易指令",
        },
        "records": records,
        "severeDisagreement": bool(severe),
        "severeDisagreementReasons": sorted(set(severe)),
    }


def risk_officer(
    dossier: dict[str, Any],
    researched: dict[str, Any],
    combined: dict[str, Any],
) -> dict[str, Any]:
    del dossier
    rejections = []
    for record in combined["records"]:
        if record["adopted"] and record["concern"] in BLOCKING:
            rejections.append(
                {
                    "code": record["code"],
                    "rule": record["concern"],
                    "detail": record["detail"],
                    "factIds": list(record["factIds"]),
                }
            )
    rejected = {item["code"] for item in rejections}
    candidates = [
        item["code"]
        for item in researched["hypotheses"]
        if item["direction"] == "up" and item["code"] not in rejected
    ]
    if candidates:
        disposition, veto = "research_candidate", False
    elif rejections:
        disposition, veto = "veto", True
    else:
        disposition, veto = "observe_only", False
    return {
        "role": "risk_officer",
        "veto": veto,
        "disposition": disposition,
        "executionApproved": False,
        "candidates": candidates,
        "rejectionReasons": rejections,
        "notice": "仅形成研究记录，不创建订单，不允许执行",
    }


def _adoption_reason(concern: str, adopted: bool, direction: str | None) -> str:
    if not adopted:
        return "未发现需要否决该价格假设的证据"
    if concern == "non_positive_momentum":
        return "价格变化不是正数，不建立上行假设"
    if concern == "risk_excluded":
        return "确定性风险规则优先于价格假设，已采纳"
    if concern in {"data_conflict", "missing_close"}:
        return "证据冲突或缺失优先于价格假设，已采纳"
    if direction == "up":
        return "反证与上行假设冲突，已采纳反证并交风险规则否决"
    return "该标的不进入研究候选"


def _status(dossier: dict[str, Any], ai: dict[str, Any]) -> str:
    if input_insufficient(dossier):
        return "insufficient_input"
    if ai["error"]:
        return "call_failed"
    if not ai["enabled"]:
        return "ai_disabled"
    annotation = ai["annotation"]
    if annotation is None or annotation.get("stance") != "up":
        return "abstained"
    return "valid"


def _submitted_ai(ai: dict[str, Any] | None) -> dict[str, Any]:
    raw = dict(ai or {})
    return {
        "enabled": bool(raw.get("enabled")),
        "error": raw.get("error"),
        "model": raw.get("model"),
        "annotation": raw.get("annotation"),
    }


def _accept_ai(dossier: dict[str, Any], submitted: dict[str, Any]) -> dict[str, Any]:
    enabled = submitted["enabled"]
    model = submitted["model"] if enabled else None
    if not enabled:
        return {
            "enabled": False,
            "error": None,
            "model": None,
            "annotation": None,
            "experimentalMethod": None,
        }
    if submitted["error"]:
        return {
            "enabled": True,
            "error": str(submitted["error"]),
            "model": model,
            "annotation": None,
            "experimentalMethod": None,
        }
    annotation = submitted["annotation"]
    if annotation is None:
        return {
            "enabled": True,
            "error": None,
            "model": model,
            "annotation": None,
            "experimentalMethod": None,
        }
    problem = _ground(dossier, annotation)
    if problem:
        return {
            "enabled": True,
            "error": problem,
            "model": model,
            "annotation": None,
            "experimentalMethod": None,
        }
    return {
        "enabled": True,
        "error": None,
        "model": model,
        "annotation": annotation,
        "experimentalMethod": "single_model_annotation",
    }


def _ground(dossier: dict[str, Any], annotation: Any) -> str | None:
    if not isinstance(annotation, dict) or set(annotation) - ANNOTATION_KEYS or _forbidden(annotation):
        return "forbidden_field"
    code = annotation.get("code")
    stance = annotation.get("stance")
    cites = annotation.get("cites")
    texts = [annotation.get("note"), annotation.get("counterexample"), annotation.get("invalidation")]
    members = {member["code"] for member in dossier["members"]}
    if stance not in {"up", "observe", "abstain"} or not isinstance(code, str) or code not in members:
        return "invalid_annotation"
    if not isinstance(cites, list) or any(not isinstance(item, str) for item in cites):
        return "invalid_annotation"
    if any(not isinstance(text, str) or len(text) > 500 for text in texts):
        return "invalid_annotation"
    if any(find_advice_flags(text) for text in texts):
        return "compliance"
    own = {
        fact["id"]: fact
        for fact in dossier["facts"]
        if fact["code"] == code
    }
    if any(cite not in own for cite in cites):
        return "uncited"
    cited = [own[cite] for cite in cites]
    if stance == "up" and not any(
        fact["field"] in {"close", "momentum"} and fact["usable"] for fact in cited
    ):
        return "uncited"
    narrative = " ".join(texts)
    for known in members:
        narrative = narrative.replace(known, " ")
        narrative = narrative.replace(known.split(".")[0], " ")
    allowed = []
    for fact in cited:
        number = _number(fact["value"])
        if number is None:
            continue
        allowed.extend((number, number * 100, round(number, 2), round(number * 100, 2)))
    for token in _NUMBER.findall(narrative):
        value = float(token)
        if not any(abs(value - candidate) <= max(1e-6, abs(candidate) * 1e-4) for candidate in allowed):
            return "ungrounded_number"
    return None


def _render(dossier, researched, risk, ai, status: str, ai_conclusion: bool) -> str:
    if status == "valid" and not ai_conclusion:
        lead = "单模型注释已通过引用核对，但研究候选被风险规则否决，不计入 AI 有效样本，不允许执行"
    elif status == "valid":
        lead = "单模型实验注释已通过引用核对，不是多方独立审查，不允许执行"
    else:
        lead = {
            "ai_disabled": "AI 未开启，这是本地事实摘要，不是 AI 结论",
            "call_failed": "模型输出未采用，这是本地事实摘要，不是 AI 结论",
            "insufficient_input": "输入不足，这是本地事实摘要，不是 AI 结论",
            "abstained": "主动弃权，不计入 AI 有效样本",
        }[status]
    lines = [
        f"轻量评议 {dossier['tradeDate']} · {lead}",
        "反证方未看到研究员结论。同一模型的注释不能视为多方独立审查。",
        risk["notice"],
    ]
    if ai["error"]:
        lines.append(f"模型状态：{ai['error']}")
    facts = {fact["id"]: fact for fact in dossier["facts"]}
    if not researched["hypotheses"] and not risk["rejectionReasons"]:
        lines.append("暂无标的。")
    for hypothesis in researched["hypotheses"]:
        lines.append(
            f"{hypothesis['code']} {hypothesis['statement']} 依据 {'、'.join(hypothesis['supportCites']) or '无'}"
        )
    for reason in risk["rejectionReasons"]:
        lines.append(
            f"否决 {reason['code']} · {RULE_TEXT.get(reason['rule'], reason['rule'])} · {reason['detail']}"
        )
        for fact_id in reason["factIds"]:
            fact = facts.get(fact_id)
            if fact is None:
                lines.append(f"证据 {fact_id} 不在本次证据包中")
                continue
            extra = f" · {fact['detail']}" if fact["detail"] else ""
            lines.append(
                f"证据 {fact['id']} · {fact['field']}={fact['value']} {fact['unit']} · "
                f"来源 {fact['source']} · 可见 {fact['visibleAt']}{extra}"
            )
    lines.append("仅引用已入库事实。缺失和冲突保持原样，不构成投资建议。")
    text = "\n".join(lines)
    if find_advice_flags(text):
        raise RuntimeError("light panel summary violated compliance")
    return enforce_compliance(text)


def _referenced(dossier, researched, opposed, risk) -> list[dict[str, Any]]:
    wanted = set()
    for hypothesis in researched["hypotheses"]:
        wanted.update(hypothesis["supportCites"])
        wanted.update(hypothesis["riskCites"])
    for concern in opposed["concerns"]:
        wanted.update(concern["factIds"])
    for reason in risk["rejectionReasons"]:
        wanted.update(reason["factIds"])
    return [fact for fact in dossier["facts"] if fact["id"] in wanted]


def _canonicalize(dossier: dict[str, Any]) -> dict[str, Any]:
    _validate_dossier(dossier)
    members = []
    for member in sorted(dossier["members"], key=lambda item: item["code"]):
        cloned = dict(member)
        cloned["risks"] = sorted(member["risks"])
        members.append(cloned)
    return {
        "tradeDate": dossier["tradeDate"],
        "poolVersion": dossier["poolVersion"],
        "cutoff": dossier["cutoff"],
        "facts": sorted((dict(fact) for fact in dossier["facts"]), key=lambda item: item["id"]),
        "members": members,
    }


def _validate_dossier(dossier: dict[str, Any]) -> None:
    if not isinstance(dossier, dict):
        raise ValueError("证据包格式无效")
    if _forbidden(dossier):
        raise ValueError("研究输入不能包含预测、仓位或风险结论")
    if set(dossier) != DOSSIER_KEYS:
        raise ValueError("证据包格式无效")
    _text(dossier["tradeDate"], "交易日")
    if dossier["poolVersion"] is not None:
        _text(dossier["poolVersion"], "股票池版本")
    _text(dossier["cutoff"], "可见时点")
    if not _DATE.match(dossier["tradeDate"]):
        raise ValueError("交易日无效")
    if not isinstance(dossier["facts"], list) or not isinstance(dossier["members"], list):
        raise ValueError("证据包格式无效")
    codes = set()
    for member in dossier["members"]:
        if not isinstance(member, dict):
            raise ValueError("标的字段无效")
        if _forbidden(member):
            raise ValueError("研究输入不能包含预测、仓位或风险结论")
        if set(member) != MEMBER_KEYS:
            raise ValueError("标的字段无效")
        code = member["code"]
        if code in codes or not isinstance(code, str) or not code:
            raise ValueError("证券代码重复或无效")
        codes.add(code)
        if member["status"] not in {"valid", "missing", "suspended", "conflict", "unlisted"}:
            raise ValueError("标的状态无效")
        if not isinstance(member["name"], str):
            raise ValueError("证券名称无效")
        if type(member["holding"]) is not bool or type(member["watchlist"]) is not bool:
            raise ValueError("持仓或自选标记无效")
        if type(member["riskExcluded"]) is not bool:
            raise ValueError("风险排除标记无效")
        quantity = member["quantity"]
        consecutive = member["consecutive"]
        if type(quantity) is not int or quantity < 0 or type(consecutive) is not int or consecutive < 0:
            raise ValueError("持仓数量或连续行情天数无效")
        if member["reason"] is not None and not isinstance(member["reason"], str):
            raise ValueError("状态原因无效")
        if not isinstance(member["risks"], list) or any(not isinstance(item, str) for item in member["risks"]):
            raise ValueError("风险提示无效")
        _validate_screen(member["screen"])
    seen = set()
    for fact in dossier["facts"]:
        if not isinstance(fact, dict) or set(fact) != FACT_KEYS or _forbidden(fact):
            raise ValueError("证据字段无效")
        if fact["code"] not in codes or not str(fact["id"]).startswith(f"{fact['code']}:"):
            raise ValueError("证据编号与证券代码不一致")
        if fact["id"] in seen:
            raise ValueError("证据编号重复")
        seen.add(fact["id"])
        for key in ("field", "unit", "source", "visibleAt"):
            _text(fact[key], key)
        if type(fact["usable"]) is not bool:
            raise ValueError("证据可用性无效")
        if fact["value"] is None or (isinstance(fact["value"], str) and not fact["value"]):
            raise ValueError("证据取值无效")
        if isinstance(fact["value"], str) and len(fact["value"]) > 500:
            raise ValueError("证据取值过长")
        if _number(fact["value"]) is None and not isinstance(fact["value"], str):
            raise ValueError("证据取值无效")
        for key in ("tradeDate", "reportDate"):
            if fact[key] is not None and (not isinstance(fact[key], str) or not _DATE.match(fact[key])):
                raise ValueError("证据日期无效")
        if fact["detail"] is not None and not isinstance(fact["detail"], str):
            raise ValueError("证据说明无效")


def _validate_screen(screen: Any) -> None:
    if screen is None:
        return
    if not isinstance(screen, dict) or set(screen) != SCREEN_KEYS or _forbidden(screen):
        raise ValueError("筛选输入无效")
    for key in SCREEN_KEYS:
        if _number(screen[key]) is None:
            raise ValueError("筛选输入不是有限数")
    if screen["relativeAmount"] <= 0 or screen["maxRange"] < 0 or screen["amount"] < 0:
        raise ValueError("筛选输入越界")


def _forbidden(value: Any) -> bool:
    if isinstance(value, dict):
        return any(key in FORBIDDEN_KEYS or _forbidden(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_forbidden(item) for item in value)
    return False


def _text(value: Any, label: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}无效")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _by_code(facts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        grouped.setdefault(fact["code"], []).append(fact)
    return grouped


def _ids(facts: list[dict[str, Any]], field: str, usable: bool | None = None) -> list[str]:
    chosen = []
    for fact in facts:
        if fact["field"] != field:
            continue
        if usable is not None and fact["usable"] is not usable:
            continue
        chosen.append(fact["id"])
    return chosen


def _one_word_ids(facts: list[dict[str, Any]]) -> list[str]:
    paired: dict[str, dict[str, dict[str, Any]]] = {}
    for fact in facts:
        if fact["field"] not in {"high", "low"} or not fact["usable"]:
            continue
        paired.setdefault(fact["tradeDate"] or "", {})[fact["field"]] = fact
    if not paired:
        return []
    last = paired[max(paired)]
    if "high" in last and "low" in last and last["high"]["value"] == last["low"]["value"]:
        return [last["high"]["id"], last["low"]["id"]]
    return []


def _skip(member: dict[str, Any], reason: str, cites: list[str]) -> dict[str, Any]:
    return {"code": member["code"], "name": member["name"], "reason": reason, "cites": cites}
