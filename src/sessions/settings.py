"""Per-session analysis settings (docs/ARCHITECTURE.md — Session settings).

Settings shape the whole pipeline: how deeply the model probes, which delivery
platform constrains the requirements, and which story format the backlog is
generated in. They are stored inside meta.json so a reopened session resumes
with the same analysis behaviour it was captured under.
"""
from __future__ import annotations

from typing import Any

# How far the analysis is allowed to drill into a requirement. The workshop
# feedback that motivated this: a one-hour session must not produce dozens of
# minute questions, so "balanced" is the default and "detailed" is opt-in.
ANALYSIS_DEPTHS: dict[str, str] = {
    "high_level": "high level",
    "balanced": "balanced",
    "detailed": "detailed",
}
DEFAULT_DEPTH = "balanced"

# What the elicitation should keep its attention on. Integration detail is
# valuable but crowds out business intent when a business user is in the room.
ANALYSIS_FOCUSES: dict[str, str] = {
    "functional": "functional",
    "functional_integration": "functional and integration",
    "process": "process and operating model",
}
DEFAULT_FOCUS = "functional"

STORY_FORMATS = ("user_story", "bdd", "tdd", "job_story", "technical")
DEFAULT_STORY_FORMAT = "user_story"

SESSION_STATUSES = ("new", "recording", "paused", "stopped")
DEFAULT_STATUS = "new"

MAX_TITLE = 200
MAX_TAG = 40
MAX_TAGS = 12
MAX_PLATFORM = 80
MAX_NOTES = 4000


def default_settings() -> dict[str, Any]:
    return {
        "analysis_depth": DEFAULT_DEPTH,
        "analysis_focus": DEFAULT_FOCUS,
        "platform": "",
        "platform_notes": "",
        "story_format": DEFAULT_STORY_FORMAT,
        "tags": [],
        "status": DEFAULT_STATUS,
    }


def _clean_tags(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    tags: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        tag = " ".join(item.split())[:MAX_TAG]
        if tag and tag.casefold() not in {t.casefold() for t in tags}:
            tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags


def _clean_text(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def normalize_settings(value: Any) -> dict[str, Any]:
    """Coerce any stored or submitted settings object into the full contract."""
    settings = default_settings()
    if not isinstance(value, dict):
        return settings
    if value.get("analysis_depth") in ANALYSIS_DEPTHS:
        settings["analysis_depth"] = value["analysis_depth"]
    if value.get("analysis_focus") in ANALYSIS_FOCUSES:
        settings["analysis_focus"] = value["analysis_focus"]
    if value.get("story_format") in STORY_FORMATS:
        settings["story_format"] = value["story_format"]
    if value.get("status") in SESSION_STATUSES:
        settings["status"] = value["status"]
    settings["platform"] = _clean_text(value.get("platform"), MAX_PLATFORM)
    # Notes keep their line breaks: they are pasted capability constraints.
    notes = value.get("platform_notes")
    if isinstance(notes, str):
        settings["platform_notes"] = notes.strip()[:MAX_NOTES]
    settings["tags"] = _clean_tags(value.get("tags"))
    return settings


def merge_settings(current: Any, patch: Any) -> dict[str, Any]:
    """Apply only the keys present in `patch` over the current settings."""
    merged = normalize_settings(current)
    if not isinstance(patch, dict):
        return merged
    supplied = {key: patch[key] for key in merged if key in patch}
    if not supplied:
        return merged
    merged.update(normalize_settings({**merged, **supplied}))
    return merged


def depth_guidance(settings: dict[str, Any]) -> str:
    """Prompt fragment describing how granular the analysis should be."""
    depth = settings.get("analysis_depth", DEFAULT_DEPTH)
    if depth == "high_level":
        return (
            "DEPTH: HIGH LEVEL. Capture requirements at the level of business "
            "capabilities and outcomes. At most one clarifying question per "
            "requirement, and only where the answer would change scope or "
            "feasibility. Never ask about field-level data, screen behaviour, "
            "or individual error messages."
        )
    if depth == "detailed":
        return (
            "DEPTH: DETAILED. Decompose requirements to the level of individual "
            "business rules, data attributes, and exception paths. Up to four "
            "clarifying questions per requirement. Still refuse pure minutiae "
            "the stakeholders have not signalled they care about."
        )
    return (
        "DEPTH: BALANCED (default). Keep requirements and questions at a "
        "functional, medium depth: enough for a delivery team to estimate and "
        "for a stakeholder to confirm, without descending into field-level or "
        "screen-level minutiae. At most two clarifying questions per "
        "requirement, and only where the answer materially changes the "
        "solution. If a detail is a natural design decision rather than a "
        "business requirement, leave it out."
    )


def focus_guidance(settings: dict[str, Any]) -> str:
    focus = settings.get("analysis_focus", DEFAULT_FOCUS)
    if focus == "functional_integration":
        return (
            "FOCUS: functional requirements plus the integrations between "
            "systems — interfaces, payloads, triggers, and failure handling — "
            "expressed in business terms rather than as technical design."
        )
    if focus == "process":
        return (
            "FOCUS: the operating model — process steps, hand-offs, roles, and "
            "the differences between the current and future ways of working."
        )
    return (
        "FOCUS: functional business requirements. You may be speaking to a "
        "business user or to a business analyst describing the current and "
        "future state process; keep the vocabulary theirs. Record integration "
        "points where they are stated, but do not pull the conversation into "
        "technical design."
    )


def platform_guidance(settings: dict[str, Any]) -> str:
    """Prompt fragment constraining requirements to a delivery capability."""
    platform = str(settings.get("platform") or "").strip()
    if not platform:
        return (
            "PLATFORM: none specified. Do not speculate about implementation "
            "technology or raise platform-fit concerns."
        )
    notes = str(settings.get("platform_notes") or "").strip()
    lines = [
        f"PLATFORM: the solution must be delivered on {platform}. Assess every "
        f"requirement against what {platform} can reasonably offer.",
        f"- When a requirement cannot be met by {platform} out of the box, or "
        "would need a bespoke extension, raise it as a gap with category "
        f"\"platform\" naming the specific {platform} capability in tension.",
        "- When you cannot tell whether the platform supports it, raise an open "
        "question with category \"platform\" instead of guessing.",
        "- Never invent platform features or version numbers.",
    ]
    if notes:
        lines.append(
            "Known capability constraints supplied by the analyst — treat these "
            "as authoritative:\n" + notes
        )
    return "\n".join(lines)
