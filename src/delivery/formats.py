"""Story formats — one backlog model, several ways of writing it down.

Teams disagree about how a backlog item should read. A business-facing team
wants "As a... I want... so that...", a BDD team wants scenarios, an engineering
team wants a test-first specification, and an enabler story has no user at all.
Rather than model each of those separately, ReqPilot keeps one story shape and
lets the format decide two things:

- ``narrative`` — the sentence at the top of the story;
- how the Given/When/Then criteria are labelled and rendered.

Every format therefore stays traceable to the same requirements and utterances,
and a session can be re-generated in a different format without losing that
link. Only the prompt, the narrative, and the rendering change.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TEST_TYPES = ("unit", "integration", "acceptance", "e2e")


@dataclass(frozen=True)
class StoryFormat:
    """How one backlog format is prompted for, validated, and rendered."""

    key: str
    label: str
    description: str
    criteria_label: str
    # "As a / I want / so that" is required only where the format is built on it.
    requires_role_fields: bool
    # Formats whose criteria are named scenarios or test cases.
    names_criteria: bool
    typed_criteria: bool
    prompt: str


FORMATS: dict[str, StoryFormat] = {
    "user_story": StoryFormat(
        key="user_story",
        label="User story",
        description="As a / I want / so that, with Given-When-Then acceptance criteria.",
        criteria_label="Acceptance criteria",
        requires_role_fields=True,
        names_criteria=False,
        typed_criteria=False,
        prompt="""Write each story in the classic user-story form.
- as_a: a specific actor from the session's own vocabulary — never "user".
- i_want: the capability, in the actor's terms.
- so_that: the business value, not a restatement of the capability.
- narrative: "As a <as_a>, I want <i_want>, so that <so_that>."
- Each acceptance criterion is a concrete Given/When/Then a tester could run.""",
    ),
    "bdd": StoryFormat(
        key="bdd",
        label="BDD scenarios",
        description="Feature and named Given-When-Then scenarios, Gherkin style.",
        criteria_label="Scenarios",
        requires_role_fields=True,
        names_criteria=True,
        typed_criteria=False,
        prompt="""Write each story as a Gherkin feature.
- Keep as_a / i_want / so_that filled in: they become the feature's "In order
  to / As a / I want" preamble.
- narrative: the feature preamble as one sentence.
- Every criterion is a SCENARIO and must carry a short "name" describing the
  behaviour it pins down ("Auto-approval below the threshold").
- Cover the happy path and the significant alternate and error paths; each
  scenario tests exactly one behaviour.""",
    ),
    "tdd": StoryFormat(
        key="tdd",
        label="Test-first (TDD)",
        description="Story plus a named, typed test specification to write first.",
        criteria_label="Test specification",
        requires_role_fields=False,
        names_criteria=True,
        typed_criteria=True,
        prompt="""Write each story as a test-first specification.
- narrative: one sentence stating the behaviour to be built.
- Every criterion is a TEST CASE and must carry:
  - "name": the test's name, phrased as the assertion it makes
    ("rejects an application with no credit report");
  - "test_type": one of unit, integration, acceptance, e2e;
  - given/when/then: the arrange, act, and assert steps.
- Order tests from the smallest unit outwards. Include the failure and
  boundary cases a developer must write before the happy path passes.
- as_a / i_want / so_that are optional here; fill them only where a real
  actor is involved.""",
    ),
    "job_story": StoryFormat(
        key="job_story",
        label="Job story",
        description="When <situation>, I want to <motivation>, so I can <outcome>.",
        criteria_label="Acceptance criteria",
        requires_role_fields=False,
        names_criteria=False,
        typed_criteria=False,
        prompt="""Write each story as a job story, which leads with the
situation rather than a persona.
- narrative: "When <situation>, I want to <motivation>, so I can <outcome>."
- The situation must be a real trigger from the session (a month-end spike, an
  incomplete application arriving), not a generic context.
- as_a / i_want / so_that are optional here; leave them empty unless the
  session genuinely named an actor.
- Each acceptance criterion is a concrete Given/When/Then.""",
    ),
    "technical": StoryFormat(
        key="technical",
        label="Technical / enabler",
        description="Implementation-oriented enabler stories with verifiable criteria.",
        criteria_label="Verification criteria",
        requires_role_fields=False,
        names_criteria=False,
        typed_criteria=False,
        prompt="""Write each story as a technical enabler.
- narrative: the technical outcome to be achieved and why the business
  requirements need it ("Expose a status webhook so the intake form can report
  progress without polling").
- Stay at the level the session supports: describe the capability and its
  constraints, never invent an architecture, library, or schema.
- Each criterion is a verifiable Given/When/Then a reviewer could check.
- as_a / i_want / so_that are optional and usually empty for enablers.""",
    ),
}

DEFAULT_FORMAT = "user_story"


def resolve(value: Any) -> StoryFormat:
    """The named format, falling back to the default for anything unknown."""
    return FORMATS.get(value if isinstance(value, str) else "", FORMATS[DEFAULT_FORMAT])


def format_choices() -> list[dict[str, str]]:
    """The picker contract handed to the browser."""
    return [{"key": spec.key, "label": spec.label, "description": spec.description,
             "criteria_label": spec.criteria_label}
            for spec in FORMATS.values()]


def role_sentence(story: dict[str, Any]) -> str:
    as_a = _text(story.get("as_a"))
    i_want = _text(story.get("i_want"))
    so_that = _text(story.get("so_that"))
    if not (as_a and i_want and so_that):
        return ""
    return f"As a {as_a}, I want {i_want}, so that {so_that}."


def story_narrative(story: dict[str, Any], story_format: Any = None) -> str:
    """The sentence shown at the top of a story, in its own format.

    Falls back to the role sentence so a package generated in one format still
    reads correctly if it is later displayed under another.
    """
    spec = resolve(story_format if story_format is not None else story.get("format"))
    narrative = _text(story.get("narrative"))
    if narrative:
        return narrative
    role = role_sentence(story)
    if role:
        return role
    return _text(story.get("title")) or spec.label


def criterion_line(criterion: dict[str, Any], spec: StoryFormat) -> str:
    """One criterion as a single readable line, labelled for its format."""
    body = (f"Given {_text(criterion.get('given'))}, "
            f"when {_text(criterion.get('when'))}, "
            f"then {_text(criterion.get('then'))}.")
    prefix = ""
    if spec.names_criteria and _text(criterion.get("name")):
        label = "Scenario" if spec.key == "bdd" else "Test"
        prefix = f"{label}: {_text(criterion.get('name'))} — "
    if spec.typed_criteria and _text(criterion.get("test_type")):
        prefix = f"[{_text(criterion.get('test_type'))}] {prefix}"
    return prefix + body


def criteria_columns(spec: StoryFormat) -> tuple[list[str], list[int]]:
    """Column headings and DXA widths for this format's criteria table."""
    if spec.typed_criteria:
        return (["ID", "Test", "Type", "Given", "When", "Then"],
                [900, 2060, 1000, 1800, 1800, 1800])
    if spec.names_criteria:
        return (["ID", "Scenario", "Given", "When", "Then"],
                [900, 2460, 2000, 2000, 2000])
    return ["ID", "Given", "When", "Then"], [1100, 2760, 2740, 2760]


def criteria_row(criterion: dict[str, Any], spec: StoryFormat) -> list[str]:
    base = [_text(criterion.get("given")), _text(criterion.get("when")),
            _text(criterion.get("then"))]
    row = [str(criterion.get("id", ""))]
    if spec.names_criteria:
        row.append(_text(criterion.get("name")))
    if spec.typed_criteria:
        row.append(_text(criterion.get("test_type")))
    return row + base


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
