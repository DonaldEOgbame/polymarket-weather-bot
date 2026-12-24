import json
from datetime import date, datetime, timedelta, timezone

import pytest

import bot as b

END = date(2026, 7, 6)


def q(bucket, city="Paris", day="July 6"):
    return b.parse_question(f"Will the highest temperature in {city} be {bucket} on {day}?", END)


@pytest.mark.parametrize("bucket,lo,hi", [
    ("31°C", 86.9, 88.7), ("-3°C", 25.7, 27.5), ("28°C or below", None, 83.3),
    ("34°C or higher", 92.3, None), ("between 76-77°F", 75.5, 77.5),
    ("90°F or higher", 89.5, None), ("between 66°F and 67°F", 65.5, 67.5), ("between -5--3°F", -5.5, -2.5)])
def test_buckets(bucket, lo, hi):
    p = q(bucket)
    assert p["lo"] == (None if lo is None else pytest.approx(lo))
    assert p["hi"] == (None if hi is None else pytest.approx(hi))


def test_unreadable_questions_are_skipped():
    assert q("31°C", city="Atlantis") is None
    assert q("above 31°C") is None
    assert q("31") is None
    assert b.parse_question("Will it rain in Paris on July 6?", END) is None


def test_year_rollover():
    p = b.parse_question("Will the lowest temperature in New York City be 30°F or below on January 1?",
                         date(2026, 12, 31))
    assert (p["date"], p["city"], p["high"]) == ("2027-01-01", "New York", False)


def test_gap():
    assert b.gap(80, 85, 87) == 5
    assert b.gap(90, 85, 87) == 3
    assert b.gap(86, 85, 87) < 0
    assert b.gap(90, 85, None) < 0
    assert b.gap(80, None, 77) == 3


def test_fill_walks_the_book():
    asks = [(0.60, 1.0), (0.62, 100.0)]
    assert b.fill_from_book(asks, 2, 0.62) == pytest.approx(1 + 1.4 / 0.62)
    assert b.fill_from_book(asks, 2, 0.61) is None


def raw(rules, **over):
    return {"active": True, "closed": False, "endDate": "2026-07-06T12:00:00Z", "conditionId": "0x1",
            "outcomes": '["Yes", "No"]', "clobTokenIds": '["111", "222"]', "bestBid": 0.4,
             "description": rules,
            "question": "Will the highest temperature in Paris be 31°C on July 6?", **over}


def test_market_must_name_our_station():
    assert b.read_market(raw("https://www.wunderground.com/history/daily/fr/LFPB"))["token"] == "222"
    assert b.read_market(raw("LFPB"))["ask"] == 0.6
    assert b.read_market(raw("LFPB", bestBid=None))["ask"] is None
    assert b.read_market(raw("https://www.wunderground.com/history/daily/fr/LFPG")) is None


def test_renamed_cities_and_hong_kong():
    assert q("5°C", city="Seoul (Incheon)")["city"] == "Seoul"
    assert q("20°C", city="Hong Kong") is None


def test_forecast_skips_today_and_thin_data(monkeypatch):
    days = [(datetime.now(timezone.utc) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)]
    daily = {"time": days}
    for i, m in enumerate(b.MODELS):
        daily[f"temperature_2m_max_{m}"] = [80, 80 + i, None if i < 2 else 80]
    monkeypatch.setattr(b, "get", lambda *a, **k: {"utc_offset_seconds": 0, "daily": daily})
    assert b.fetch_forecasts({"Paris"}) == {("Paris", days[1], True): 81.5 + b.HIGH_WARM_F}


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A bot in a fake world. Edit `w` to change what the network says."""
    day = (date.today() + timedelta(days=1)).isoformat()
    w = {"asks": [(0.60, 100.0)], "bid": 0.58, "winner": None, "forecast": 80.0, "day": day,
         "markets": [{"city": c, "high": True, "lo": 86.0, "hi": 88.0, "date": day, "id": c,
                      "token": c, "question": c, "ask": 0.6} for c in ("Paris", "Paris", "London", "Madrid",
                                                            "Tokyo", "Seoul", "Miami")]}
    monkeypatch.setattr(b, "fetch_markets", lambda: w["markets"])
    monkeypatch.setattr(b, "fetch_forecasts", lambda cs: {(c, day, True): w["forecast"] for c in cs})
    monkeypatch.setattr(b, "fetch_book", lambda t: (w["asks"], w["bid"]))
    monkeypatch.setattr(b, "winner", lambda i: w["winner"])
    w["bot"] = b.Bot(tmp_path / "state.json")
    return w


def test_buys_up_to_the_limit_once_per_city_day(world):
    bot = world["bot"]
    bot.cycle()
    assert [t["question"] for t in bot.trades(True)] == ["Paris", "London", "Madrid", "Tokyo"]
    bot.cycle()
    assert len(bot.trades(True)) == b.MAX_OPEN
    assert bot.state["error"] is None


@pytest.mark.parametrize("change", [
    {"asks": [(0.49, 100.0)], "bid": 0.48}, {"asks": [(0.81, 100.0)], "bid": 0.80},
    {"bid": 0.50}, {"asks": [(0.60, 1.0)]}, {"asks": []}, {"forecast": 83.5}])
def test_does_not_buy(world, change):
    world.update(change)
    world["bot"].cycle()
    assert world["bot"].trades(True) == []


def test_settlement_and_cash(world):
    bot = world["bot"]
    world["markets"] = world["markets"][:1]
    bot.cycle()
    cost = 2 + b.fee(0.6, 2 / 0.6)
    assert bot.cash == pytest.approx(b.BANKROLL - cost, abs=0.01)
    world["winner"] = "NO"
    bot.cycle()
    assert bot.realised() == pytest.approx(2 / 0.6 - cost, abs=0.001)
    assert bot.trades(True) == [] and len(bot.trades(False)) == 1  # and no re-entry


def test_loss_limit_stops_buying(world):
    bot = world["bot"]
    bot.cycle()
    world["winner"] = "YES"
    bot.cycle()
    assert bot.realised() < -b.MAX_LOSS and bot.trades(True) == []
    assert "loss limit" in bot.summary()["alerts"][0]


def test_state_survives_restart_and_damage_is_not_ignored(world):
    bot = world["bot"]
    bot.cycle()
    assert len(b.Bot(bot.path).trades(True)) == b.MAX_OPEN
    bot.path.write_text("{oops")
    with pytest.raises(json.JSONDecodeError):
        b.Bot(bot.path)


class FakeWallet:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def cash(self):
        return 50.0

    def buy(self, token, dollars, limit):
        self.calls.append((token, dollars, limit))
        if self.fail:
            raise TimeoutError("timed out")
        return 3.0, 1.8


def go_live(world, monkeypatch, wallet):
    monkeypatch.setattr(b, "PAPER", False)
    monkeypatch.setattr(b, "MODE", "live")
    bot = b.Bot(world["bot"].path)
    bot.wallet = wallet
    return bot


def test_live_books_the_real_fill(world, monkeypatch):
    wallet = FakeWallet()
    bot = go_live(world, monkeypatch, wallet)
    bot.cycle()
    assert wallet.calls[0] == ("Paris", b.STAKE, 0.62)
    assert bot.trades(True)[0]["shares"] == 3.0


def test_lost_order_reply_holds_a_slot_and_never_retries(world, monkeypatch):
    wallet = FakeWallet(fail=True)
    bot = go_live(world, monkeypatch, wallet)
    for _ in range(8):
        bot.cycle()
    assert [c[0] for c in wallet.calls] == ["Paris", "London", "Madrid", "Tokyo"]
    assert "Check Polymarket" in bot.summary()["alerts"][0]


def test_paper_trades_never_show_as_live(world, monkeypatch):
    world["bot"].cycle()
    assert go_live(world, monkeypatch, FakeWallet()).summary()["open"] == []
