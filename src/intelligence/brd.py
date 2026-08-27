"""Post-session BRD generation in a BABOK-aligned structure (STORY-008).

Two things are deliberately separated here:

- The LLM writes only the narrative sections (need, scope, process prose,
  risks, glossary...). Everything structural — the requirement tables, the
  decisions log, the traceability matrix, every [mm:ss] evidence reference —
  is assembled from the stored SessionState, so a requirement can never go
  missing because a provider was terse or failed outright.

- The document is built once as an ordered list of :class:`Section` blocks and
  then rendered. Markdown and DOCX therefore always agree on structure,
  numbering, and content; a renderer only decides how a block looks.

Two variants are produced from the same narrative:

- ``summary``   — what a sponsor reads: outcome, scope, the shape of the
                  change, key requirements, and what is still open.
- ``detailed``  — the working document: the full BABOK section set with
                  requirement tables and traceability, held to a medium depth
                  so a one-hour workshop does not become a fifty-page report.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.intelligence import prompts
from src.intelligence.providers import LlmProvider, ProviderError
from src.intelligence.state import (
    DIAGRAM_PHASES,
    REQUIREMENT_CATEGORIES,
    Utterance,
    mmss,
)
from src.sessions.store import SessionStore

NARRATIVE_CACHE = "brd_narrative.json"
DEFAULT_CATEGORY = "functional"
# Every requirement category must be claimed by exactly one detailed-BRD
# section, or a requirement could be silently dropped from the document.
CATEGORY_SECTIONS: tuple[tuple[str, ...], ...] = (
    ("business",), ("stakeholder",), ("functional", "integration"),
    ("business_rule",), ("data",), ("nfr",), ("transition",),
)
assert {c for group in CATEGORY_SECTIONS for c in group} == REQUIREMENT_CATEGORIES
assert sum(len(group) for group in CATEGORY_SECTIONS) == len(REQUIREMENT_CATEGORIES)
assert DEFAULT_CATEGORY in REQUIREMENT_CATEGORIES
VARIANTS = ("summary", "detailed")
DEFAULT_VARIANT = "detailed"

# Prose budgets applied at render time. The prompt asks for short sections;
# these caps mean an over-eager provider still cannot produce the fifty-page
# document this feature exists to prevent.
PROSE_LIMIT = {"summary": 900, "detailed": 2400}
LIST_LIMIT = {"summary": 6, "detailed": 14}
REQUIREMENT_LIMIT = {"summary": 15, "detailed": 400}


@dataclass
class Section:
    """One numbered document section and the blocks that make up its body."""

    heading: str
    level: int = 1
    blocks: list[dict[str, Any]] = field(default_factory=list)


def paragraph(text: str) -> dict[str, Any]:
    return {"type": "paragraph", "text": text}


def note(text: str) -> dict[str, Any]:
    """A muted placeholder line: rendered italic, never mistaken for content."""
    return {"type": "note", "text": text}


def bullets(items: list[str], numbered: bool = False) -> dict[str, Any]:
    return {"type": "numbered" if numbered else "bullets", "items": items}


def table(columns: list[str], rows: list[list[str]],
          widths: list[int] | None = None) -> dict[str, Any]:
    return {"type": "table", "columns": columns, "rows": rows, "widths": widths}


def diagram_block(diagram: dict[str, Any], caption: str) -> dict[str, Any]:
    return {
        "type": "diagram",
        "id": str(diagram.get("id", "")),
        "title": str(diagram.get("title", "Process model")),
        "mermaid": str(diagram.get("mermaid", "")),
        "lanes": [str(lane) for lane in diagram.get("lanes", []) if str(lane).strip()],
        "caption": caption,
    }


# -- narrative ---------------------------------------------------------------


def generate_narrative(session_id: str, store: SessionStore, provider: LlmProvider,
                       *, regenerate: bool = False) -> dict[str, Any]:
    """The LLM narrative for a session, cached so variants stay consistent.

    Both BRD variants are two views of one analysis. Caching means switching
    between them is instant, costs nothing, and never shows the reader two
    different accounts of the same meeting.
    """
    if not regenerate:
        cached = store.read_session_json(session_id, NARRATIVE_CACHE)
        if cached is not None:
            return cached

    session = store.load_session(session_id)
    system, user = prompts.build_brd_prompt(
        session["state"], session["utterances"],
        settings=session.get("settings"),
        context_documents=session.get("context"),
    )
    try:
        narrative = provider.complete_json(
            system, user, prompts.BRD_SCHEMA_HINT, max_tokens=8192)
    except ProviderError:
        return {}  # degrade to a state-only BRD rather than failing the export
    if not isinstance(narrative, dict):
        return {}
    try:
        store.write_session_json(session_id, NARRATIVE_CACHE, narrative)
    except (OSError, TypeError, ValueError):
        pass  # the document is still returned; only the cache was lost
    return narrative


# -- document model ------------------------------------------------------------


def build_brd(session: dict[str, Any], narrative: dict[str, Any],
              *, variant: str = DEFAULT_VARIANT,
              delivery_package: dict[str, Any] | None = None) -> tuple[str, list[Section]]:
    """Assemble (title, sections) for one BRD variant."""
    variant = variant if variant in VARIANTS else DEFAULT_VARIANT
    narrative = narrative if isinstance(narrative, dict) else {}
    state = session.get("state", {}) or {}
    utterances: list[Utterance] = session.get("utterances", []) or []
    times = {u.id: u.t0 for u in utterances}
    settings = session.get("settings") or {}

    title = (_text(narrative.get("title")) or _text(state.get("title"))
             or _text(session.get("meta", {}).get("title"))
             or "Business Requirements Document")
    if variant == "summary":
        title = f"{title} — Executive Summary"

    builder = _Builder(state, narrative, times, variant, settings, delivery_package)
    sections = builder.summary_sections() if variant == "summary" else builder.detailed_sections()
    return title, sections


class _Builder:
    def __init__(self, state: dict[str, Any], narrative: dict[str, Any],
                 times: dict[int, float], variant: str, settings: dict[str, Any],
                 delivery_package: dict[str, Any] | None) -> None:
        self.state = state
        self.narrative = narrative
        self.times = times
        self.variant = variant
        self.settings = settings
        self.package = delivery_package if isinstance(delivery_package, dict) else {}

    # -- shared source data --------------------------------------------------

    def requirements(self, *categories: str) -> list[dict[str, Any]]:
        """Requirements in the given categories, or all of them when none given.

        The detailed BRD partitions requirements across category sections, so a
        requirement with a missing or unrecognised category — every requirement
        captured before categories existed — must still land somewhere.
        DEFAULT_CATEGORY is that home, and CATEGORY_SECTIONS asserts the
        partition stays exhaustive.
        """
        items = [r for r in self.state.get("requirements", []) if isinstance(r, dict)]
        if not categories:
            return items
        return [r for r in items if _category(r) in categories]

    def diagrams(self, phase: str) -> list[dict[str, Any]]:
        """Diagrams for one phase. Anything unphased counts as "other", so a
        session captured before phases existed still shows its process maps."""
        return [d for d in self.state.get("diagrams", [])
                if isinstance(d, dict)
                and (d.get("phase") if d.get("phase") in DIAGRAM_PHASES else "other") == phase]

    def open_questions(self) -> list[dict[str, Any]]:
        return [q for q in self.state.get("open_questions", [])
                if isinstance(q, dict) and q.get("status") in {"suggested", "asked"}]

    def prose(self, key: str, fallback: str) -> dict[str, Any]:
        value = _text(self.narrative.get(key))
        if not value:
            return note(fallback)
        return paragraph(_truncate(value, PROSE_LIMIT[self.variant]))

    def listing(self, key: str, fallback: str,
                numbered: bool = False) -> dict[str, Any]:
        items = _strings(self.narrative.get(key), LIST_LIMIT[self.variant])
        return bullets(items, numbered) if items else note(fallback)

    def evidence(self, item: dict[str, Any]) -> str:
        refs = [f"[{mmss(self.times[uid])}]"
                for uid in item.get("evidence_utterances", []) if uid in self.times]
        if refs:
            return " ".join(refs)
        return "Briefing document" if item.get("source") == "context" else "—"

    def requirement_rows(self, items: list[dict[str, Any]]) -> list[list[str]]:
        return [[
            str(r.get("id", "")),
            _text(r.get("text")),
            _text(r.get("status")),
            self.evidence(r),
        ] for r in items[:REQUIREMENT_LIMIT[self.variant]]]

    def requirement_table(self, items: list[dict[str, Any]], empty: str) -> dict[str, Any]:
        rows = self.requirement_rows(items)
        if not rows:
            return note(empty)
        return table(["ID", "Requirement", "Status", "Evidence"], rows,
                     [700, 5740, 1120, 1800])

    def process_blocks(self, phase: str, empty: str) -> list[dict[str, Any]]:
        drawn = self.diagrams(phase)
        if not drawn:
            return [note(empty)]
        return [diagram_block(d, self.evidence(d)) for d in drawn]

    def decision_rows(self) -> list[list[str]]:
        return [[str(d.get("id", "")), _text(d.get("text")), self.evidence(d)]
                for d in self.state.get("decisions", []) if isinstance(d, dict)]

    def open_item_rows(self) -> list[list[str]]:
        rows: list[list[str]] = []
        for question in self.open_questions():
            linked = str(question.get("requirement_id") or "—")
            rows.append([
                str(question.get("id", "")), "Question",
                _text(question.get("category")), _text(question.get("text")), linked,
            ])
        for gap in self.state.get("gaps", []):
            if not isinstance(gap, dict):
                continue
            label = "Conflict" if gap.get("category") == "conflict" else "Gap"
            rows.append([
                str(gap.get("id", "")), label, _text(gap.get("category")),
                _text(gap.get("text")), self.evidence(gap),
            ])
        return rows

    # -- variants --------------------------------------------------------------

    def summary_sections(self) -> list[Section]:
        """The sponsor's read: outcome, boundary, change, and what is open."""
        sections: list[Section] = []

        sections.append(Section("Executive Summary", 1, [self._executive_block()]))
        sections.append(Section("Business Need", 1, [
            self.prose("business_need", "The business need was not captured in narrative form."),
        ]))
        sections.append(Section("Objectives", 1, [self._objectives_block()]))
        sections.append(Section("Scope", 1, self._scope_blocks()))

        change = Section("From Current State to Future State", 1, [
            self.prose("current_state", "The current process was not described."),
        ])
        change.blocks += self.process_blocks("as_is", "No current-state process map was captured.")
        change.blocks.append(
            self.prose("future_state", "The future process was not described."))
        change.blocks += self.process_blocks("to_be", "No future-state process map was captured.")
        unphased = self.diagrams("other")
        if unphased:
            change.blocks += [diagram_block(d, self.evidence(d)) for d in unphased]
        sections.append(change)

        confirmed = [r for r in self.requirements() if r.get("status") == "confirmed"]
        highlighted = confirmed or self.requirements()
        requirements = Section("Key Requirements", 1, [])
        if len(highlighted) > REQUIREMENT_LIMIT["summary"]:
            requirements.blocks.append(note(
                f"{len(highlighted)} requirements were captured; the "
                f"{REQUIREMENT_LIMIT['summary']} below are the settled ones. The "
                "detailed BRD carries the full set with evidence."))
        requirements.blocks.append(
            self.requirement_table(highlighted, "No requirements were captured."))
        sections.append(requirements)

        decisions = self.decision_rows()
        sections.append(Section("Decisions Taken", 1, [
            table(["ID", "Decision", "Evidence"], decisions, [700, 6860, 1800])
            if decisions else note("No decisions were recorded."),
        ]))

        open_rows = self.open_item_rows()
        sections.append(Section("Open Items", 1, [
            table(["ID", "Type", "Category", "Detail", "Link / evidence"],
                  open_rows, [650, 1000, 1200, 4710, 1800])
            if open_rows else paragraph("No open questions or gaps remain."),
        ]))
        sections.append(Section("Next Steps", 1, [
            self.listing("next_steps", "No follow-up actions were agreed.", numbered=True),
        ]))
        return sections

    def detailed_sections(self) -> list[Section]:
        sections: list[Section] = []

        sections.append(Section("Executive Summary", 1, [self._executive_block()]))

        need = Section("Business Need and Objectives", 1, [
            self.prose("business_need", "The business need was not captured in narrative form."),
        ])
        need.blocks.append(self._objectives_block())
        sections.append(need)

        sections.append(Section("Scope", 1, self._scope_blocks()))

        sections.append(Section("Stakeholder Analysis", 1, [self._stakeholder_block()]))

        current = Section("Current State (As-Is)", 1, [
            self.prose("current_state", "The current process was not described."),
        ])
        pain = _strings(self.narrative.get("current_state_pain"), LIST_LIMIT["detailed"])
        if pain:
            current.blocks += [paragraph("**Pain points in the current process**"), bullets(pain)]
        current.blocks += self.process_blocks("as_is", "No current-state process map was captured.")
        sections.append(current)

        future = Section("Future State (To-Be)", 1, [
            self.prose("future_state", "The future process was not described."),
        ])
        future.blocks += self.process_blocks("to_be", "No future-state process map was captured.")
        other = self.diagrams("other")
        if other:
            future.blocks.append(paragraph("**Other process models captured**"))
            future.blocks += [diagram_block(d, self.evidence(d)) for d in other]
        sections.append(future)

        sections.append(Section("Gap Analysis and Transition Requirements", 1,
                                self._gap_analysis_blocks()))

        sections.append(Section("Business Requirements", 1, [
            self.requirement_table(
                self.requirements("business"),
                "No enterprise-level business requirements were separated out."),
        ]))
        sections.append(Section("Stakeholder Requirements", 1, [
            self.requirement_table(
                self.requirements("stakeholder"),
                "No stakeholder-level requirements were separated out."),
        ]))
        sections.append(Section("Functional Requirements", 1, [
            self.requirement_table(
                self.requirements("functional", "integration"),
                "No functional requirements were captured."),
        ]))

        sections.append(Section("Business Rules", 1, [
            self._rules_block("business_rule", "business_rules",
                              "No business rules were stated."),
        ]))
        sections.append(Section("Data Requirements", 1, [
            self._rules_block("data", "data_requirements",
                              "No data requirements were stated."),
        ]))
        sections.append(Section("Non-Functional Requirements", 1,
                                self._nfr_blocks()))

        acd = Section("Assumptions, Constraints and Dependencies", 1, [])
        for label, key, empty in (
            ("Assumptions", "assumptions", "No assumptions were recorded."),
            ("Constraints", "constraints", "No constraints were recorded."),
            ("Dependencies", "dependencies", "No dependencies were recorded."),
        ):
            acd.blocks.append(Section(label, 2, [self.listing(key, empty)]))
        sections.append(acd)

        sections.append(Section("Risks and Issues", 1, [self._risk_block()]))

        decisions = self.decision_rows()
        sections.append(Section("Decisions Log", 1, [
            table(["ID", "Decision", "Evidence"], decisions, [700, 6860, 1800])
            if decisions else note("No decisions were recorded."),
        ]))

        open_rows = self.open_item_rows()
        sections.append(Section("Open Questions and Gaps", 1, [
            table(["ID", "Type", "Category", "Detail", "Link / evidence"],
                  open_rows, [650, 1000, 1200, 4710, 1800])
            if open_rows else paragraph("No open questions or gaps remain."),
        ]))

        sections.append(Section("Requirements Traceability Matrix", 1,
                                [self._traceability_block()]))

        metrics = [m for m in self.state.get("metrics", []) if isinstance(m, dict)]
        if metrics:
            sections.append(Section("Appendix A — Quantitative Findings", 1, [
                table(["ID", "Measure", "Values", "Evidence"], [[
                    str(m.get("id", "")), _text(m.get("title")),
                    ", ".join(f"{label}: {value}" for label, value
                              in zip(m.get("labels", []), m.get("values", []))),
                    self.evidence(m),
                ] for m in metrics], [700, 3000, 3840, 1800]),
            ]))

        glossary = [g for g in self.narrative.get("glossary", [])
                    if isinstance(g, dict) and _text(g.get("term"))]
        if glossary:
            sections.append(Section("Appendix B — Glossary", 1, [
                table(["Term", "Definition"], [
                    [_text(g.get("term")), _text(g.get("definition"))]
                    for g in glossary[:40]
                ], [2200, 7160]),
            ]))

        sections.append(Section("Next Steps", 1, [
            self.listing("next_steps", "No follow-up actions were agreed.", numbered=True),
        ]))
        return sections

    # -- block builders --------------------------------------------------------

    def _executive_block(self) -> dict[str, Any]:
        """The narrative summary, falling back to the canvas summary bullets."""
        for source in (self.narrative.get("executive_summary"), self.state.get("summary")):
            items = _strings(source, LIST_LIMIT[self.variant])
            if items:
                return bullets(items)
        return note("No executive summary was captured.")

    def _scope_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for label, key in (("In scope", "scope_in"), ("Out of scope", "scope_out")):
            items = _strings(self.narrative.get(key), LIST_LIMIT[self.variant])
            if items:
                blocks += [paragraph(f"**{label}**"), bullets(items)]
        return blocks or [note("The scope boundary was not drawn explicitly.")]

    def _objectives_block(self) -> dict[str, Any]:
        rows = [[_text(o.get("objective")), _text(o.get("measure")) or "Not stated"]
                for o in self.narrative.get("objectives", [])
                if isinstance(o, dict) and _text(o.get("objective"))]
        if not rows:
            return note("No measurable objectives were stated.")
        return table(["Objective", "How success is measured"],
                     rows[:LIST_LIMIT[self.variant]], [5200, 4160])

    def _stakeholder_block(self) -> dict[str, Any]:
        rows: list[list[str]] = []
        for item in self.narrative.get("stakeholders", []):
            if isinstance(item, dict) and _text(item.get("name")):
                rows.append([
                    _text(item.get("name")), _text(item.get("role")),
                    _text(item.get("interest")),
                    _text(item.get("involvement")) or "Not stated",
                ])
            elif isinstance(item, str) and item.strip():
                rows.append([item.strip(), "", "", "Not stated"])
        if not rows:
            return note("Stakeholders were not explicitly identified.")
        return table(["Stakeholder", "Role", "Interest / need", "Involvement"],
                     rows, [2000, 2200, 3560, 1600])

    def _gap_analysis_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        rows = [[_text(g.get("area")), _text(g.get("current")),
                 _text(g.get("future")), _text(g.get("change"))]
                for g in self.narrative.get("gap_analysis", [])
                if isinstance(g, dict) and _text(g.get("area"))]
        if rows:
            blocks.append(table(["Area", "Current state", "Future state", "Change required"],
                                rows, [1800, 2520, 2520, 2520]))
        else:
            blocks.append(note("No explicit current-to-future gap analysis was captured."))
        transition = self.requirements("transition")
        if transition:
            blocks.append(paragraph("**Transition requirements**"))
            blocks.append(self.requirement_table(transition, ""))
        platform_gaps = [g for g in self.state.get("gaps", [])
                         if isinstance(g, dict) and g.get("category") == "platform"]
        if platform_gaps:
            platform = _text(self.settings.get("platform")) or "the target platform"
            blocks.append(paragraph(
                f"**Platform fit — {platform}**\n\nThe following requirements were "
                f"flagged during the session as sitting outside what {platform} "
                "readily supports. Each needs a feasibility decision before build."))
            blocks.append(table(["ID", "Platform-fit concern", "Evidence"], [
                [str(g.get("id", "")), _text(g.get("text")), self.evidence(g)]
                for g in platform_gaps
            ], [700, 6860, 1800]))
        return blocks

    def _rules_block(self, category: str, narrative_key: str,
                     empty: str) -> dict[str, Any]:
        """Prefer captured requirements of this category, fall back to narrative."""
        captured = self.requirements(category)
        if captured:
            return self.requirement_table(captured, empty)
        items = _strings(self.narrative.get(narrative_key), LIST_LIMIT[self.variant])
        return bullets(items) if items else note(empty)

    def _nfr_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        captured = self.requirements("nfr")
        stated = _strings(self.narrative.get("non_functional"), LIST_LIMIT[self.variant])
        if captured:
            blocks.append(self.requirement_table(captured, ""))
        elif stated:
            blocks.append(bullets(stated))
        nfr_gaps = [g for g in self.state.get("gaps", [])
                    if isinstance(g, dict) and g.get("category") == "nfr"]
        if nfr_gaps:
            blocks.append(paragraph("**Non-functional areas still undefined**"))
            blocks.append(bullets([
                f"{g.get('id', '')}: {_text(g.get('text'))}" for g in nfr_gaps
            ]))
        if not blocks:
            blocks.append(note("No non-functional requirements were explicitly captured."))
        return blocks

    def _risk_block(self) -> dict[str, Any]:
        rows = [[_text(r.get("risk")), _text(r.get("impact")) or "Not rated",
                 _text(r.get("mitigation")) or "Not agreed"]
                for r in self.narrative.get("risks", [])
                if isinstance(r, dict) and _text(r.get("risk"))]
        for gap in self.state.get("gaps", []):
            if isinstance(gap, dict) and gap.get("category") == "risk":
                rows.append([_text(gap.get("text")), "Not rated", "Not agreed"])
        if not rows:
            return note("No risks were raised during the session.")
        return table(["Risk", "Impact", "Mitigation"], rows[:LIST_LIMIT[self.variant]],
                     [5200, 1200, 2960])

    def _traceability_block(self) -> dict[str, Any]:
        """Requirement -> open questions -> backlog, in one auditable table."""
        stories = [s for s in self.package.get("stories", []) if isinstance(s, dict)]
        epics = {e.get("id"): e for e in self.package.get("epics", [])
                 if isinstance(e, dict)}
        rows: list[list[str]] = []
        for requirement in self.requirements():
            requirement_id = str(requirement.get("id", ""))
            linked_stories = [s for s in stories
                              if requirement_id in (s.get("requirement_ids") or [])]
            linked_epics = {str(epics.get(s.get("epic_id"), {}).get("id", ""))
                            for s in linked_stories}
            questions = [str(q.get("id", "")) for q in self.state.get("open_questions", [])
                         if isinstance(q, dict)
                         and q.get("requirement_id") == requirement_id
                         and q.get("status") in {"suggested", "asked"}]
            rows.append([
                requirement_id,
                _category(requirement),
                ", ".join(sorted(i for i in linked_epics if i)) or "—",
                ", ".join(str(s.get("id", "")) for s in linked_stories) or "—",
                ", ".join(questions) or "—",
                self.evidence(requirement),
            ])
        if not rows:
            return note("No requirements were captured, so there is nothing to trace.")
        return table(
            ["Requirement", "Type", "Epic", "Stories", "Open questions", "Evidence"],
            rows, [1300, 1400, 1100, 2160, 1600, 1800])


# -- markdown rendering ---------------------------------------------------------


def render_markdown(title: str, sections: list[Section],
                    header_lines: list[str] | None = None) -> str:
    lines: list[str] = [f"# {title}", ""]
    for line in header_lines or []:
        lines += [f"> {line}", ""]
    for index, section in enumerate(sections, 1):
        lines += [f"## {index}. {section.heading}", ""]
        lines += _render_blocks(section.blocks, f"{index}.")
    return "\n".join(lines).rstrip() + "\n"


def _render_blocks(blocks: list[Any], prefix: str) -> list[str]:
    lines: list[str] = []
    sub = 0
    for block in blocks:
        if isinstance(block, Section):
            sub += 1
            lines += [f"### {prefix}{sub} {block.heading}", ""]
            lines += _render_blocks(block.blocks, f"{prefix}{sub}.")
            continue
        kind = block.get("type")
        if kind == "paragraph":
            lines += [block["text"], ""]
        elif kind == "note":
            lines += [f"_{block['text']}_", ""]
        elif kind == "bullets":
            lines += [f"- {item}" for item in block["items"]] + [""]
        elif kind == "numbered":
            lines += [f"{n}. {item}" for n, item in enumerate(block["items"], 1)] + [""]
        elif kind == "table":
            lines += _render_table(block) + [""]
        elif kind == "diagram":
            heading = f"**{block['title']}**"
            if block.get("lanes"):
                heading += f" — lanes: {', '.join(block['lanes'])}"
            lines += [heading, "", "```mermaid", block["mermaid"].rstrip(), "```"]
            if block.get("caption") and block["caption"] != "—":
                lines += ["", f"_Evidence: {block['caption']}_"]
            lines.append("")
    return lines


def _render_table(block: dict[str, Any]) -> list[str]:
    columns = block["columns"]
    lines = [
        "| " + " | ".join(columns) + " |",
        "|" + "|".join("---" for _ in columns) + "|",
    ]
    for row in block["rows"]:
        cells = [_escape_cell(cell) for cell in row] + [""] * (len(columns) - len(row))
        lines.append("| " + " | ".join(cells[:len(columns)]) + " |")
    return lines


def _escape_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


# -- top-level entry points ------------------------------------------------------


def generate_brd(session_id: str, store: SessionStore, provider: LlmProvider,
                 *, variant: str = DEFAULT_VARIANT, regenerate: bool = False,
                 delivery_package: dict[str, Any] | None = None) -> str:
    """Full BRD markdown for one variant, narrative included where available."""
    narrative = generate_narrative(session_id, store, provider, regenerate=regenerate)
    session = store.load_session(session_id)
    title, sections = build_brd(session, narrative, variant=variant,
                                delivery_package=delivery_package)
    return render_markdown(title, sections, header_lines(session, variant))


def header_lines(session: dict[str, Any], variant: str) -> list[str]:
    """The provenance banner every BRD carries above its first section."""
    utterances: list[Utterance] = session.get("utterances", []) or []
    duration = max((u.t1 for u in utterances), default=0.0)
    settings = session.get("settings") or {}
    facts = [
        f"Session `{session.get('id', '')}`",
        f"started {session.get('meta', {}).get('started', 'n/a')}",
        f"duration {mmss(duration)}",
        f"{len(utterances)} utterances",
    ]
    if settings.get("platform"):
        facts.append(f"platform {settings['platform']}")
    context_count = len(session.get("context") or [])
    if context_count:
        facts.append(f"{context_count} briefing document(s)")
    label = "Executive summary" if variant == "summary" else "Detailed BRD"
    return [
        " — ".join([facts[0], ", ".join(facts[1:])]) + ".",
        f"{label} generated by ReqPilot in a BABOK-aligned structure. "
        "Evidence references are [mm:ss] transcript timestamps.",
        "_All AI-generated narrative is a draft — review and validate before sign-off._",
    ]


# -- helpers ----------------------------------------------------------------------


def _category(requirement: dict[str, Any]) -> str:
    value = requirement.get("category")
    return value if value in REQUIREMENT_CATEGORIES else DEFAULT_CATEGORY


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if isinstance(value, str) and value.strip() else ""


def _strings(value: Any, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    items: list[str] = []
    for entry in value:
        cleaned = entry.strip() if isinstance(entry, str) else ""
        if cleaned and cleaned not in items:
            items.append(cleaned)
        if len(items) >= limit:
            break
    return items


def _truncate(value: str, limit: int) -> str:
    """Cut over-long prose at a paragraph, then a sentence, then a word."""
    if len(value) <= limit:
        return value
    head = value[:limit]
    for separator in ("\n\n", ". ", " "):
        cut = head.rfind(separator)
        if cut > limit // 2:
            return head[:cut].rstrip(" .") + ("." if separator == ". " else "")
    return head.rstrip()
