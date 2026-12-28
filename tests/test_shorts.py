"""Shorts on chosen symbols (TRADER_SHORTABLE_SYMBOLS).

Seams: ``Settings.symbol_registry`` (the gate marks listed symbols shortable, and only
those), ``evaluate_chain`` (an opening short and a cover trade whole shares, because
Alpaca fills neither fractionally nor by notional), ``AlpacaBroker.get_asset`` and the
loop build (the venue's shortable and easy-to-borrow flags must also agree), and the
runner end to end (a model short reaches the venue as a whole-share sell).
"""

from __future__ import annotations

import httpx
import pytest

from tests.test_risk_chain import ctx, denied_by
from tests.test_whole_shares import runner_on
from trader.core.symbols import AssetClass, make_symbol
from trader.core.types import OrderIntent, Side
from trader.ops.config import Settings
from trader.risk.guard import AccountState, evaluate_chain

PRICE = 36.0


def registry(shortable: str, extra: str = ""):
    return Settings(shortable_symbols=shortable, extra_symbols=extra).symbol_registry()


def test_the_gate_marks_only_the_listed_symbols_shortable():
    reg = registry("SPY, slv")

    assert reg.get("SPY").shortable and reg.get("SLV").shortable
    assert not reg.get("GLD").shortable and not reg.get("USO").shortable
    assert not registry("").get("SPY").shortable  # off by default


def test_the_gate_takes_extra_symbols_and_refuses_crypto_or_unknown_names():
    assert registry("AAPL", extra="AAPL").get("AAPL").shortable

    with pytest.raises(ValueError, match="crypto"):
        registry("ETH/USD")
    with pytest.raises(ValueError, match="unknown"):
        registry("ZZZZ")


SLV = make_symbol("SLV", AssetClass.COMMODITY_ETF, shortable=True)


def short(intent: OrderIntent, *, held: float = 0.0, symbol=SLV):
    return evaluate_chain(
        ctx(
            intent=intent,
            symbol=symbol,
            price=PRICE,
            account=AccountState(equity=100_000.0, positions={symbol.ticker: held}),
        )
    )


def test_an_opening_short_trades_whole_shares_even_on_a_fractionable_symbol():
    outcome = short(OrderIntent("SLV", Side.SELL, notional=1_000.0))

    assert outcome.approved, outcome.reason
    assert (outcome.intent.qty, outcome.intent.notional) == (27, None)  # 1000 / 36 = 27.8
    assert "27 whole shares" in outcome.verdicts[-1].reason


def test_an_opening_short_worth_less_than_one_share_is_denied():
    outcome = short(OrderIntent("SLV", Side.SELL, notional=20.0))

    assert denied_by(outcome) in {"whole_shares", "min_notional", "no_trade_band"}


def test_a_cover_trades_whole_shares_or_the_whole_short():
    partial = short(OrderIntent("SLV", Side.BUY, notional=200.0), held=-10)
    assert partial.approved and (partial.intent.qty, partial.intent.notional) == (5, None)

    full = short(OrderIntent("SLV", Side.BUY, notional=1_000.0), held=-10)
    assert full.approved and full.intent.qty == 10


def test_a_partial_cover_under_one_share_takes_one_share_not_nothing():
    # #183: a 1-share GLD short at 331.35; the exit review asked to cover 165 (half).
    gld = make_symbol("GLD", AssetClass.COMMODITY_ETF, shortable=True)
    outcome = evaluate_chain(
        ctx(
            intent=OrderIntent("GLD", Side.BUY, notional=165.0),
            symbol=gld,
            price=331.35,
            account=AccountState(equity=100_000.0, positions={"GLD": -1}),
        )
    )
    assert outcome.approved, outcome.reason
    assert (outcome.intent.qty, outcome.intent.notional) == (1, None)
    last = outcome.verdicts[-1]
    assert (last.check, last.action) == ("whole_shares", "clamp")
    assert "rounded up to 1 whole share" in last.reason

    # A larger short covers one share: the smallest cover, never the whole short.
    three = short(OrderIntent("SLV", Side.BUY, notional=0.2 * PRICE), held=-3)
    assert three.approved and three.intent.qty == 1

    # Opening a short under one share is still denied.
    opened = short(OrderIntent("SLV", Side.SELL, notional=0.6 * PRICE))
    assert denied_by(opened) in {"whole_shares", "min_notional", "no_trade_band"}


def test_longs_on_a_shortable_symbol_stay_fractional():
    outcome = short(OrderIntent("SLV", Side.BUY, notional=1_000.0))

    assert outcome.approved and outcome.intent.notional is not None


def test_a_symbol_off_the_gate_still_refuses_an_opening_short():
    gld = make_symbol("GLD", AssetClass.COMMODITY_ETF)
    outcome = short(OrderIntent("GLD", Side.SELL, notional=1_000.0), symbol=gld)

    assert denied_by(outcome) == "class_policy" and "not shortable" in outcome.reason


async def test_the_broker_reads_shortable_and_easy_to_borrow():
    from tests.test_executor import broker_with

    flags = {"status": "active", "tradable": True, "fractionable": True}
    etb = broker_with(
        lambda r: httpx.Response(200, json={**flags, "shortable": True, "easy_to_borrow": True})
    )
    asset = await etb.get_asset("SLV")
    assert (asset.shortable, asset.easy_to_borrow) == (True, True)

    bare = await broker_with(lambda r: httpx.Response(200, json=flags)).get_asset("SLV")
    assert (bare.shortable, bare.easy_to_borrow) == (False, False)  # absent is no


class ShortVenue:
    """The whole-share test venue, with per-symbol shortable/easy-to-borrow flags."""

    def __init__(self, borrow: dict[str, tuple[bool, bool]], *, down: bool = False):
        from tests.test_whole_shares import VenueWithAssets

        self.inner = VenueWithAssets({t: (True, True) for t in borrow}, down=down)
        self.borrow = borrow

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def get_asset(self, symbol):
        from trader.brokers.base import VenueAsset

        base = await self.inner.get_asset(symbol)
        shortable, etb = self.borrow[symbol]
        return VenueAsset(base.symbol, base.tradable, base.fractionable, shortable, etb)


async def test_the_loop_keeps_a_short_only_when_the_venue_can_lend_it(db):
    syms = [make_symbol(t, AssetClass.COMMODITY_ETF, shortable=True) for t in ("SLV", "USO")]
    syms.append(make_symbol("GLD", AssetClass.COMMODITY_ETF))  # off the gate
    venue = ShortVenue({"SLV": (True, True), "USO": (True, False), "GLD": (True, True)})
    runner = runner_on(db, venue, syms)

    await runner.refresh_venue_flags()

    assert runner.symbol("SLV").shortable
    assert not runner.symbol("USO").shortable  # hard to borrow
    assert not runner.symbol("GLD").shortable  # the venue never widens the gate


async def test_a_failed_lookup_fails_closed_to_no_shorts(db):
    slv = make_symbol("SLV", AssetClass.COMMODITY_ETF, shortable=True)
    runner = runner_on(db, ShortVenue({}, down=True), [slv])

    await runner.refresh_venue_flags()

    assert runner.symbol("SLV").shortable is False


async def test_a_model_short_reaches_the_venue_as_a_whole_share_sell(db):
    import json

    from tests.test_loop import NOW

    sell = json.dumps(
        {
            "action": "open",
            "side": "sell",
            "notional_usd": 500.0,
            "conviction": 0.7,
            "rationale": "price below sma_20 and ema_12",
        }
    )
    slv = make_symbol("SLV", AssetClass.COMMODITY_ETF, shortable=True)
    venue = ShortVenue({"SLV": (True, True)})
    runner = runner_on(db, venue, [slv], replies=[sell])  # $500 at the stub's $159
    await runner.refresh_venue_flags()

    [result] = await runner.tick(NOW)

    assert result.status == "executed", result.reason
    assert venue.inner.fake.submitted[0]["qty"] == 3  # 500 / 159 = 3.14
    order = await db.fetch_one("SELECT side, qty, notional FROM orders")
    assert (order["side"], float(order["qty"]), order["notional"]) == ("sell", 3, None)
