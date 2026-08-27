"""Reviewable prompt contract for Phase-Delivery story generation.

One system prompt states what is true of every backlog — traceability, no
invention, stable IDs — and the chosen :mod:`src.delivery.formats` spec
supplies the paragraph describing how that backlog should be written down.
"""
from __future__ import annotations

import json
from typing import Any

from src.delivery import formats
from src.intelligence.state import Utterance, mmss

BASE_SCHEMA = """{
  "title": "delivery package title",
  "epics": [{
    "id": "E1", "title": "short outcome-oriented title",
    "description": "business outcome and scope",
    "requirement_ids": ["R1"], "evidence_utterances": [1]
  }],
  "stories": [{
    "id": "US1", "epic_id": "E1", "title": "short deliverable title",
    "narrative": "the story sentence in the requested format",
    "as_a": "specific actor", "i_want": "capability", "so_that": "business value",
    "acceptance_criteria": [%s],
    "requirement_ids": ["R1"], "evidence_utterances": [1]
  }]
}"""

_PLAIN_CRITERION = '{"given": "precondition", "when": "action", "then": "observable result"}'
_NAMED_CRITERION = ('{"name": "short behaviour name", "given": "precondition", '
                    '"when": "action", "then": "observable result"}')
_TYPED_CRITERION = ('{"name": "the assertion the test makes", "test_type": '
                    '"unit|integration|acceptance|e2e", "given": "arrange", '
                    '"when": "act", "then": "assert"}')

# Kept as a module constant so callers that do not care about formats — and the
# tests that pin the default contract — still have one importable schema hint.
STORY_SCHEMA_HINT = BASE_SCHEMA % _PLAIN_CRITERION

SYSTEM_BASE = """You are a senior business analyst decomposing approved workshop findings into delivery-ready work.
Generate a small set of cohesive epics and independently testable stories. Do not invent policy, numbers, systems,
actors, or decisions. Use only requirement IDs and utterance IDs present in the input. Preserve the IDs of
semantically unchanged epics, stories, and acceptance criteria from the previous package. Keep conflicts and
unresolved questions out of acceptance criteria; phrase them as assumptions only when explicitly resolved.
Every story carries the requirement IDs it delivers and the utterance IDs that evidence it — a story that traces
to nothing does not belong in the backlog."""


def schema_hint(story_format: Any = None) -> str:
    """The JSON schema hint for one format's criteria shape."""
    spec = formats.resolve(story_format)
    if spec.typed_criteria:
        return BASE_SCHEMA % _TYPED_CRITERION
    if spec.names_criteria:
        return BASE_SCHEMA % _NAMED_CRITERION
    return BASE_SCHEMA % _PLAIN_CRITERION


def build_story_prompt(
    state: dict[str, Any], utterances: list[Utterance],
    previous: dict[str, Any] | None = None,
    *, story_format: Any = None,
) -> tuple[str, str]:
    spec = formats.resolve(story_format)
    system = "\n\n".join([
        SYSTEM_BASE,
        f"## Output format — {spec.label}\n{spec.prompt}",
    ])
    transcript = [
        {"id": u.id, "timestamp": mmss(u.t0), "text": u.text}
        for u in utterances
    ]
    payload = {
        "session_state": state,
        "transcript_evidence": transcript,
        "previous_delivery_package": previous or {},
    }
    return system, "Create the delivery package from this source JSON:\n" + json.dumps(
        payload, ensure_ascii=False)
