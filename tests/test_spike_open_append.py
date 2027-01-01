"""휴장일에는 울리지 않고, 같은 내 종목의 재알림은 먼저 나간 글에 덧붙는지(2027-01-02) — 네트워크·발송 없이."""
import datetime as real
import types

import pytest

import spike_watch as sw
from test_spike_amount_volume import Bench, quote


@pytest.fixture
def bench(tmp_path, monkeypatch):
    b = Bench(tmp_path, monkeypatch)
    b.edits, b.reasons = [], []
    monkeypatch.setattr(sw, "edit_text", lambda mid, text: b.edits.append((mid, text)) or True)
    monkeypatch.setattr(sw, "reason_followups", lambda sigs, *a, **k: b.reasons.append([(x["name"], x.get("msg")) for x in sigs]))
    b.holdings = {"009240": "한샘", "005930": "삼성전자"}
    return b


def test_append_then_limit_up_is_new(bench):
    bench.quotes = {"009240": quote("한샘", 5.2, 100)}
    bench.tick((9, 6))
    bench.quotes = {"009240": quote("한샘", 10.4, 100)}
    bench.tick((9, 9))
    assert len(bench.sent) == 1 and len(bench.edits) == 1
    mid, text = bench.edits[0]
    assert mid == 1 and "↳ 09:09" in text and "+10% 돌파" in text and "+5% 돌파" in text
    assert bench.reasons[-1] == [("한샘", 1)]                 # '왜' 답글이 먼저 나간 글에 달린다
    bench.quotes = {"009240": quote("한샘", 29.9, 100)}
    bench.tick((9, 20))
    assert len(bench.sent) == 2 and "상한가" in "\n".join(bench.sent[1])


def test_mixed_new_and_old(bench):
    bench.quotes = {"009240": quote("한샘", 5.2, 100), "005930": quote("삼성전자", 1.0, 100)}
    bench.tick((9, 6))
    bench.quotes = {"009240": quote("한샘", 10.4, 100), "005930": quote("삼성전자", 5.5, 100)}
    bench.tick((9, 9))
    assert len(bench.edits) == 1 and len(bench.sent) == 2
    assert "삼성전자" in "\n".join(bench.sent[1]) and "한샘" not in "\n".join(bench.sent[1])


def test_old_message_or_failed_edit_goes_new(bench, monkeypatch):
    bench.quotes = {"009240": quote("한샘", 5.2, 100)}
    bench.tick((9, 6))
    bench.quotes = {"009240": quote("한샘", 10.4, 100)}
    bench.tick((11, 30))
    assert len(bench.sent) == 2 and not bench.edits
    monkeypatch.setattr(sw, "edit_text", lambda mid, text: False)
    bench.quotes = {"009240": quote("한샘", 15.4, 100)}
    bench.tick((11, 40))
    assert len(bench.sent) == 3


class Resp:
    def __init__(self, day):
        self.day = day

    def json(self):
        return {"datas": [{"localTradedAt": f"{self.day}T20:15:00+09:00"}]}


def test_market_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "STATE_DIR", tmp_path)
    now = real.datetime(2027, 1, 4, 9, 0)
    monkeypatch.setattr(sw.requests, "get", lambda *a, **k: Resp("2026-12-30"))
    assert sw.market_opened("20270104", now) == (False, "")
    monkeypatch.setattr(sw.requests, "get", lambda *a, **k: Resp("2027-01-04"))
    assert sw.market_opened("20270104", now.replace(hour=10)) == (True, "10:00")
    monkeypatch.setattr(sw.requests, "get", lambda *a, **k: 1 / 0)
    assert sw.market_opened("20270104", now.replace(hour=11)) == (True, "10:00")      # 적어 둔 것을 쓴다
    assert sw.market_opened("20270105", now) == (True, "")                               # 모르면 막지 않는다
    assert not sw.alerts_allowed(now.replace(hour=10, minute=3), "10:00")
    assert sw.alerts_allowed(now.replace(hour=10, minute=5), "10:00")
    assert sw.alerts_allowed(now.replace(minute=5), "09:00") and not sw.alerts_allowed(now.replace(minute=4), "09:00")


def test_holiday_tick_is_silent(bench, monkeypatch):
    monkeypatch.setattr(sw, "market_opened", lambda day, now: (False, ""))
    bench.quotes = {"009240": quote("한샘", 25.0, 100)}
    bench.tick((9, 5))
    assert bench.sent == [] and not (bench.state / "sent_20261116.json").exists()
