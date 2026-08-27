"""Depth, focus, platform fit, briefing context, and question bookkeeping."""
from __future__ import annotations

import pytest

from src.intelligence import prompts
from src.intelligence.engine import IntelligenceEngine, reconcile_question_statuses
from src.intelligence.providers import MockProvider
from src.intelligence.state import Utterance, empty_state, validate_state
from src.sessions import settings as session_settings
from src.sessions.store import SessionStore


def state_with(questions: list[dict]) -> dict:
    state = empty_state()
    state["title"] = "Document generation"
    state["requirements"] = [
        {"id": "R1", "text": "Consolidate missing-document requests into one PDF.",
         "status": "captured", "category": "functional", "source": "transcript",
         "evidence_utterances": [1]},
    ]
    state["open_questions"] = questions
    return state


def question(qid: str, status: str) -> dict:
    return {"id": qid, "text": f"Question {qid}?", "status": status,
            "category": "data", "requirement_id": "R1"}


def engine_for(tmp_path, responses, **settings):
    store = SessionStore(tmp_path / "data")
    provider = MockProvider(responses)
    session_id = store.create_session("Discovery", settings or None)
    store.append_utterance(session_id, Utterance(1, 0.0, 6.0, "we need one PDF"))
    return IntelligenceEngine(provider, store), store, provider, session_id


# -- depth, focus, and platform reach the model -------------------------------


@pytest.mark.parametrize("depth,marker", [
    ("high_level", "DEPTH: HIGH LEVEL"),
    ("balanced", "DEPTH: BALANCED"),
    ("detailed", "DEPTH: DETAILED"),
])
def test_the_configured_depth_reaches_the_analysis_prompt(tmp_path, depth, marker) -> None:
    engine, _store, provider, session_id = engine_for(
        tmp_path, [state_with([])], analysis_depth=depth)

    engine.analyze(session_id)

    assert marker in provider.calls[0]["system"]


def test_the_default_depth_holds_questions_to_a_medium_altitude() -> None:
    guidance = session_settings.depth_guidance({})

    assert "BALANCED" in guidance
    assert "at most two clarifying questions" in guidance.lower()
    assert "minutiae" in guidance


def test_a_platform_turns_capability_limits_into_gaps_and_questions(tmp_path) -> None:
    engine, _store, provider, session_id = engine_for(
        tmp_path, [state_with([])], platform="Pega",
        platform_notes="PULS runs Pega 8.7; no custom Java is permitted.")

    engine.analyze(session_id)

    system = provider.calls[0]["system"]
    assert "delivered on Pega" in system
    assert 'gap with category "platform"' in system
    assert "no custom Java is permitted" in system


def test_no_platform_means_no_speculation_about_technology(tmp_path) -> None:
    engine, _store, provider, session_id = engine_for(tmp_path, [state_with([])])

    engine.analyze(session_id)

    assert "PLATFORM: none specified" in provider.calls[0]["system"]


def test_the_focus_setting_steers_what_is_elicited(tmp_path) -> None:
    engine, _store, provider, session_id = engine_for(
        tmp_path, [state_with([])], analysis_focus="functional_integration")

    engine.analyze(session_id)

    assert "plus the integrations between" in provider.calls[0]["system"]


# -- briefing documents are background, never evidence -------------------------


def test_briefing_documents_are_supplied_as_background_not_evidence(tmp_path) -> None:
    engine, store, provider, session_id = engine_for(tmp_path, [state_with([])])
    store.append_context_document(session_id, {
        "name": "scope.md", "text": "The checklist lives in Excel today."})

    engine.analyze(session_id)

    user = provider.calls[0]["user"]
    assert "Pre-session briefing documents" in user
    assert "The checklist lives in Excel today." in user
    assert "NOT transcript evidence" in user


def test_a_very_long_briefing_document_is_truncated_for_the_prompt() -> None:
    rendered = prompts.format_context([
        {"id": "C1", "name": "policy.txt", "text": "x" * 100_000},
    ])

    assert len(rendered) < prompts.MAX_CONTEXT_PROMPT_CHARS + 500
    assert "document truncated" in rendered


def test_the_baseline_pass_never_invents_transcript_evidence(tmp_path) -> None:
    invented = state_with([question("Q1", "suggested")])
    invented["requirements"][0]["evidence_utterances"] = [7, 12]
    engine, store, _provider, session_id = engine_for(tmp_path, [invented])
    store.append_context_document(session_id, {"name": "b.txt", "text": "background"})

    state = engine.baseline(session_id)

    # U7 and U12 do not exist in this session; only the real U1 could survive.
    assert state["requirements"][0]["evidence_utterances"] == []
    assert state["requirements"][0]["source"] == "context"


def test_the_baseline_pass_is_skipped_without_documents(tmp_path) -> None:
    engine, _store, provider, session_id = engine_for(tmp_path, [state_with([])])

    assert engine.baseline(session_id) is None
    assert provider.calls == []


# -- question bookkeeping -------------------------------------------------------


@pytest.mark.parametrize("was,now,expected", [
    ("suggested", "asked", "asked"),        # the room asked it
    ("asked", "answered", "answered"),      # and got an answer
    ("suggested", "answered", "answered"),  # asked and answered in one pass
    ("answered", "asked", "answered"),      # never walks backwards
    ("answered", "suggested", "answered"),
    ("asked", "suggested", "asked"),
])
def test_question_status_only_ever_moves_forward(was, now, expected) -> None:
    state = state_with([question("Q1", now)])
    previous = state_with([question("Q1", was)])

    reconcile_question_statuses(state, previous)

    assert state["open_questions"][0]["status"] == expected


@pytest.mark.parametrize("now", ["suggested", "asked", "answered", "parked"])
def test_a_parked_question_stays_parked_until_the_analyst_returns_it(now) -> None:
    """Parking is the analyst's judgement; the model does not overrule it."""
    state = state_with([question("Q1", now)])
    previous = state_with([question("Q1", "parked")])

    reconcile_question_statuses(state, previous)

    assert state["open_questions"][0]["status"] == "parked"


def test_a_brand_new_question_keeps_whatever_status_it_arrived_with() -> None:
    state = state_with([question("Q2", "asked")])

    reconcile_question_statuses(state, state_with([question("Q1", "answered")]))

    assert state["open_questions"][0]["status"] == "asked"


def test_the_analysis_pass_applies_the_forward_only_rule(tmp_path) -> None:
    engine, store, _provider, session_id = engine_for(
        tmp_path, [state_with([question("Q1", "suggested")])])
    store.snapshot_state(session_id, state_with([question("Q1", "answered")]), 1)

    state = engine.analyze(session_id)

    assert state["open_questions"][0]["status"] == "answered"


def test_an_analyst_override_still_beats_the_model(tmp_path) -> None:
    engine, store, _provider, session_id = engine_for(
        tmp_path, [state_with([question("Q1", "answered")])])
    store.snapshot_state(session_id, state_with([question("Q1", "suggested")]), 1)
    store.append_override(session_id, {"kind": "open_question", "id": "Q1",
                                       "action": "edit", "status": "parked"})

    state = engine.analyze(session_id)

    assert state["open_questions"][0]["status"] == "parked"


# -- state contract ---------------------------------------------------------------


def test_platform_categories_survive_validation() -> None:
    source = empty_state()
    source["gaps"] = [{"id": "X1", "category": "platform",
                       "text": "Age-ordered queueing is not standard Pega behaviour.",
                       "evidence_utterances": [1]}]
    source["open_questions"] = [{"id": "Q1", "category": "platform",
                                 "text": "Does PULS support this?", "status": "suggested"}]

    clean, problems = validate_state(source)

    assert problems == []
    assert clean["gaps"][0]["category"] == "platform"
    assert clean["open_questions"][0]["category"] == "platform"


def test_swimlane_diagrams_keep_their_phase_and_lane_names() -> None:
    source = empty_state()
    source["diagrams"] = [{
        "id": "G1", "kind": "swimlane", "phase": "as_is", "title": "Today",
        "lanes": ["ignored"], "evidence_utterances": [1],
        "mermaid": ('flowchart LR\nsubgraph l1["Customer"]\nA["Apply"] --> B["Wait"]\n'
                    'end\nsubgraph l2["Operations"]\nB --> C["Re-key"]\nend'),
    }]

    clean, problems = validate_state(source)

    assert problems == []
    diagram = clean["diagrams"][0]
    assert diagram["phase"] == "as_is"
    # Lane names come from the lanes actually drawn, not from the model's list.
    assert diagram["lanes"] == ["Customer", "Operations"]


def test_an_unknown_diagram_phase_becomes_other_rather_than_being_dropped() -> None:
    source = empty_state()
    source["diagrams"] = [{
        "id": "G1", "kind": "flowchart", "phase": "someday", "title": "Flow",
        "mermaid": 'flowchart TD\nA["Start"] --> B["End"]', "evidence_utterances": [],
    }]

    clean, _problems = validate_state(source)

    assert clean["diagrams"][0]["phase"] == "other"
