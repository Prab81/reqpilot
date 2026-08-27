"""Every story format must stay traceable and render in its own idiom."""
from __future__ import annotations

import csv
import io

import pytest
from docx import Document

from src.delivery import DeliveryRepository, StoryService, build_stories_docx, stories_csv
from src.delivery import formats
from src.delivery.models import DeliveryValidationError, build_package, validate_package
from src.intelligence.providers import MockProvider
from src.sessions.store import SessionStore
from tests.fixtures.meeting_transcript import pass2_state, utterances


def _session(tmp_path, **settings) -> tuple[SessionStore, str]:
    store = SessionStore(tmp_path / "data")
    session_id = store.create_session("Lending discovery", settings or None)
    for utterance in utterances():
        store.append_utterance(session_id, utterance)
    store.snapshot_state(session_id, pass2_state(), 2, analyzed_through=30)
    return store, session_id


def _epic() -> dict:
    return {"id": "E1", "title": "Digital application intake",
            "description": "Capture applications once and route them consistently.",
            "requirement_ids": ["R1"], "evidence_utterances": [5]}


def _response(story: dict) -> dict:
    return {"title": "Backlog", "epics": [_epic()], "stories": [story]}


ROLE_STORY = {
    "id": "US1", "epic_id": "E1", "title": "Ingest website applications",
    "as_a": "loan operations analyst",
    "i_want": "website applications captured automatically",
    "so_that": "applicant details are not re-keyed",
    "acceptance_criteria": [
        {"given": "a complete website application", "when": "it is submitted",
         "then": "its data is recorded once"},
    ],
    "requirement_ids": ["R1"], "evidence_utterances": [5],
}

JOB_STORY = {
    "id": "US1", "epic_id": "E1", "title": "Handle month-end spikes",
    "narrative": "When month-end volume doubles, I want applications queued by age, "
                 "so I can keep the oldest ones inside the 24-hour standard.",
    "acceptance_criteria": [
        {"given": "a month-end backlog", "when": "an underwriter opens the queue",
         "then": "the oldest application is presented first"},
    ],
    "requirement_ids": ["R1"], "evidence_utterances": [5],
}

BDD_STORY = {
    **ROLE_STORY,
    "acceptance_criteria": [
        {"name": "Auto-approval below the threshold",
         "given": "an application under $50,000 scoring above 700",
         "when": "the credit report returns", "then": "it is auto-approved"},
    ],
}

TDD_STORY = {
    "id": "US1", "epic_id": "E1", "title": "Application intake validator",
    "narrative": "Reject an intake payload that carries no credit report.",
    "acceptance_criteria": [
        {"name": "rejects an application with no credit report", "test_type": "unit",
         "given": "an intake payload with no report", "when": "the validator runs",
         "then": "it raises a missing-report error"},
        {"name": "accepts a complete payload", "test_type": "integration",
         "given": "a complete intake payload", "when": "the validator runs",
         "then": "the application is persisted"},
    ],
    "requirement_ids": ["R1"], "evidence_utterances": [5],
}


def test_every_format_is_offered_to_the_browser() -> None:
    keys = [choice["key"] for choice in formats.format_choices()]
    assert keys == ["user_story", "bdd", "tdd", "job_story", "technical"]
    assert all(choice["label"] and choice["description"] and choice["criteria_label"]
               for choice in formats.format_choices())


@pytest.mark.parametrize("story_format,story", [
    ("user_story", ROLE_STORY),
    ("bdd", BDD_STORY),
    ("tdd", TDD_STORY),
    ("job_story", JOB_STORY),
    ("technical", JOB_STORY),
])
def test_each_format_generates_a_traceable_package(tmp_path, story_format, story) -> None:
    store, session_id = _session(tmp_path)
    service = StoryService(store, MockProvider([_response(story)]),
                           DeliveryRepository(store))

    result = service.generate(session_id, story_format=story_format)

    package = result["package"]
    assert package["format"] == story_format
    generated = package["stories"][0]
    assert generated["requirement_ids"] == ["R1"]
    assert generated["evidence_utterances"] == [5]
    assert formats.story_narrative(generated, story_format)
    assert generated["acceptance_criteria"][0]["id"].startswith("US")
    # The chosen format is remembered as the session's default.
    assert store.load_settings(session_id)["story_format"] == story_format


def test_role_free_formats_do_not_demand_a_persona(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    service = StoryService(store, MockProvider([_response(JOB_STORY)]),
                           DeliveryRepository(store))

    package = service.generate(session_id, story_format="job_story")["package"]

    story = package["stories"][0]
    assert story["as_a"] == ""
    assert story["narrative"].startswith("When month-end volume doubles")
    validate_package(package)


def test_user_story_format_still_requires_the_role_sentence() -> None:
    """A job story offered under the user-story format has no valid content."""
    with pytest.raises(DeliveryValidationError, match="no valid stories"):
        build_package(_response(JOB_STORY), title="Backlog", requirement_ids={"R1"},
                      utterance_ids={5}, story_format="user_story")


def test_one_bad_story_is_dropped_without_losing_the_rest() -> None:
    response = _response(ROLE_STORY)
    response["stories"].append({**JOB_STORY, "id": "US2", "narrative": ""})

    package, problems = build_package(
        response, title="Backlog", requirement_ids={"R1"}, utterance_ids={5},
        story_format="user_story")

    assert [story["title"] for story in package["stories"]] == [ROLE_STORY["title"]]
    assert "user story sentence" in problems[0]


def test_a_missing_narrative_is_derived_from_the_role_sentence() -> None:
    package, _problems = build_package(
        _response(ROLE_STORY), title="Backlog", requirement_ids={"R1"},
        utterance_ids={5}, story_format="user_story")

    assert package["stories"][0]["narrative"] == (
        "As a loan operations analyst, I want website applications captured "
        "automatically, so that applicant details are not re-keyed.")


def test_tdd_criteria_carry_a_name_and_a_validated_test_type() -> None:
    package, _problems = build_package(
        _response(TDD_STORY), title="Backlog", requirement_ids={"R1"},
        utterance_ids={5}, story_format="tdd")

    criteria = package["stories"][0]["acceptance_criteria"]
    assert [c["test_type"] for c in criteria] == ["unit", "integration"]
    assert criteria[0]["name"] == "rejects an application with no credit report"
    assert formats.criterion_line(criteria[0], formats.resolve("tdd")).startswith(
        "[unit] Test: rejects an application with no credit report — Given ")


def test_an_unknown_test_type_falls_back_rather_than_dropping_the_test() -> None:
    story = {**TDD_STORY, "acceptance_criteria": [
        {**TDD_STORY["acceptance_criteria"][0], "test_type": "chaos-monkey"},
    ]}

    package, _problems = build_package(
        _response(story), title="Backlog", requirement_ids={"R1"},
        utterance_ids={5}, story_format="tdd")

    assert package["stories"][0]["acceptance_criteria"][0]["test_type"] == "unit"


def test_switching_format_regenerates_instead_of_reusing_the_old_shape(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    repo = DeliveryRepository(store)
    provider = MockProvider([_response(ROLE_STORY), _response(TDD_STORY)])
    service = StoryService(store, provider, repo)

    service.generate(session_id, story_format="user_story")
    service.generate(session_id, story_format="tdd")

    # The second call must not be handed a user-story package as its "previous"
    # anchor, or it would try to preserve IDs across incompatible shapes.
    assert provider.calls[1]["user"].count('"previous_delivery_package": {}') == 1
    assert repo.load(session_id)["format"] == "tdd"


def test_bdd_backlog_exports_name_their_scenarios(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    repo = DeliveryRepository(store)
    StoryService(store, MockProvider([_response(BDD_STORY)]), repo).generate(
        session_id, story_format="bdd")
    package = repo.load(session_id)

    document = build_stories_docx(package, store.load_session(session_id))
    text = "\n".join(p.text for p in document.paragraphs)
    headers = [cell.text for table in document.tables for cell in table.rows[0].cells]
    rows = list(csv.reader(io.StringIO(stories_csv(package))))

    assert "BDD scenarios" in text
    assert "Scenarios" in text
    assert "Scenario" in headers
    assert "Scenario: Auto-approval below the threshold" in rows[2][4]


def test_tdd_backlog_word_export_shows_the_test_specification(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    repo = DeliveryRepository(store)
    StoryService(store, MockProvider([_response(TDD_STORY)]), repo).generate(
        session_id, story_format="tdd")

    document = build_stories_docx(repo.load(session_id), store.load_session(session_id))

    text = "\n".join(p.text for p in document.paragraphs)
    cells = [cell.text for table in document.tables
             for row in table.rows for cell in row.cells]
    assert "Test specification" in text
    assert "Test-first (TDD)" in text
    assert "unit" in cells and "integration" in cells


def test_editing_the_actor_refreshes_the_stale_story_sentence(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    repo = DeliveryRepository(store)
    service = StoryService(store, MockProvider([_response(ROLE_STORY)]), repo)
    service.generate(session_id, story_format="user_story")

    package = service.update_story(session_id, "US1", {"as_a": "branch officer"})

    assert package["stories"][0]["narrative"].startswith("As a branch officer, I want")


def test_criteria_edits_keep_the_format_specific_fields(tmp_path) -> None:
    store, session_id = _session(tmp_path)
    repo = DeliveryRepository(store)
    service = StoryService(store, MockProvider([_response(TDD_STORY)]), repo)
    service.generate(session_id, story_format="tdd")

    package = service.update_story(session_id, "US1", {"acceptance_criteria": [
        {"name": "rejects an expired report", "test_type": "acceptance",
         "given": "an expired credit report", "when": "the validator runs",
         "then": "it raises a stale-report error"},
    ]})

    criterion = package["stories"][0]["acceptance_criteria"][0]
    assert criterion["test_type"] == "acceptance"
    assert criterion["name"] == "rejects an expired report"


def test_an_unknown_format_falls_back_to_the_default() -> None:
    assert formats.resolve("waterfall").key == formats.DEFAULT_FORMAT
    assert formats.resolve(None).key == formats.DEFAULT_FORMAT
    package, _problems = build_package(
        _response(ROLE_STORY), title="Backlog", requirement_ids={"R1"},
        utterance_ids={5}, story_format="waterfall")
    assert package["format"] == "user_story"


def test_a_story_with_no_sentence_at_all_is_rejected() -> None:
    with pytest.raises(DeliveryValidationError, match="no valid stories"):
        build_package(_response({**JOB_STORY, "narrative": ""}), title="Backlog",
                      requirement_ids={"R1"}, utterance_ids={5},
                      story_format="job_story")

    # And the same rule holds on the way back out of an analyst edit.
    with pytest.raises(DeliveryValidationError, match="no narrative"):
        validate_package({
            "version": 1, "format": "job_story", "epics": [_epic()],
            "stories": [{**JOB_STORY, "narrative": "", "as_a": "", "i_want": "",
                         "so_that": "",
                         "acceptance_criteria": [
                             {"id": "US1-AC1", **{k: v for k, v in
                                                  JOB_STORY["acceptance_criteria"][0].items()}},
                         ]}],
        })
