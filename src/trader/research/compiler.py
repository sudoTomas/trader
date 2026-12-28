"""Macro View compiler — notes in, one versioned advisory digest out.

A Grok ``compiler`` role (Nemotron backstop via the LLM registry chain) recompiles the
Macro View whenever notes change, debounced. The anti-slop rules from the ai-quoting
audit are enforced here, not just prompted:

- **Citations or it didn't happen**: a section whose text cites no included note id is
  dropped before storage (the model invented it, or laundered a stale claim).
- **Contradictions survive**: disputed notes are labeled and included; the prompt forbids
  resolving them, and the compiler never filters a note for disagreeing.
- **Price levels freeze**: every ``$`` price level in compiled text is stamped
  ``(example-not-current)`` — the pattern is the knowledge, the number is history. An
  amount in millions or more is a flow or an aggregate (ETF inflow, AUM, market cap), a
  dated fact rather than a level, and stays unstamped so it reads as evidence (#186).
- **Staleness is upstream**: the desk's default listing already excludes stale/retired
  notes, so the compiler cannot see them.
- **Polymarket odds** (#142), behind ``TRADER_POLYMARKET_IN_MACRO_VIEW``: the latest
  ``polymarket`` row joins the inputs, citable as ``[poly:<id>]`` like a note.

The view is advisory by construction: RiskGuard has no parameter that could carry it
(asserted by test), and the decide prompt receives only a budgeted slice in its own lane
(see docs/lessons.md#macro-view-advisory-firewall).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError

from trader.llm.base import LLMError
from trader.research.notes import ResearchDesk
from trader.store.audit import audit
from trader.store.db import Database
from trader.store.repos import MacroViewsRepo

log = structlog.get_logger(__name__)

ROLE = "compiler"
DEFAULT_DEBOUNCE_SECONDS = 30.0
# The digest is a thesis plus a section per asset class: the 1024-token default cut it
# mid-JSON once the notes grew, and a truncated digest fails validation.
COMPILE_MAX_TOKENS = 8192

CITATION = re.compile(r"\[note:(\d+)\]")
POLY_CITATION = re.compile(r"\[poly:(\d+)\]")
# $-amounts not already stamped: "$2,400", "$2,400.50", "$ 105", "$26.6M", "$1.2 trillion".
# A magnitude unit stays with its number, so the stamp lands after it. The amount is an
# atomic group: without it a stamped "$105 (example-not-current)" backtracks to "$10".
PRICE_LEVEL = re.compile(
    r"((?>\$\s?\d[\d,]*(?:\.\d+)?"
    r"(?:\s?(?:thousand|million|billion|trillion)\b|(?:bn|mn|[KkMmBbTt])(?![A-Za-z]))?))"
    r"(?!\s*\(example-not-current\))"
)
# A unit of a million or more marks a flow or an aggregate, never a price level: no
# asset in the book trades in millions a unit. "K"/"thousand" stays a level ("$100K").
AGGREGATE_UNIT = re.compile(r"(?:million|billion|trillion|bn|mn|[MmBbTt])$")

SYSTEM_PROMPT = """You compile an operator's research notes into one Macro View digest \
for an automated trading system.

Rules — violations get your output discarded:
- Every claim MUST cite the note ids it comes from, inline, as [note:<id>].
- Notes marked `disputed` contradict other notes. Present BOTH sides, each cited. \
NEVER resolve, average, or pick a winner — the dispute itself is the information.
- Weigh recency by when the research was AUTHORED (each note's `authored` date), not \
when it was submitted: newer information speaks louder on the same subject, and an old \
article captured yesterday is still old information.
- Price levels in notes are historical examples. State the PATTERN they evidence, \
not the number as a live level.
- Write only what the notes support. No outside knowledge, no filler.

Reply with JSON matching the provided schema: a `global_thesis` string and `sections`, \
an object mapping asset-class keys (e.g. "crypto", "us_equity") to digest strings. Only \
include sections the notes support.

`global_thesis` is injected into EVERY symbol's context, whatever its asset class — it \
may hold only claims that genuinely apply cross-asset (macro conditions, cross-market \
regime). Evidence about one asset class belongs in that class's section ONLY; if the \
notes cover a single asset class, leave `global_thesis` as an empty string."""


class CompiledOutput(BaseModel):
    """The compiler role's contract; its JSON schema constrains the model."""

    global_thesis: str
    sections: dict[str, str] = {}


COMPILE_SCHEMA: dict[str, Any] = CompiledOutput.model_json_schema()

# Appended only when odds are among the inputs, so a dark gate leaves the prompt unchanged.
POLY_RULE = """

The inputs also carry a Polymarket block: crowd-priced odds on macro events. Cite it as \
[poly:<id>], state the odds as odds (not as a forecast), and never let it outweigh a note."""


def _freeze(match: re.Match[str]) -> str:
    amount = match.group(1)
    if AGGREGATE_UNIT.search(amount):
        return amount
    return f"{amount} (example-not-current)"


def freeze_price_levels(text: str) -> str:
    """Stamp every $ price level as example-not-current (idempotent). Flows and other
    aggregates in millions or more stay as written: they are dated facts, not levels."""
    return PRICE_LEVEL.sub(_freeze, text)


class MacroViewCompiler:
    """Compile-on-change with a trailing debounce, plus an explicit ``compile_now``."""

    def __init__(
        self,
        db: Database,
        llm: Any,  # LLMRegistry-shaped: .complete(role, messages, schema=..., ...)
        *,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        on_compiled: Any | None = None,  # async () -> None; e.g. the markdown mirror
        polymarket: bool = False,  # TRADER_POLYMARKET_IN_MACRO_VIEW: odds join the inputs
    ) -> None:
        self._db = db
        self._llm = llm
        self._views = MacroViewsRepo(db)
        self._debounce = debounce_seconds
        self._on_compiled = on_compiled
        self._polymarket = polymarket
        self._dirty = False
        self._task: asyncio.Task | None = None

    # -- change notification ------------------------------------------------

    def mark_dirty(self) -> None:
        """Called after any note change. Coalesces bursts into one recompile."""
        self._dirty = True
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._debounced(), name="macro-view-compile")

    async def _debounced(self) -> None:
        # Trailing edge: recompile only after a full quiet window.
        while self._dirty:
            self._dirty = False
            await asyncio.sleep(self._debounce)
        try:
            await self.compile_now()
        except Exception:  # noqa: BLE001 - a failed compile keeps the previous view
            log.exception("macro_view_compile_failed")

    # -- compilation --------------------------------------------------------

    async def compile_now(self) -> dict[str, Any] | None:
        """One compile pass. Returns the stored view row, or None with nothing to compile."""
        notes = await ResearchDesk(self._db).list()
        if not notes:
            log.info("macro_view_compile_skipped", reason="no live notes")
            return None

        note_ids = {n["id"] for n in notes}
        odds = await self._odds() if self._polymarket else None
        poly_ids = {odds["id"]} if odds is not None else set()
        system, prompt = SYSTEM_PROMPT, self._notes_prompt(notes)
        if odds is not None:
            system += POLY_RULE
            prompt += "\n\n" + self._odds_block(odds)
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        completion = await self._llm.complete(
            ROLE, messages, schema=COMPILE_SCHEMA, max_tokens=COMPILE_MAX_TOKENS
        )
        try:
            output = CompiledOutput.model_validate(json.loads(completion.text))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise LLMError(f"compiler output failed validation: {exc}") from exc

        thesis = freeze_price_levels(output.global_thesis.strip())
        sections: dict[str, str] = {}
        for asset_class, text in output.sections.items():
            cited = {int(m) for m in CITATION.findall(text)}
            cited_poly = {int(m) for m in POLY_CITATION.findall(text)}
            if not (cited or cited_poly) or not cited <= note_ids or not cited_poly <= poly_ids:
                # Uncited or ghost-cited: the notes don't back it. Drop whole.
                log.warning(
                    "macro_view_section_dropped",
                    asset_class=asset_class,
                    cited=sorted(cited),
                    reason="no valid note citations",
                )
                continue
            sections[asset_class] = freeze_price_levels(text.strip())

        compiled_by = f"{completion.provider}:{completion.model}"
        version = await self._views.add(
            compiled_by=compiled_by,
            global_thesis=thesis,
            sections=sections,
            note_ids=sorted(note_ids),
        )
        await audit(
            self._db,
            actor="compiler",
            category="research",
            action="compile_view",
            subject=f"macro_view:{version}",
            payload={
                "compiled_by": compiled_by,
                "note_ids": sorted(note_ids),
                "sections": sorted(sections),
                "cost_usd": completion.cost_usd,
                **({"polymarket_id": odds["id"]} if odds is not None else {}),
            },
        )
        row = await self._views.get(version)
        assert row is not None
        if self._on_compiled is not None:
            await self._on_compiled()
        return row

    async def _odds(self) -> dict[str, Any] | None:
        from trader.store.repos import VendorReadsRepo

        return await VendorReadsRepo(self._db).latest("polymarket", None)

    @staticmethod
    def _odds_block(row: dict[str, Any]) -> str:
        from trader.loop.vendor_sources import render_polymarket

        lines = "\n".join(render_polymarket(row["payload"]))
        return f"--- poly:{row['id']} | Polymarket odds | fetched {row['ts'].isoformat()}\n{lines}"

    @staticmethod
    def _notes_prompt(notes: list[dict[str, Any]]) -> str:
        blocks = [f"Operator research notes ({len(notes)}), newest first:"]
        for n in notes:
            scope = ", ".join([*n["asset_classes"], *n["symbols"]]) or "general"
            authored = (n["authored_at"] or n["created_at"]).date().isoformat()
            blocks.append(
                f"--- note:{n['id']} | status: {n['status']} | authored: {authored}"
                f" | submitted: {n['created_at'].date().isoformat()}"
                f" | scope: {scope} | {n['title']}\n{n['body']}"
            )
        return "\n\n".join(blocks)
