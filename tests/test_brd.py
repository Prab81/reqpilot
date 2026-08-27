from __future__ import annotations

import pytest

from src.intelligence.brd import (
    NARRATIVE_CACHE,
    REQUIREMENT_LIMIT,
    build_brd,
    generate_brd,
    generate_narrative,
)
from src.intelligence.providers import MockProvider
from src.intelligence.state import REQUIREMENT_CATEGORIES
from src.sessions.store import SessionStore
from tests.fixtures.meeting_transcript import brd_narrative, pass2_state, utterances

DETAILED_HEADINGS = (
    "## 1. Executive Summary",
    "## 2. Business Need and Objectives",
    "## 3. Scope",
    "## 4. Stakeholder Analysis",
    "## 5. Current State (As-Is)",
    "## 6. Future State (To-Be)",
    "## 7. Gap Analysis and Transition Requirements",
    "## 8. Business Requirements",
    "## 9. Stakeholder Requirements",
    "## 10. Functional Requirements",
    "## 11. Business Rules",
    "## 12. Data Requirements",
    "## 13. Non-Functional Requirements",
    "## 14. Assumptions, Constraints and Dependencies",
    "## 15. Risks and Issues",
    "## 16. Decisions Log",
    "## 17. Open Questions and Gaps",
    "## 18. Requirements Traceability Matrix",
)


def _session(tmp_path, **settings) -> tuple[SessionStore, str]:
    store = SessionStore(tmp_path / "data")
    session_id = store.create_session("", settings or None)
    for item in utterances():
        store.append_utterance(session_id, item)
    store.snapshot_state(session_id, pass2_state(), 2, analyzed_through=30)
    return store, session_id


def test_detailed_brd_follows_the_babok_section_order(tmp_path) -> None:
    store, session_id = _session(tmp_path)

    markdown = generate_brd(session_id, store, MockProvider([brd_narrative()]))

    position = -1
    for heading in DETAILED_HEADINGS:
        assert heading in markdown, heading
        found = markdown.index(heading)
        assert found > position, f"{heading} is out of order"
        position = found


def test_detailed_brd_lists_every_requirement_with_real_evidence(tmp_path) -> None:
    store, session_id = _session(tmp_path)

    markdown = generate_brd(session_id, store, MockProvider([brd_narrative()]))

    for requirement in pass2_state()["requirements"]:
        assert f"| {requirement['id']} |" in markdown
    assert "[00:08]" in markdown
    assert "[99:99]" not in markdown
    assert "```mermaid" in markdown


def test_every_requirement_reaches_a_requirement_table(tmp_path) -> None:
    """The category sections partition the requirements; none may fall out."""
    store, session_id = _session(tmp_path)
    state = pass2_state()
    for index, requirement in enumerate(state["requirements"]):
        # A mix of every known category plus the unclassified case that older
        # sessions and terse providers both produce.
        categories = [*REQUIREMENT_CATEGORIES, None, "not_a_category"]
        category = categories[index % len(categories)]
        if category is None:
            requirement.pop("category", None)
        else:
            requirement["category"] = category
    store.snapshot_state(session_id, state, 3, analyzed_through=30)

    _title, sections = build_brd(store.load_session(session_id), brd_narrative())

    tabled = {
        row[0]
        for section in sections
        if section.heading != "Requirements Traceability Matrix"
        for block in section.blocks
        if isinstance(block, dict) and block.get("type") == "table"
        and block["columns"][:2] == ["ID", "Requirement"]
        for row in block["rows"]
    }
    assert tabled == {r["id"] for r in state["requirements"]}


def test_traceability_matrix_links_requirements_to_the_backlog(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    session = store.load_session(session_id)
    package = {
        "epics": [{"id": "E1", "title": "Intake"}],
        "stories": [{"id": "US1", "epic_id": "E1", "requirement_ids": ["R1"]}],
    }

    _title, sections = build_brd(session, brd_narrative(),
                                 variant="detailed", delivery_package=package)

    matrix = next(s for s in sections if s.heading.startswith("Requirements Traceability"))
    rows = matrix.blocks[0]["rows"]
    traced = next(row for row in rows if row[0] == "R1")
    assert traced[2] == "E1"
    assert traced[3] == "US1"
    # A requirement with no story still appears, so nothing falls out of scope
    # silently.
    assert any(row[3] == "—" for row in rows)


def test_summary_variant_is_short_and_keeps_the_decision_content(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    provider = MockProvider([brd_narrative()])

    detailed = generate_brd(session_id, store, provider, variant="detailed")
    summary = generate_brd(session_id, store, provider, variant="summary")

    assert len(summary) < len(detailed) * 0.7
    assert summary.startswith("# BRD — Consumer Loan Application Processing — Executive Summary")
    for heading in ("## 1. Executive Summary", "## 4. Scope",
                    "## 5. From Current State to Future State",
                    "## 6. Key Requirements", "## 7. Decisions Taken",
                    "## 8. Open Items", "## 9. Next Steps"):
        assert heading in summary
    # The summary shows the process maps; that is the point of reading it.
    assert "```mermaid" in summary
    # Sections that belong only in the working document stay out of it.
    assert "Requirements Traceability Matrix" not in summary


def test_both_variants_reuse_one_cached_narrative(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    # A single queued response: a second provider call would raise.
    provider = MockProvider([brd_narrative()])

    first = generate_brd(session_id, store, provider, variant="detailed")
    second = generate_brd(session_id, store, provider, variant="summary")

    assert store.read_session_json(session_id, NARRATIVE_CACHE) is not None
    assert "Consumer Loan" in first
    assert "Consumer Loan" in second


def test_regenerate_replaces_the_cached_narrative(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    revised = {**brd_narrative(), "title": "Revised BRD"}

    generate_narrative(session_id, store, MockProvider([brd_narrative()]))
    generate_narrative(session_id, store, MockProvider([revised]), regenerate=True)

    assert store.read_session_json(session_id, NARRATIVE_CACHE)["title"] == "Revised BRD"


def test_platform_fit_gaps_reach_the_gap_analysis_section(tmp_path) -> None:
    store, session_id = _session(tmp_path, platform="Pega")
    state = pass2_state()
    state["gaps"].append({
        "id": "X9", "category": "platform", "evidence_utterances": [1],
        "text": "Age-ordered queueing across case types is not standard Pega behaviour.",
    })
    store.snapshot_state(session_id, state, 3, analyzed_through=30)

    markdown = generate_brd(session_id, store, MockProvider([brd_narrative()]))

    assert "**Platform fit — Pega**" in markdown
    assert "Age-ordered queueing across case types" in markdown


@pytest.mark.parametrize("variant", ["detailed", "summary"])
def test_brd_degrades_to_a_deterministic_state_only_document(tmp_path, variant) -> None:
    store, session_id = _session(tmp_path)

    markdown = generate_brd(session_id, store, MockProvider([]), variant=variant)

    assert markdown.startswith("# Consumer Loan Application Processing")
    # Every narrative section falls back to a visible placeholder rather than
    # silently disappearing.
    assert "_The business need was not captured in narrative form._" in markdown
    assert "| R14 |" in markdown
    assert "[03:45]" in markdown


def test_summary_caps_the_requirement_table(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    state = pass2_state()
    state["requirements"] = [
        {"id": f"R{n}", "text": f"Requirement {n}", "status": "captured",
         "category": "functional", "source": "transcript", "evidence_utterances": []}
        for n in range(1, 40)
    ]
    store.snapshot_state(session_id, state, 3, analyzed_through=30)

    summary = generate_brd(session_id, store, MockProvider([brd_narrative()]),
                           variant="summary")

    listed = [line for line in summary.splitlines() if line.startswith("| R")]
    assert len(listed) == REQUIREMENT_LIMIT["summary"]
    assert "39 requirements were captured" in summary
