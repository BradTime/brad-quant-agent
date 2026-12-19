"""Market data endpoints (compatible with the existing frontend market API)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response

from app.api.deps import get_current_user, optional_market_user
from app.core.asof import parse_as_of
from app.core.config import settings
from app.core.response import error, success
from app.models.user import User
from app.schemas.market import ScreenRequest
from app.services import light_review, market, personal_review, research_pools, research_sync
from app.services import rate_limit as rate_limit_service

router = APIRouter()

_MAX_PAGE_SIZE = 200
_MAX_KLINE_COUNT = 500


def _parse_financial_as_of(value: str | None) -> datetime | None:
    """Compatibility wrapper around the shared API/AI PIT parser."""
    try:
        return parse_as_of(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="asOf 必须是 RFC3339 或 ISO 日期") from exc


@router.get("/quotes")
def quotes(
    page: int = 1,
    pageSize: int = 20,
    sortBy: str = "price",
    sortOrder: str = "desc",
    _user: User = Depends(get_current_user),
) -> dict:
    page_size = max(1, min(pageSize, _MAX_PAGE_SIZE))
    return success(market.get_quotes(page, page_size, sortBy, sortOrder))


@router.get("/quotes/popular")
def popular(limit: int = 20, _user: User = Depends(get_current_user)) -> dict:
    data = market.get_quotes(1, limit, "changePercent", "desc")
    return success(data["stocks"])


@router.get("/quote/{code}")
def quote(code: str, _user: User = Depends(get_current_user), response: Response = None) -> dict:
    if settings.light_mode:
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        q = market.get_quote(code, user_id=str(_user.id))
    else:
        q = market.get_quote(code)
    if q is None:
        return error("未找到该标的的实时行情", code=404, http_status=404)
    return success(q)


@router.get("/indexes")
def indexes(_user: User = Depends(get_current_user)) -> dict:
    return success(market.get_indexes_as_stockquotes())


@router.get("/kline")
def kline(
    symbol: str, period: str = "day", count: int = 100,
    user: User | None = Depends(optional_market_user), response: Response = None,
) -> dict:
    n = max(1, min(count, _MAX_KLINE_COUNT))
    if settings.light_mode:
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        if getattr(user, "id", None):
            return success(market.get_kline(symbol, period, n, user_id=str(user.id)))
    return success(market.get_kline(symbol, period, n))


@router.get("/instruments")
def instruments(search: str | None = None, limit: int = 50) -> dict:
    return success(market.search_instruments(search, limit))


@router.get("/stock/{code}")
def stock_profile(code: str) -> dict:
    return success(market.get_stock_profile(code))


@router.get("/capital-flow")
def capital_flow(
    code: str,
    limit: int = Query(default=30, ge=1, le=120),
    asOf: str | None = None,
) -> dict:
    return success(
        market.get_capital_flow(
            code, limit, _parse_financial_as_of(asOf)
        )
    )


@router.get("/financials")
def financials(code: str, limit: int = 12, asOf: str | None = None) -> dict:
    return success(market.get_financials(code, limit, _parse_financial_as_of(asOf)))


@router.get("/dragon-tiger")
def dragon_tiger(code: str, limit: int = 20) -> dict:
    return success(market.get_dragon_tiger(code, limit))


@router.get("/news")
def news(code: str, limit: int = 20) -> dict:
    return success(market.get_news(code, limit))


@router.get("/freshness")
def freshness() -> dict:
    return success(market.freshness_snapshot())


@router.post("/screen")
def screen(body: ScreenRequest, _user: User = Depends(get_current_user)) -> dict:
    return success(
        market.screen_stocks(
            body.filters or {}, body.limit, body.sortBy, body.sortOrder
        )
    )


@router.post("/refresh/{code}")
def refresh(code: str, user: User = Depends(get_current_user)) -> dict:
    uid = str(user.id)
    try:
        canonical = market.canonical_stock_code(code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    wait = rate_limit_service.acquire_refresh_cooldown(uid, canonical)
    if wait is not None:
        return error(
            f"刷新过于频繁，请 {int(wait) + 1} 秒后再试",
            code=429,
            http_status=429,
        )
    result = market.refresh_stock(canonical, user_id=uid)
    return success(result)


@router.get("/forward-review")
def forward_review(_user: User = Depends(get_current_user)) -> dict:
    from app.services import forward_review as review

    if not settings.light_mode:
        return success({"enabled": False})
    return success({"enabled": True, "aiEnabled": settings.light_ai_enabled,
                    "marketEnabled": settings.light_market_enabled, **review.report()})


@router.get("/data-quality")
def data_quality(
    response: Response, pool: research_pools.Pool = "core", user: User = Depends(get_current_user),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    if not settings.light_mode:
        return success({"enabled": False})
    return success(research_pools.quality(str(user.id), pool))


@router.post("/data-quality/refresh", status_code=202)
def refresh_core(background_tasks: BackgroundTasks, user: User = Depends(get_current_user)):
    if not settings.light_mode:
        raise HTTPException(409, "轻量模式未开启")
    uid = str(user.id)
    wait = rate_limit_service.acquire_refresh_cooldown(uid, "core")
    if wait is not None:
        return error(f"请 {int(wait) + 1} 秒后重试", code=429, http_status=429)
    task = research_sync.reserve("core", uid)
    if task:
        background_tasks.add_task(research_sync.execute, task)
        background_tasks.add_task(personal_review.settle_due, uid)
    return success({"started": bool(task)})


@router.get("/personal-review")
def personal_history(response: Response, user: User = Depends(get_current_user)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    if not settings.light_mode:
        return success({"enabled": False})
    return success(personal_review.report(str(user.id)))


@router.get("/light-panel")
def light_panel_view(response: Response, user: User = Depends(get_current_user)) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    if not settings.light_mode:
        return success({"enabled": False})
    return success(light_review.current(str(user.id)))


@router.post("/light-panel")
def light_panel_record(user: User = Depends(get_current_user)) -> dict:
    if not settings.light_mode:
        raise HTTPException(409, "轻量模式未开启")
    return success(light_review.record(str(user.id)))


@router.post("/personal-review")
def verify_personal(record: bool = False, user: User = Depends(get_current_user)) -> dict:
    if not settings.light_mode:
        raise HTTPException(409, "轻量模式未开启")
    uid = str(user.id)
    personal_review.settle_due(uid)
    result = personal_review.record(uid) if record else "checked"
    return success({"action": result, **personal_review.report(uid)})
