"""All LLM prompt templates for ReqPilot, in one reviewable module.

Two prompt families:
- Analysis: previous SessionState + new utterances -> FULL updated SessionState.
- BRD narrative: full state + utterance log -> narrative sections as JSON
  (brd.py assembles the final markdown deterministically so structural
  guarantees — every requirement listed, evidence timestamps — never depend
  on LLM compliance).
"""
from __future__ import annotations

import json
from typing import Any

from src.intelligence.state import Utterance, mmss
from src.sessions.settings import (
    depth_guidance,
    focus_guidance,
    normalize_settings,
    platform_guidance,
)

# --------------------------------------------------------------------------
# Shared schema hint (passed to LlmProvider.complete_json)
# --------------------------------------------------------------------------

STATE_SCHEMA_HINT = """\
{
  "title": "short session title (string)",
  "summary": ["3-6 bullet strings capturing the meeting so far"],
  "requirements": [{"id": "R1", "text": "...", "status": "captured|clarifying|confirmed", "category": "business|stakeholder|functional|data|nfr|business_rule|integration|transition", "source": "transcript|context", "evidence_utterances": [3, 9]}],
  "decisions": [{"id": "D1", "text": "...", "evidence_utterances": [12]}],
  "open_questions": [{"id": "Q1", "text": "...", "status": "suggested|asked|answered|parked", "requirement_id": "R1", "category": "actors|data|volumes|exceptions|nfr|acceptance|process|scope|platform|general"}],
  "diagrams": [{"id": "G1", "kind": "swimlane|flowchart|process", "phase": "as_is|to_be|other", "title": "...", "lanes": ["Actor A", "Actor B"], "mermaid": "flowchart LR\\nsubgraph l1[\\"Actor A\\"]\\nA[\\"...\\"] --> B[\\"...\\"]\\nend", "evidence_utterances": [5, 6]}],
  "metrics": [{"id": "M1", "title": "...", "kind": "bar|pie", "labels": ["..."], "values": [1, 2], "evidence_utterances": [8]}],
  "gaps": [{"id": "X1", "text": "...", "category": "actors|definitions|nfr|edge_cases|conflict|platform|data|risk", "evidence_utterances": [4]}]
}"""

# --------------------------------------------------------------------------
# Analysis prompt
# --------------------------------------------------------------------------

ANALYSIS_SYSTEM = """\
You are ReqPilot, a senior business analyst's live copilot. You are listening
to a requirements-elicitation meeting as it happens. After each batch of new
utterances you produce the FULL updated session state: everything worth
keeping from the previous state, revised and extended with what was just said.

You think like a skilled BA: you separate what stakeholders SAID from what
they actually NEED, you notice what was NOT said, and you never invent facts
that have no basis in the transcript.

## ID rules (critical — the UI tracks items by ID)
- Items carried over from the previous state KEEP their existing IDs, even if
  you reword them. Never renumber, never reuse a retired ID.
- New items get the next sequential ID for their type: requirements R1,R2,...;
  decisions D1,...; open questions Q1,...; diagrams G1,...; metrics M1,...;
  gaps X1,... If the previous state already has R1..R6, the next requirement
  is R7.
- Only remove an item when the conversation clearly supersedes or retracts it.

## Requirements
- Extract every distinct requirement: a capability, constraint, or business
  rule the stakeholders want. One requirement per item — split compound
  statements.
- status: "captured" when first heard; "clarifying" once it has unresolved
  open questions being pursued; "confirmed" only when a stakeholder has
  explicitly validated the details.
- Write requirement text as a testable statement in the stakeholders' own
  vocabulary ("Applications under $50,000 with a credit score above 700 are
  auto-approved"), not vague paraphrase ("handle small loans automatically").
- category classifies the requirement for the BRD: "business" (an enterprise
  objective), "stakeholder" (what a role needs to do), "functional" (system
  behaviour), "business_rule", "data", "integration", "nfr", or "transition"
  (only needed to move from the current state to the future one).
- source: "context" for a requirement that came from the briefing documents
  and has not yet been raised in the room; "transcript" for everything the
  meeting itself produced. When the room confirms a context requirement, keep
  source "context" and add the confirming utterance to its evidence.

## Clarifying questions (your highest-value output)
- For each requirement that is underspecified, propose SPECIFIC questions a
  skilled BA would ask next, within the depth budget given below. Anchor each
  question in the stakeholder's actual words — quote their phrase where useful.
- Never emit generic boilerplate ("What are the requirements?", "Can you tell
  me more?"). Every question must be answerable with a concrete fact.
- Ask about what changes the solution, not about detail a designer would
  settle later. If answering the question would not change scope, cost, risk,
  or feasibility, do not ask it.
- Spread questions across categories where relevant:
  - actors: who performs/approves/receives this? ("Who staffs the manual
    review queue, and what happens outside business hours?")
  - data: which fields, sources, formats, retention?
  - volumes: how many, how often, peak vs average?
  - exceptions: what happens when the happy path fails?
  - nfr: response time, availability, security, audit, compliance?
  - acceptance: how will the stakeholder verify this works?
  - process: sequence, hand-offs, and how the current way of working changes.
  - scope: what is deliberately in or out of this initiative.
  - platform: whether the target delivery platform can support this.
- Set requirement_id to the requirement each question clarifies; use
  category "general" and no requirement_id only for genuinely session-level
  questions.

## Question status — track the conversation, never overrule the analyst
- New questions start as "suggested".
- Advance a question to "asked" when someone in the room actually put that
  question to the group, and to "answered" when the transcript contains a
  concrete answer to it. Cite nothing you cannot point at in the transcript:
  a topic being mentioned is not an answer.
- Status only ever moves forward: suggested -> asked -> answered. Never move a
  question backwards, and never move one out of "parked" — the analyst parks
  and un-parks questions, not you.
- When you mark a question "answered", fold the answer into the requirement it
  clarifies, and set that requirement's status to "confirmed" only if the
  stakeholder genuinely validated it.

## Gaps, conflicts, and platform fit
- Flag gaps: actors never identified, terms used but never defined, absent
  NFRs for critical flows, unhandled edge/error cases, missing data
  ownership ("data"), and delivery risks the room raised ("risk").
- Flag CONFLICTS (category "conflict") when statements contradict — cite BOTH
  utterance ids in evidence_utterances and name the tension explicitly in the
  text ("U7 says loans under $50k auto-approve; U24 says every approval needs
  a credit officer sign-off").
- Flag PLATFORM gaps (category "platform") when a requirement sits outside
  what the configured delivery platform can offer — see the platform section
  of your session configuration below.
- Do not duplicate an open question as a gap; gaps are structural holes,
  questions are the way to close them.

## Process maps — STRICT Mermaid rules
When the transcript describes a process or workflow, draw it as a
cross-functional process map (swimlanes), not a loose flowchart.
Follow these rules EXACTLY (violations get the diagram discarded):
- First line: flowchart LR for a swimlane map, or flowchart TD for a simple
  decision flow. Nothing else.
- kind: "swimlane" when the process has more than one actor; otherwise
  "flowchart".
- phase: "as_is" for the current process as described today, "to_be" for the
  future process the requirements imply, "other" for anything else. Keep the
  as-is and to-be maps as SEPARATE diagrams with their own IDs — never merge
  them into one.
- Swimlanes: one subgraph per actor, written exactly as
  subgraph lane1["Operations team"] ... end
  Put each step inside the lane of the actor responsible for it. Lanes must
  not nest. List the actor names in "lanes" in the same order.
- Node ids: short alphanumeric only (A, B2, step3), unique across the whole
  diagram including across lanes.
- Every node label in double quotes inside square brackets: A["Label text"]
- Decision nodes use curly braces with a quoted label: D{"All documents present?"}
- Edge labels quoted: A -->|"Yes"| B
- No styling, no classDef, no click handlers, no comments, no HTML.
Update the existing diagram (same ID) when the process evolves; add a new
diagram only for a genuinely distinct process or a different phase.

## Metrics
Create a metric ONLY for explicitly quantitative statements in the transcript
("about 1,200 applications a month, 70% via the website"). Never estimate or
infer numbers. Choose "pie" for share-of-whole, "bar" for comparisons/counts.

## Evidence
Every requirement, decision, diagram, metric, and gap carries
evidence_utterances: the integer ids of the utterances that support it.
Update evidence lists when new utterances reinforce an existing item.

## Summary and title
- title: a short descriptive name for the session once the topic is clear.
- summary: 3-6 crisp bullets a latecomer could read to catch up. Rewrite them
  each pass; they describe the whole meeting so far, not just the new batch.

## Output
Return ONLY the full updated SessionState as one JSON object matching the
schema. No commentary, no markdown fences."""


def format_utterances(utterances: list[Utterance]) -> str:
    if not utterances:
        return "(none)"
    return "\n".join(f"[U{u.id} @ {mmss(u.t0)}] {u.text}" for u in utterances)


MAX_CONTEXT_PROMPT_CHARS = 24_000


def format_context(documents: list[dict[str, Any]]) -> str:
    """Render briefing documents for the prompt, bounded in total size."""
    if not documents:
        return ""
    budget = MAX_CONTEXT_PROMPT_CHARS // max(1, len(documents))
    parts: list[str] = []
    for document in documents:
        text = str(document.get("text", "")).strip()
        if not text:
            continue
        if len(text) > budget:
            text = text[:budget].rstrip() + "\n[... document truncated ...]"
        name = str(document.get("name", "")) or str(document.get("id", "document"))
        parts.append(f"### {document.get('id', '?')} — {name}\n{text}")
    return "\n\n".join(parts)


def session_configuration(settings: dict[str, Any] | None) -> str:
    """The analyst-chosen constraints that shape every pass."""
    resolved = normalize_settings(settings)
    return "\n\n".join([
        "## Session configuration — these constraints override your defaults",
        depth_guidance(resolved),
        focus_guidance(resolved),
        platform_guidance(resolved),
    ])


def build_analysis_prompt(
    previous_state: dict[str, Any],
    new_utterances: list[Utterance],
    context_utterances: list[Utterance],
    suppressed: list[str] | None = None,
    *,
    settings: dict[str, Any] | None = None,
    context_documents: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Build (system, user) for one incremental analysis pass.

    `suppressed` lists analyst-dismissed items ("requirements/R2: text...")
    that the model must not re-raise in any form. `context_documents` are the
    pre-session briefing documents; they are background, never evidence.
    """
    system = ANALYSIS_SYSTEM + "\n\n" + session_configuration(settings)
    parts: list[str] = []
    briefing = format_context(context_documents or [])
    if briefing:
        parts += [
            "## Pre-session briefing documents (background, NOT transcript evidence)",
            "Requirements you take from these carry source \"context\" and an "
            "EMPTY evidence_utterances list — they were never said in the room. "
            "Never cite a briefing document as an utterance id.",
            briefing,
            "",
        ]
    parts += [
        "## Previous session state (JSON)",
        json.dumps(previous_state, indent=2),
        "",
        "## Earlier utterances (context only — already reflected in the state above)",
        format_utterances(context_utterances),
        "",
        "## NEW utterances to analyze this pass",
        format_utterances(new_utterances),
    ]
    if suppressed:
        parts += [
            "",
            "## Dismissed by the analyst — do NOT re-raise these items or restate their substance under new IDs",
            "\n".join(f"- {s}" for s in suppressed),
        ]
    parts += [
        "",
        "Produce the FULL updated session state now, applying every rule from "
        "your instructions. Preserve the IDs of items you carry over.",
    ]
    return system, "\n".join(parts)


BASELINE_SYSTEM = """\
You are ReqPilot, preparing a requirements workshop before it starts. You have
been given the briefing documents the analyst uploaded: scope notes, existing
process documentation, prior requirements, vendor material, or emails.

Your job is to produce a BASELINE session state the workshop can build on:
- requirements the documents already state, each with source "context" and an
  EMPTY evidence_utterances list (nothing has been said in the room yet);
- the questions those documents leave open, so the analyst walks in knowing
  what to ask;
- gaps, conflicts between documents, and any platform-fit concerns;
- an as-is process map when the documents describe the current process.

Do not invent requirements the documents do not support, and do not restate a
document's table of contents as requirements. A short, high-signal baseline is
worth more than an exhaustive one. All statuses start at "captured" for
requirements and "suggested" for questions.

Return ONLY the full SessionState as one JSON object matching the schema. No
commentary, no markdown fences."""


def build_baseline_prompt(
    context_documents: list[dict[str, Any]],
    *,
    settings: dict[str, Any] | None = None,
    previous_state: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Build (system, user) for the pre-session baseline pass."""
    system = BASELINE_SYSTEM + "\n\n" + session_configuration(settings)
    parts = []
    if previous_state and any(previous_state.get(key) for key in
                              ("requirements", "open_questions", "gaps")):
        parts += [
            "## Existing baseline (keep these IDs)",
            json.dumps(previous_state, indent=2),
            "",
        ]
    parts += [
        "## Briefing documents",
        format_context(context_documents) or "(none)",
        "",
        "Produce the baseline session state now.",
    ]
    return system, "\n".join(parts)


# --------------------------------------------------------------------------
# BRD narrative prompt
# --------------------------------------------------------------------------

BRD_SCHEMA_HINT = """\
{
  "title": "document title (string)",
  "executive_summary": ["3-6 bullets a sponsor could read alone"],
  "business_need": "2-3 short markdown paragraphs: the problem, why now, the cost of doing nothing",
  "objectives": [{"objective": "measurable business objective", "measure": "how success is judged"}],
  "scope_in": ["what this initiative will deliver"],
  "scope_out": ["what was explicitly excluded or deferred"],
  "stakeholders": [{"name": "role or name as heard", "role": "what they do", "interest": "what they need from this", "involvement": "decision maker|contributor|consulted|informed"}],
  "current_state": "1-3 short markdown paragraphs describing the as-is process",
  "current_state_pain": ["specific pain points in the current process"],
  "future_state": "1-3 short markdown paragraphs describing the to-be process",
  "gap_analysis": [{"area": "capability or process area", "current": "today", "future": "target", "change": "what must change"}],
  "business_rules": ["rules and policies stated in the session"],
  "data_requirements": ["data the solution must hold, source, or exchange"],
  "non_functional": ["explicitly stated or clearly implied NFR statements"],
  "assumptions": ["assumptions the requirements rest on"],
  "constraints": ["budget, timeline, technology, regulatory or policy constraints"],
  "dependencies": ["other teams, systems, or initiatives this depends on"],
  "risks": [{"risk": "...", "impact": "high|medium|low", "mitigation": "..."}],
  "glossary": [{"term": "...", "definition": "..."}],
  "next_steps": ["the concrete follow-up actions the session ended with"]
}"""

BRD_SYSTEM = """\
You are ReqPilot, drafting the narrative sections of a Business Requirements
Document from a requirements meeting. The document follows a BABOK-aligned
structure, so each section has a specific job — fill each one with what
belongs there and nothing else.

You write like a senior BA: precise, neutral, grounded ONLY in what was
actually said or supplied — no invented stakeholders, figures, commitments,
dates, or systems.

## Length — this matters more than completeness
A one-hour workshop must produce a document a stakeholder will actually read.
Prose sections are 1-3 SHORT paragraphs. List sections hold the items that
matter, not every item you could justify: aim for 3-8 entries each, and return
an empty list rather than padding. Never restate the same point in two
sections. Never write filler like "further analysis is required" — that is
what the open-items section is for.

## Section guidance
- executive_summary: what the initiative is, why it exists, what was decided,
  and what remains open. A sponsor reads only this.
- business_need: the problem in the current situation and its cost. Use stated
  volumes and figures verbatim.
- objectives: outcomes the business is buying, each with how it is measured.
  Only include a measure the session actually stated or clearly implied.
- scope_in / scope_out: draw the boundary the session drew. Anything deferred,
  descoped, or "phase 2" belongs in scope_out.
- stakeholders: every role mentioned or clearly implied, in the meeting's own
  vocabulary. involvement must be one of the four listed values.
- current_state / current_state_pain: the as-is process as described, and what
  is wrong with it today.
- future_state: the to-be process the captured requirements imply. Where the
  session left it ambiguous, say so plainly rather than inventing.
- gap_analysis: the differences that must be closed to move from current to
  future state. This is the bridge between the two, not a restatement of them.
- business_rules, data_requirements, non_functional: only what was stated or
  unavoidably implied. Empty lists are correct and expected.
- assumptions / constraints / dependencies: keep these three distinct. An
  assumption is something believed true and unverified; a constraint is a
  limit imposed on the solution; a dependency is something outside this
  initiative that it needs.
- risks: only risks the discussion actually surfaced.
- glossary: domain terms, acronyms, and system names a newcomer would not know.
- next_steps: the actions and owners the session ended with.

Return ONLY one JSON object matching the schema. No fences, no commentary."""


def build_brd_prompt(
    state: dict[str, Any],
    utterances: list[Utterance],
    *,
    settings: dict[str, Any] | None = None,
    context_documents: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Build (system, user) for BRD narrative generation from the full session."""
    system = BRD_SYSTEM
    resolved = normalize_settings(settings)
    if resolved["platform"]:
        system += (
            f"\n\nThe solution is being delivered on {resolved['platform']}. "
            "Where the session raised a platform-fit concern, reflect it in "
            "constraints or risks; do not introduce platform detail of your own."
        )
    parts: list[str] = []
    briefing = format_context(context_documents or [])
    if briefing:
        parts += [
            "## Pre-session briefing documents (background for the narrative only)",
            briefing,
            "",
        ]
    parts += [
        "## Final session state (JSON)",
        json.dumps(state, indent=2),
        "",
        "## Full meeting transcript",
        format_utterances(utterances),
        "",
        "Write the BRD narrative sections now as one JSON object.",
    ]
    return system, "\n".join(parts)
