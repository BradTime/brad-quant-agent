from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from scripts.backfill_free_history import aligned_factors, decode, status_intervals

D1 = date(2026, 10, 23)
D2 = date(2026, 10, 26)
D3 = date(2026, 10, 27)


def test_alignment_preserves_scale_and_corporate_action():
    factors = [
        ["sh.600000", "2026-07-16", "", "13.367013", ""],
        ["sh.600000", "2026-10-27", "", "14.7037143", ""],
    ]
    assert aligned_factors("600000.SH", factors, [D2, D3], (D1, Decimal("17.3774"))) == {
        D2: Decimal("17.3774"),
        D3: Decimal("19.11514"),
    }
    with pytest.raises(ValueError):
        aligned_factors("600001.SH", factors, [D2, D3], None)


def test_no_actions_and_invalid_factors():
    assert aligned_factors("600000.SH", [], [D2], None) == {D2: 1}
    for value in ["-1", "0", "NaN", "Infinity"]:
        with pytest.raises(ValueError):
            aligned_factors("600000.SH", [["sh.600000", "2026-10-26", "", value, ""]], [D2], None)


def test_suspension_is_evidence_not_a_flat_bar():
    good = ["2026-10-26", "9", "10", "8", "9", "100", "910", "1", "0"]
    suspended = ["2026-10-27", "", "", "", "", "", "", "0", "1"]
    bars, halts, states = decode("600000.SH", [good, suspended], {D2, D3})
    assert set(bars) == {D2}
    assert halts == {D3}
    assert states == {D2: "normal", D3: "st"}
    for bad in [[good], [good, good], [good, suspended[:-1] + [""]]]:
        with pytest.raises(ValueError):
            decode("600000.SH", bad, {D2, D3})


def test_status_history_never_replaces_existing_interval():
    old = SimpleNamespace(start_date=D1, end_date=None, status_type="star_st")
    assert status_intervals({D2: "st", D3: "normal"}, [old]) == ([], [D3.isoformat()])
    intervals, conflicts = status_intervals({D1: "normal", D2: "normal", D3: "st"}, [])
    assert not conflicts
    assert [i["end_date"] for i in intervals] == [D2, D3]


def test_login_retry_keeps_current_symbol(monkeypatch):
    from unittest.mock import Mock

    from scripts import backfill_free_history as history

    worker = Mock()
    attempts = Mock(side_effect=[history.HistoryLoginError(), {"daily": 36}])
    monkeypatch.setattr(history, "process", attempts)
    sleep = Mock()
    monkeypatch.setattr(history.time, "sleep", sleep)
    item = {"code": "300877.SZ"}
    assert history.process_with_retry(worker, item, [D1], 60) == {"daily": 36}
    sleep.assert_called_once_with(30)
    assert attempts.call_count == 2
    assert attempts.call_args_list[0] == attempts.call_args_list[1]
    attempts.side_effect = history.HistoryLoginError()
    with pytest.raises(history.HistoryLoginError):
        history.process_with_retry(worker, item, [D1], 0)
