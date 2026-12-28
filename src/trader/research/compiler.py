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
- **Entries fit the lane** (#187): the decide prompt drops a Macro View entry whole when it
  overruns the lane budget, so the compiler caps the thesis and each section to fit
  together, names the lane's keys (``commodity_etf``, not ``commodities``), sends an
  over-budget digest back once to be fixed, and drops what still does not fit.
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

from trader.core.symbols import AssetClass
from trader.llm.base import LLMError
from trader.loop.sources import MACRO_BUDGET_CHARS
from trader.research.notes import ResearchDesk
from trader.store.audit import audit
from trader.store.db import Database
from trader.store.repos import MacroViewsRepo

log = structlog.get_logger(__name__)

ROLE = "compiler"
DEFAULT_DEBOUNCE_SECONDS = 30.0
# The decide prompt's Macro View lane holds the global thesis plus one section within
# MACRO_BUDGET_CHARS and drops an entry that does not fit whole, so the compiler writes
# entries that always fit together (#187): a thesis cap, and the rest for any one section.
SECTION_KEYS: tuple[str, ...] = tuple(AssetClass)  # the only keys a symbol's lane reads
THESIS_MAX_CHARS = 700
SECTION_MAX_CHARS = (
    MACRO_BUDGET_CHARS
    - THESIS_MAX_CHARS
    - len("Global thesis: ")
    - max(len(f"{key}: ") for key in SECTION_KEYS)
)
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

SYSTEM_PROMPT = f"""You compile an operator's research notes into one Macro View digest \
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
an object keyed by the asset classes the trader trades: `crypto`, `us_equity`, and \
`commodity_etf` (commodity funds such as gold, silver, and oil ETFs). No other key is \
read. Only include sections the notes support.

`global_thesis` is injected into EVERY symbol's context, whatever its asset class — it \
may hold only claims that genuinely apply cross-asset (macro conditions, cross-market \
regime). Evidence about one asset class belongs in that class's section ONLY; if the \
notes cover a single asset class, leave `global_thesis` as an empty string.

Length is a hard budget, citations included: `global_thesis` at most \
{THESIS_MAX_CHARS:,} characters, each section at most {SECTION_MAX_CHARS:,} characters. \
Every $ amount gets " (example-not-current)" appended after you reply, and that counts \
too. An entry over budget is dropped whole, so lead with what matters most, keep both \
sides of a dispute, and leave out the rest."""


class CompiledOutput(BaseModel):
    """The compiler role's contract; its JSON schema constrains the model."""

    global_thesis: str
    sections: dict[str, str] = {}


COMPILE_SCHEMA: dict[str, Any] = CompiledOutput.model_json_schema()
# On the wire the sections object names the lane keys and admits no other, so a
# constrained decoder cannot file commodities under a key no symbol reads. Validation
# stays lenient (an unknown key is sent back, then dropped) for unconstrained providers.
COMPILE_SCHEMA["properties"]["sections"] = {
    "title": "Sections",
    "type": "object",
    "properties": {key: {"type": "string"} for key in SECTION_KEYS},
    "additionalProperties": False,
}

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


def _budget_problems(thesis: str, sections: dict[str, str]) -> list[str]:
    """What keeps a cleaned digest out of the lane, one line per entry, for the model."""
    problems = []
    if len(thesis) > THESIS_MAX_CHARS:
        problems.append(
            f"- `global_thesis` is {len(thesis):,} characters; the limit is {THESIS_MAX_CHARS:,}."
        )
    for key, text in sections.items():
        if key not in SECTION_KEYS:
            problems.append(
                f"- `{key}` is not a section the trader reads. Use "
                + ", ".join(f"`{k}`" for k in SECTION_KEYS)
                + ", or `global_thesis` for what is genuinely cross-asset."
            )
        elif len(text) > SECTION_MAX_CHARS:
            problems.append(
                f"- `{key}` is {len(text):,} characters; the limit is {SECTION_MAX_CHARS:,}."
            )
    return problems


def _fix_request(problems: list[str]) -> str:
    return (
        "Your digest cannot be stored as written:\n"
        + "\n".join(problems)
        + "\nLengths are measured after each $ amount is stamped, citations included. Reply"
        " with the whole corrected JSON: shorten by keeping what matters most, keep every"
        " citation rule and both sides of any dispute."
    )


def _within_budget(thesis: str, sections: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Final enforcement: an entry the lane could not show drops whole, never cut."""
    if len(thesis) > THESIS_MAX_CHARS:
        log.warning("macro_view_thesis_dropped", chars=len(thesis), reason="over budget")
        thesis = ""
    kept: dict[str, str] = {}
    for key, text in sections.items():
        if key not in SECTION_KEYS:
            log.warning("macro_view_section_dropped", asset_class=key, reason="not a lane key")
        elif len(text) > SECTION_MAX_CHARS:
            log.warning(
                "macro_view_section_dropped", asset_class=key, chars=len(text), reason="over budget"
            )
        else:
            kept[key] = text
    return thesis, kept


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
        thesis, sections = self._cleaned(self._parse(completion.text), note_ids, poly_ids)
        cost_usd = completion.cost_usd

        problems = _budget_problems(thesis, sections)
        if problems:
            # One round trip to fix it: the model rewrites its own digest to fit, which
            # beats cutting its text. Whatever still breaks the budget drops whole below.
            retry = [
                *messages,
                {"role": "assistant", "content": completion.text},
                {"role": "user", "content": _fix_request(problems)},
            ]
            try:
                fixed = await self._llm.complete(
                    ROLE, retry, schema=COMPILE_SCHEMA, max_tokens=COMPILE_MAX_TOKENS
                )
                cost_usd += fixed.cost_usd
                thesis, sections = self._cleaned(self._parse(fixed.text), note_ids, poly_ids)
                completion = fixed
            except LLMError as exc:  # keep the first digest, within budget
                log.warning("macro_view_fix_failed", error=str(exc))
        thesis, sections = _within_budget(thesis, sections)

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
                "cost_usd": cost_usd,
                **({"polymarket_id": odds["id"]} if odds is not None else {}),
            },
        )
        row = await self._views.get(version)
        assert row is not None
        if self._on_compiled is not None:
            await self._on_compiled()
        return row

    @staticmethod
    def _parse(text: str) -> CompiledOutput:
        try:
            return CompiledOutput.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise LLMError(f"compiler output failed validation: {exc}") from exc

    @staticmethod
    def _cleaned(
        output: CompiledOutput, note_ids: set[int], poly_ids: set[int]
    ) -> tuple[str, dict[str, str]]:
        """The anti-slop rules: uncited sections drop whole, $-amounts are stamped."""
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
        return thesis, sections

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
