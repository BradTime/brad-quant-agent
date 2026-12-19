"""Isolate BaoStock's process-global socket and bound blocked SDK calls."""

from __future__ import annotations

import multiprocessing
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime

from app.core.dtutil import parse_date
from app.providers import symbols
from app.providers.baostock_provider import BaoStockProvider, _bs_session, _collect
from app.providers.base import BarDTO


def is_stock(code: str) -> bool:
    six, exchange = symbols.split_canonical(code)
    prefixes = {"SH": ("60", "68"), "SZ": ("00", "30"), "BJ": ("43", "83", "87", "88", "92")}
    return len(six) == 6 and six.isdigit() and six.startswith(prefixes.get(exchange, ()))


@dataclass
class RecentSeries:
    bars: list[BarDTO]
    suspended: set[date]
    st: dict[date, bool]


def _recent_stocks(bs, code, start, end):
    """Preserve non-trading evidence instead of treating flat bars as closes."""
    result = bs.query_history_k_data_plus(
        symbols.to_baostock(code),
        "date,open,high,low,close,volume,amount,tradestatus,isST",
        start_date=start, end_date=end, frequency="d", adjustflag="3",
    )
    series = RecentSeries([], set(), {})
    for stamp, op, high, low, close, volume, amount, trading, st in _collect(result):
        day = parse_date(stamp)
        if not day or day in series.st or trading not in {"0", "1"} or st not in {"0", "1"}:
            raise ValueError("日线状态不可核实")
        series.st[day] = st == "1"
        if trading == "0":
            series.suspended.add(day)
            continue
        series.bars.append(BarDTO(
            code=code, dt=datetime.combine(day, datetime.min.time()),
            open=op, high=high, low=low, close=close, volume=volume, amount=amount,
        ))
    return series


def _sina(code: str, day: str, start: str | None = None):
    import akshare as ak

    symbol = symbols.to_baostock(code).replace(".", "")
    compact = day.replace("-", "")
    data = ak.stock_zh_a_daily(
        symbol=symbol, start_date=(start or day).replace("-", ""), end_date=compact, adjust=""
    )
    return [
        BarDTO(
            code=code,
            dt=datetime.combine(row.date, datetime.min.time()),
            open=row.open,
            high=row.high,
            low=row.low,
            close=row.close,
            volume=row.volume,
            amount=row.amount,
        )
        for row in data.itertuples()
    ]


def _serve(pipe, source, include_suspended):
    import contextlib
    import io

    with pipe, contextlib.redirect_stdout(io.StringIO()), ExitStack() as stack:
        bs = None
        while True:
            try:
                code, day, start, index, recent = pipe.recv()
            except EOFError:
                return
            try:
                if source == "baostock":
                    if bs is None:
                        import baostock.common.contants as constants

                        constants.BAOSTOCK_PER_PAGE_COUNT = 100
                        bs = stack.enter_context(_bs_session())
                        if start:
                            pipe.send((True, "connected"))
                    if recent and is_stock(code):
                        data = _recent_stocks(bs, code, start, day)
                    elif recent:
                        data = BaoStockProvider.session_daily_bars(bs, code, start, day)
                    elif start:
                        data = _history(bs, code, start, day, index)
                    elif code:
                        data = BaoStockProvider.session_daily_bars(bs, code, day, day)
                    else:
                        result = bs.query_all_stock(day=day)
                        rows = _collect(result)
                        # SDK may report EOF on network failure at a page boundary.
                        if len(result.data) >= 100:
                            raise RuntimeError("BaoStock 分页未完成")
                        data = {
                            symbols.from_baostock(c): name
                            for c, status, name in rows
                            if (status == "1" or (include_suspended and status == "0"))
                            and is_stock(symbols.from_baostock(c))
                        }
                elif code:
                    data = _sina(code, day, start)
                else:
                    import akshare as ak

                    data = {
                        symbols.to_canonical(str(r.code).zfill(6)): r.name
                        for r in ak.stock_info_a_code_name().itertuples()
                    }
                pipe.send((True, data))
            except Exception as exc:
                pipe.send((False, type(exc).__name__))


class HistoryLoginError(ConnectionError):
    """No BaoStock session was established, so the symbol is still pending."""


class Worker:
    def __init__(self, source: str, *, include_suspended: bool = False):
        self.source = source
        self.include_suspended = include_suspended
        self.process = None

    def request(
        self, code: str, day: date, *, start: date | None = None, index=False, recent=False
    ):
        opening = self.process is None
        if opening:
            ctx = multiprocessing.get_context("spawn")
            self.pipe, child = ctx.Pipe()
            self.process = ctx.Process(
                target=_serve, args=(child, self.source, self.include_suspended), daemon=True
            )
            self.process.start()
            child.close()
        try:
            self.pipe.send((code, day.isoformat(), start and start.isoformat(), index, recent))
            if opening and start and self.source == "baostock":
                if not self.pipe.poll(20) or self.pipe.recv() != (True, "connected"):
                    raise HistoryLoginError("BaoStock 登录未完成")
            if not self.pipe.poll(
                120
                if start and not recent
                else 20
                if code
                else 300
                if self.source == "baostock"
                else 90
            ):
                raise TimeoutError(self.source)
            ok, result = self.pipe.recv()
            if not ok:
                raise RuntimeError(result)
            return result
        except Exception:
            self.close()
            raise

    def close(self):
        if self.process is not None:
            self.pipe.close()
            self.process.join(1)
            if self.process.is_alive():
                self.process.kill()
                self.process.join()
            self.process = None


def _history(bs, code, start, end, index):
    def complete(result):
        rows = _collect(result)
        if len(result.data) >= 100:
            raise RuntimeError("分页未完成")
        return rows

    fields = "date,open,high,low,close,volume,amount"
    if not index:
        fields += ",tradestatus,isST"
    symbol = symbols.to_baostock(code)
    bars = complete(
        bs.query_history_k_data_plus(
            symbol, fields, start_date=start, end_date=end, frequency="d", adjustflag="3"
        )
    )
    factors = (
        []
        if index
        else complete(bs.query_adjust_factor(code=symbol, start_date="1990-01-01", end_date=end))
    )
    return bars, factors
