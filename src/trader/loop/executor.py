"""Executor — the only code that talks to a broker, and only about approved intents.

    RiskOutcome.executable() → persist order row → submit → stream fills → ledger

Discipline, each earned the hard way in v1 —

- **The chokepoint link.** ``execute()`` starts by calling ``outcome.executable()``, which
  raises ``RiskDenied`` unless the chain approved. There is no other entry point and no
  way to hand this class a bare ``OrderIntent``.
- **Persist before submit.** The order row (with its idempotency key) exists in our store
  *before* the venue is told anything, so a crash between submit and ack is recoverable
  rather than invisible.
- **Idempotent by construction.** A fresh UUID ``client_order_id`` per intent; a duplicate
  rejection (HTTP 422) means a previous submit landed, so we adopt that order instead of
  placing a second one.
- **Opens are best-effort, closes must land.** A failed open is journaled and dropped; a
  failed close is journaled loudly because an unmanaged position is the worse risk
  (see docs/lessons.md#closes-must-land).
- **Crypto cannot take notional orders** at Alpaca (notional needs TIF ``day``; crypto
  only supports ``gtc``/``ioc``), so notional is converted to quantity here using the same
  price the risk chain sized against. A crypto **sell** is then clamped to held qty —
  notional/mark conversion overshoots the fee-adjusted book (live 2026-09-18: two ETH
  closes 403'd requesting 0.196488897 against 0.196485132 available).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

import structlog

from trader.brokers.base import Broker, BrokerError, DuplicateOrder, OrderEvent
from trader.core.symbols import AssetClass, Symbol
from trader.core.types import OrderIntent, Side
from trader.risk.breakers import BreakerStore
from trader.risk.guard import RiskOutcome
from trader.risk.sleeves import UNATTRIBUTED_BOT_ID
from trader.store.audit import audit
from trader.store.db import Database
from trader.store.repos import BotPositionsRepo, OrdersRepo, PositionsRepo

log = structlog.get_logger(__name__)

#: Stream event vocabulary -> the status we store on the order row.
EVENT_STATUS = {
    "new": "submitted",
    "accepted": "submitted",
    "pending_new": "submitted",
    "partial_fill": "partially_filled",
    "fill": "filled",
    "canceled": "canceled",
    "expired": "canceled",
    "rejected": "rejected",
    "done_for_day": "canceled",
}

#: Positions that differ from the broker by more than this are drift, not rounding.
DRIFT_TOLERANCE = 1e-6


@dataclass(frozen=True)
class ExecutionResult:
    submitted: bool
    client_order_id: str
    order_id: int | None = None
    broker_order_id: str | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "submitted": self.submitted,
            "client_order_id": self.client_order_id,
            "order_id": self.order_id,
            "broker_order_id": self.broker_order_id,
            "reason": self.reason,
        }


def _sleeve_of(bot_id: int | None) -> int:
    """The Sleeve an order folds into: an unattributed order is Bot #1's."""
    return UNATTRIBUTED_BOT_ID if bot_id is None else bot_id


def _fold_entry(
    held: float, avg: float | None, signed: float, new_qty: float, price: float | None
) -> float | None:
    """Weighted average entry while adding; a reduction keeps the existing basis.

    The weights are the held and filled quantities, not ``new_qty``: a crypto fee comes
    out of the asset, so the venue's net ``new_qty`` is smaller than ``held + signed``,
    and dividing the gross cost by it books the fee into the entry price."""
    if held == 0 or (held > 0) != (signed > 0):
        return price if held == 0 else avg
    if price is not None and new_qty != 0:
        return ((held * (avg or price)) + (signed * price)) / (held + signed)
    return avg


def new_client_order_id() -> str:
    """Fresh per intent. Alpaca only guarantees uniqueness against *active* orders, so
    reusing an id from a dead order is undefined — never reuse (findings §3)."""
    return f"trader-{uuid.uuid4()}"


def venue_order_params(
    intent: OrderIntent,
    symbol: Symbol,
    price: float,
    *,
    held_qty: float | None = None,
) -> tuple[float | None, float | None, str]:
    """(qty, notional, time_in_force) as this venue will accept them."""
    if symbol.asset_class is AssetClass.CRYPTO:
        # Crypto: TIF gtc/ioc only, and notional requires day → always send quantity.
        qty = intent.qty if intent.qty is not None else (intent.notional or 0.0) / price
        if intent.side is Side.SELL and held_qty is not None:
            qty = min(qty, held_qty)
        return qty, None, "gtc"
    if intent.notional is not None:
        return None, intent.notional, "day"  # notional requires market + day
    return intent.qty, None, "day"


class Executor:
    def __init__(self, db: Database, broker: Broker) -> None:
        self._db = db
        self._broker = broker
        self._orders = OrdersRepo(db)
        self._positions = PositionsRepo(db)
        self._sleeves = BotPositionsRepo(db)
        self._breakers = BreakerStore(db)

    # -- submit ------------------------------------------------------------

    async def execute(
        self,
        outcome: RiskOutcome,
        symbol: Symbol,
        *,
        price: float,
        decision_id: int | None = None,
        bot_id: int | None = None,
    ) -> ExecutionResult:
        """Submit an APPROVED intent. Raises ``RiskDenied`` if it was not approved."""
        intent = outcome.executable()  # the chokepoint: no approval, no order
        client_order_id = new_client_order_id()
        held_qty = None
        # The Sleeve's holding: a Bot can sell only what its own fills built, and an
        # order against its sign (a sell of a long, a buy covering a short) is an exit.
        row = await self._sleeves.get(_sleeve_of(bot_id), symbol.ticker)
        signed = float(row["qty"]) if row is not None else 0.0
        closing = (signed > 0 and intent.side is Side.SELL) or (
            signed < 0 and intent.side is Side.BUY
        )
        if intent.side is Side.SELL and row is not None:
            held_qty = abs(signed)
        qty, notional, tif = venue_order_params(intent, symbol, price, held_qty=held_qty)

        # Persist BEFORE the venue knows anything, so a crash mid-submit is recoverable.
        order_id = await self._orders.insert(
            client_order_id=client_order_id,
            symbol=symbol.ticker,
            asset_class=str(symbol.asset_class),
            side=str(intent.side),
            qty=qty,
            notional=notional,
            order_type=intent.order_type,
            limit_price=intent.limit_price,
            time_in_force=tif,
            decision_id=decision_id,
            bot_id=bot_id,
        )

        try:
            order = await self._broker.submit_order(
                client_order_id=client_order_id,
                symbol=symbol.for_provider("alpaca_trading"),
                side=str(intent.side),
                qty=qty,
                notional=notional,
                order_type=intent.order_type,
                time_in_force=tif,
                limit_price=intent.limit_price,
            )
        except DuplicateOrder:
            # A previous submit landed: adopt it rather than placing a second order.
            existing = await self._broker.get_order_by_client_id(client_order_id)
            if existing is None:
                await self._fail(order_id, symbol, "duplicate id but no order found")
                return ExecutionResult(False, client_order_id, order_id, reason="duplicate")
            await self._orders.set_status(
                order_id, "submitted", broker_order_id=existing.broker_order_id, raw=existing.raw
            )
            return ExecutionResult(True, client_order_id, order_id, existing.broker_order_id)
        except BrokerError as exc:
            await self._fail(order_id, symbol, str(exc), closing=closing)
            return ExecutionResult(False, client_order_id, order_id, reason=str(exc))

        await self._orders.set_status(
            order_id, "submitted", broker_order_id=order.broker_order_id, raw=order.raw
        )
        await audit(
            self._db,
            actor="executor",
            category="order",
            action="submitted",
            subject=symbol.ticker,
            payload={
                "client_order_id": client_order_id,
                "broker_order_id": order.broker_order_id,
                "side": str(intent.side),
                "qty": qty,
                "notional": notional,
                "decision_id": decision_id,
            },
        )
        log.info(
            "order_submitted",
            symbol=symbol.ticker,
            client_order_id=client_order_id,
            broker_order_id=order.broker_order_id,
        )
        return ExecutionResult(True, client_order_id, order_id, order.broker_order_id)

    async def _fail(
        self, order_id: int, symbol: Symbol, reason: str, *, closing: bool = False
    ) -> None:
        await self._orders.set_status(order_id, "error", raw={"error": reason})
        await audit(
            self._db,
            actor="executor",
            category="order",
            action="submit_failed",
            subject=symbol.ticker,
            payload={"order_id": order_id, "reason": reason, "closing": closing},
        )
        # An open that didn't go through is a missed opportunity; a close that didn't is
        # an unmanaged position.
        (log.error if closing else log.warning)(
            "order_submit_failed", symbol=symbol.ticker, reason=reason, closing=closing
        )

    # -- stream ------------------------------------------------------------

    async def apply_event(self, event: OrderEvent) -> bool:
        """Fold one trade-update into the ledger. Idempotent on ``execution_id``."""
        row = await self._orders.get_by_client_order_id(event.client_order_id)
        if row is None:
            log.warning("order_event_unknown", client_order_id=event.client_order_id)
            return False

        status = EVENT_STATUS.get(event.event)
        if status:
            await self._orders.set_status(
                row["id"], status, broker_order_id=event.broker_order_id, raw=event.raw
            )

        if event.is_execution and event.fill_price:
            inserted = await self._orders.add_fill(
                row["id"],
                ts=event.ts,
                qty=event.filled_qty,
                price=event.fill_price,
                broker_fill_id=event.execution_id,
                raw=event.raw,
            )
            if inserted == 0:
                return False  # replayed execution, already in the ledger
            await self._apply_fill_to_position(row, event)
        return True

    async def _apply_fill_to_position(self, order_row: dict, event: OrderEvent) -> None:
        symbol = order_row["symbol"]
        signed = event.filled_qty if order_row["side"] == "buy" else -event.filled_qty
        current = await self._positions.get(symbol)
        held = float(current["qty"]) if current else 0.0
        # Venue truth wins when the event carries it: crypto fees come out of the asset,
        # so accumulating gross fill qty overstates the position by the fee (~25 bps —
        # the ledger's first ETH fill drifted exactly that much, 2026-09-14).
        new_qty = event.position_qty if event.position_qty is not None else held + signed
        avg = float(current["avg_entry_price"]) if current and current["avg_entry_price"] else None
        avg = _fold_entry(held, avg, signed, new_qty, event.fill_price)

        await self._positions.upsert(
            symbol=symbol,
            asset_class=order_row["asset_class"],
            qty=new_qty,
            avg_entry_price=avg,
        )
        await self._apply_fill_to_sleeve(order_row, signed, new_qty - held, event.fill_price)
        log.info("fill_applied", symbol=symbol, qty=event.filled_qty, position=new_qty)

    async def _apply_fill_to_sleeve(
        self, order_row: dict, signed: float, delta: float, price: float | None
    ) -> None:
        """Fold the fill into the ordering Bot's Sleeve by the same ``delta`` the account
        took (venue-corrected for crypto fees), so the Sleeves keep summing to positions.
        A reduction realizes P&L against the Sleeve's own entry."""
        bot_id = _sleeve_of(order_row["bot_id"])
        symbol = order_row["symbol"]
        current = await self._sleeves.get(bot_id, symbol)
        held = float(current["qty"]) if current else 0.0
        avg = float(current["avg_entry_price"]) if current and current["avg_entry_price"] else None
        realized = float(current["realized_pnl"]) if current else 0.0
        new_qty = held + delta
        if held != 0 and (held > 0) != (signed > 0) and avg is not None and price is not None:
            closed = min(abs(signed), abs(held))
            realized += closed * (price - avg) * (1.0 if held > 0 else -1.0)
        await self._sleeves.upsert(
            bot_id=bot_id,
            symbol=symbol,
            qty=new_qty,
            avg_entry_price=_fold_entry(held, avg, signed, new_qty, price),
            realized_pnl=realized,
        )

    # -- recovery / reconcile ---------------------------------------------

    async def recover_pending(self) -> list[dict[str, Any]]:
        """Resolve orders left mid-flight by a crash, using the idempotency key.

        A row that never reached the venue is closed out as an error; one that did is
        adopted with the venue's current status. This is why the row is written first.
        """
        rows = await self._db.fetch_all(
            "SELECT * FROM orders WHERE status IN ('new', 'submitted') ORDER BY id"
        )
        recovered: list[dict[str, Any]] = []
        for row in rows:
            order = await self._broker.get_order_by_client_id(row["client_order_id"])
            if order is None:
                await self._orders.set_status(
                    row["id"], "error", raw={"error": "not found at venue after restart"}
                )
                recovered.append({"order_id": row["id"], "resolved": "never_landed"})
                continue
            await self._orders.set_status(
                row["id"],
                order.status,
                broker_order_id=order.broker_order_id,
                raw=order.raw,
            )
            recovered.append({"order_id": row["id"], "resolved": order.status})
        if recovered:
            await audit(
                self._db,
                actor="executor",
                category="order",
                action="recovered_pending",
                payload={"orders": recovered},
            )
            log.info("pending_orders_recovered", count=len(recovered))
        return recovered

    async def reconcile_positions(self) -> dict[str, Any]:
        """Compare the local ledger against the venue. Drift PAUSES routing, never crashes.

        A mismatch means we do not know the true book, so the kill switch blocks every
        order (including exits) until an operator clears it. The Sleeves must also add
        up to the local positions (ADR 0003); when they do not, no Bot knows what it
        holds, so that is the same Account halt.
        """
        try:
            venue = {p.symbol: p.qty for p in await self._broker.get_positions()}
        except BrokerError as exc:
            log.error("reconcile_failed", error=str(exc))
            return {"reconciled": False, "reason": str(exc)}

        local = {row["symbol"]: float(row["qty"]) for row in await self._positions.all()}
        drift = {
            symbol: {"local": local.get(symbol, 0.0), "venue": venue.get(symbol, 0.0)}
            for symbol in set(local) | set(venue)
            if abs(local.get(symbol, 0.0) - venue.get(symbol, 0.0)) > DRIFT_TOLERANCE
        }
        sleeves = await self._sleeve_totals()
        sleeve_drift = {
            symbol: {"positions": local.get(symbol, 0.0), "sleeves": sleeves.get(symbol, 0.0)}
            for symbol in set(local) | set(sleeves)
            if abs(local.get(symbol, 0.0) - sleeves.get(symbol, 0.0)) > DRIFT_TOLERANCE
        }

        await audit(
            self._db,
            actor="executor",
            category="risk",
            action="reconcile",
            payload={"drift": drift, "sleeve_drift": sleeve_drift, "venue_positions": venue},
        )
        if drift or sleeve_drift:
            await self._breakers.set_drift(True)
            log.error("position_drift_detected", drift=drift, sleeve_drift=sleeve_drift)
        return {"reconciled": True, "drift": drift, "sleeve_drift": sleeve_drift}

    async def _sleeve_totals(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for row in await self._sleeves.all():
            totals[row["symbol"]] = totals.get(row["symbol"], 0.0) + float(row["qty"])
        return totals

    async def _rebalance_sleeves(self, venue: dict[str, Any]) -> dict[str, dict[str, float]]:
        """After adopting the venue, put each symbol's difference into the one Sleeve that
        holds it, or Bot #1's (the whole-account Sleeve) when none or several do."""
        rows = await self._sleeves.all()
        moved: dict[str, dict[str, float]] = {}
        for symbol in {r["symbol"] for r in rows} | set(venue):
            held = [r for r in rows if r["symbol"] == symbol]
            target_qty = float(venue[symbol].qty) if symbol in venue else 0.0
            delta = target_qty - sum(float(r["qty"]) for r in held)
            if abs(delta) <= DRIFT_TOLERANCE:
                continue
            holders = [r for r in held if float(r["qty"]) != 0]
            row = holders[0] if len(holders) == 1 else None
            bot_id = int(row["bot_id"]) if row else UNATTRIBUTED_BOT_ID
            row = row or next((r for r in held if int(r["bot_id"]) == bot_id), None)
            qty = (float(row["qty"]) if row else 0.0) + delta
            entry = row["avg_entry_price"] if row and row["avg_entry_price"] is not None else None
            if entry is None and symbol in venue:
                entry = venue[symbol].avg_entry_price
            await self._sleeves.upsert(
                bot_id=bot_id,
                symbol=symbol,
                qty=qty,
                avg_entry_price=None if entry is None else float(entry),
                realized_pnl=float(row["realized_pnl"]) if row else 0.0,
            )
            moved[symbol] = {"bot_id": bot_id, "delta": delta}
        return moved

    async def adopt_venue_positions(self) -> int:
        """Make the local ledger match the venue, then clear the drift flag.

        The operator's escape hatch after investigating a drift: the venue is the source
        of truth for what we actually hold.
        """
        venue = await self._broker.get_positions()
        for position in venue:
            await self._positions.upsert(
                symbol=position.symbol,
                asset_class=position.asset_class or "crypto",
                qty=position.qty,
                avg_entry_price=position.avg_entry_price,
            )
        held = {p.symbol for p in venue}
        for row in await self._positions.all():
            if row["symbol"] not in held and float(row["qty"]) != 0:
                await self._positions.upsert(
                    symbol=row["symbol"], asset_class=row["asset_class"], qty=0.0
                )
        sleeves = await self._rebalance_sleeves({p.symbol: p for p in venue})
        await self._breakers.set_drift(False)
        await audit(
            self._db,
            actor="operator",
            category="risk",
            action="adopt_venue_positions",
            payload={"positions": {p.symbol: p.qty for p in venue}, "sleeves": sleeves},
        )
        return len(venue)

    # -- flatten -----------------------------------------------------------

    async def flatten_all(self, *, confirm: str) -> dict[str, Any]:
        """Close every position at the venue. Confirm-gated: a typo must not liquidate."""
        if confirm != "FLATTEN":
            return {"flattened": False, "reason": "confirm must be exactly 'FLATTEN'"}
        try:
            orders = await self._broker.close_all_positions()
        except BrokerError as exc:
            log.error("flatten_all_failed", error=str(exc))
            return {"flattened": False, "reason": str(exc)}
        await audit(
            self._db,
            actor="operator",
            category="order",
            action="flatten_all",
            payload={"orders": [o.client_order_id or o.broker_order_id for o in orders]},
        )
        log.warning("flatten_all_submitted", count=len(orders))
        return {"flattened": True, "orders": len(orders)}

    async def run_stream(self, reconnect_delay: float = 5.0) -> None:
        """Consume trade updates forever, reconciling after every (re)connect.

        The venue stream has NO replay — events during a disconnect are lost — so a
        reconcile on connect is the only way the ledger stays true. Disconnects are
        routine: every failure backs off and reconnects; only cancellation ends this.
        (2026-09-11: the first live fill was lost because this raised on first error —
        and was never started at all; LoopRunner now owns it.)
        """
        while True:
            try:
                await self.recover_pending()
                await self.reconcile_positions()
                async for event in self._broker.stream_trade_updates():
                    await self.apply_event(event)
                log.warning("trade_stream_ended", reconnect_in=reconnect_delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the ledger feed must not die
                log.exception("trade_stream_error", error=str(exc), reconnect_in=reconnect_delay)
            await asyncio.sleep(reconnect_delay)
