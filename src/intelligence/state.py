"""Validated session-state contract shared by the engine, store, and UI."""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Utterance:
    """One finalized speech segment; times are session-relative seconds."""

    id: int
    t0: float
    t1: float
    text: str

    def __post_init__(self) -> None:
        if isinstance(self.id, bool) or not isinstance(self.id, int) or self.id < 0:
            raise ValueError("utterance id must be a non-negative integer")
        if not _finite_number(self.t0) or not _finite_number(self.t1):
            raise ValueError("utterance times must be finite numbers")
        if self.t0 < 0 or self.t1 < self.t0:
            raise ValueError("utterance times must satisfy 0 <= t0 <= t1")
        if not isinstance(self.text, str):
            raise TypeError("utterance text must be a string")

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(d: dict[str, Any]) -> "Utterance":
        if not isinstance(d, dict):
            raise TypeError("utterance record must be an object")
        return Utterance(id=d["id"], t0=d["t0"], t1=d["t1"], text=d["text"])


def _finite_number(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(float(value)))


def mmss(seconds: float) -> str:
    """Format session-relative seconds as ``mm:ss``."""
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


REQUIREMENT_STATUSES = {"captured", "clarifying", "confirmed"}
# Where a requirement came from. Baseline requirements are seeded from the
# briefing documents uploaded before the workshop and carry no transcript
# evidence until the room confirms them.
REQUIREMENT_SOURCES = {"transcript", "context"}
REQUIREMENT_CATEGORIES = {
    "business", "stakeholder", "functional", "data", "nfr", "business_rule",
    "integration", "transition",
}
QUESTION_STATUSES = {"suggested", "asked", "answered", "parked"}
QUESTION_CATEGORIES = {
    "actors", "data", "volumes", "exceptions", "nfr", "acceptance", "process",
    "scope", "platform", "general",
}
GAP_CATEGORIES = {
    "actors", "definitions", "nfr", "edge_cases", "conflict", "platform",
    "data", "risk",
}
# "swimlane" is the cross-functional process map: lanes are Mermaid subgraphs,
# one per actor, and `lanes` names them for the document renderers.
DIAGRAM_KINDS = {"flowchart", "process", "swimlane"}
DIAGRAM_PHASES = {"as_is", "to_be", "other"}
METRIC_KINDS = {"bar", "pie"}
MAX_LANES = 8

STATE_LIST_KEYS = (
    "requirements", "decisions", "open_questions", "diagrams", "metrics", "gaps",
)
ID_PREFIXES = {
    "requirements": "R", "decisions": "D", "open_questions": "Q",
    "diagrams": "G", "metrics": "M", "gaps": "X",
}


def empty_state() -> dict[str, Any]:
    return {
        "title": "", "summary": [], "requirements": [], "decisions": [],
        "open_questions": [], "diagrams": [], "metrics": [], "gaps": [],
    }


def _evidence(value: Any, key: str, item_id: str, problems: list[str]) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append(f"{key}/{item_id}: 'evidence_utterances' must be a list; reset")
        return []
    result: list[int] = []
    for utterance_id in value:
        if (isinstance(utterance_id, bool) or not isinstance(utterance_id, int)
                or utterance_id < 0):
            problems.append(f"{key}/{item_id}: invalid evidence utterance {utterance_id!r} dropped")
        elif utterance_id not in result:
            result.append(utterance_id)
    return result


_LANE_TITLE = re.compile(r'subgraph\s+[A-Za-z][A-Za-z0-9_]*\["([^"\r\n]*)"\]')


def _lanes(value: Any, mermaid: str) -> list[str]:
    """Lane names for a swimlane diagram, preferring the ones actually drawn."""
    drawn = [name.strip() for name in _LANE_TITLE.findall(mermaid) if name.strip()]
    if drawn:
        return drawn[:MAX_LANES]
    if not isinstance(value, list):
        return []
    named: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip() and item.strip() not in named:
            named.append(item.strip()[:80])
    return named[:MAX_LANES]


_NODE = r'[A-Za-z][A-Za-z0-9_]*(?:\["[^"\r\n]*"\]|\{"[^"\r\n]*"\})?'
_MERMAID_LINE = re.compile(rf"(?:{_NODE})(?:\s*-->\s*(?:\|\"[^\"\r\n]*\"\|\s*)?(?:{_NODE}))?")
# `subgraph` is the only structural keyword in the allow-list: it is how a
# swimlane is drawn, and unlike style/click/linkStyle it carries no script,
# link, or CSS payload. Its title is quoted and its id is a bare identifier,
# so nothing outside the flowchart grammar can reach the renderer.
_SUBGRAPH_LINE = re.compile(r'subgraph\s+[A-Za-z][A-Za-z0-9_]*\["[^"\r\n]*"\]')
_END_LINE = re.compile(r"end")
_HEADER_LINE = re.compile(r"flowchart (?:TD|LR)")
_FORBIDDEN_MERMAID = re.compile(
    r"\b(?:style|classDef|class|click|linkStyle|href|javascript)\b"
    r"|%%|<\s*/?\s*[A-Za-z]|`",
    re.I,
)
_UNSAFE_MERMAID = re.compile(
    r"\b(?:style|classDef|class|click|linkStyle)\b|%%|;", re.I)
_PLAIN_EDGE_LABEL = re.compile(r"(?<=-->)\s*\|([^|\"\r\n]+)\|\s*")
_PLAIN_NODE_LABEL = re.compile(
    r"\b([A-Za-z][A-Za-z0-9_]*)\s*([\[{(])"
    r"([A-Za-z0-9 ,.?!&/()'_-]+)([\]})])"
)
_QUOTED_ROUND_NODE = re.compile(r'\b([A-Za-z][A-Za-z0-9_]*)\s*\("([^"\r\n]*)"\)')
_NODE_ONLY = re.compile(_NODE)
# Accepts `subgraph Customer`, `subgraph "Customer"`, and `subgraph L1[Customer]`
# — all three are common provider spellings of one swimlane.
_LOOSE_SUBGRAPH = re.compile(
    r'\Asubgraph\b\s*(?:([A-Za-z][A-Za-z0-9_]*)\s*)?'
    r'(?:\[\s*"?([^"\]\r\n]*)"?\s*\]|"([^"\r\n]*)"|([^\[\]"\r\n]*))\s*\Z',
    re.I,
)
MAX_LANE_DEPTH = 1


def _mermaid_body_valid(lines: list[str]) -> bool:
    """Every non-header line matches the allow-list and lanes are balanced."""
    depth = 0
    edges = 0
    for line in lines:
        if _UNSAFE_MERMAID.search(line):
            return False
        if _SUBGRAPH_LINE.fullmatch(line):
            depth += 1
            if depth > MAX_LANE_DEPTH:
                return False
            continue
        if _END_LINE.fullmatch(line):
            depth -= 1
            if depth < 0:
                return False
            continue
        if not _MERMAID_LINE.fullmatch(line):
            return False
        edges += 1
    return depth == 0 and edges > 0


def valid_mermaid(source: str) -> bool:
    """Accept only the deliberately small, safe Mermaid subset in the contract."""
    lines = [line.strip() for line in source.strip().splitlines() if line.strip()]
    if not lines or not _HEADER_LINE.fullmatch(lines[0]):
        return False
    return _mermaid_body_valid(lines[1:])


def _normalize_subgraph(line: str, counter: list[int]) -> str | None:
    """Rewrite any provider spelling of a swimlane header into the safe form."""
    match = _LOOSE_SUBGRAPH.fullmatch(line)
    if match is None:
        return None
    identifier, bracket_title, quoted_title, bare_title = match.groups()
    title = next((t.strip() for t in (bracket_title, quoted_title, bare_title)
                  if t and t.strip()), "")
    if not title and identifier:
        # `subgraph Customer` parses as an identifier with no title.
        title, identifier = identifier, ""
    if not title:
        return None
    counter[0] += 1
    lane_id = identifier if identifier and re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_]*", identifier) else f"lane{counter[0]}"
    return f'subgraph {lane_id}["{title}"]'


def normalize_mermaid(source: str) -> str | None:
    """Repair harmless provider variations, then enforce the safe subset.

    Local models commonly omit quotes around edge labels (``-->|Yes|``) and
    around swimlane titles, even when the prompt requests them. Quoting those
    does not broaden the accepted Mermaid language; the normalized result must
    still pass the same deliberately small allow-list used by
    :func:`valid_mermaid`.
    """
    if not isinstance(source, str) or _FORBIDDEN_MERMAID.search(source):
        return None
    normalized = source.replace("\r\n", "\n").replace("\r", "\n").strip()
    if normalized.startswith("```"):
        lines = normalized.splitlines()
        lines = lines[1:] if lines else []
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        normalized = "\n".join(lines).strip()
    header_match = re.match(
        r"\A(?:graph|flowchart)\s+(TD|TB|BT|LR|RL)\b", normalized, flags=re.I)
    if header_match is None:
        return None
    direction = "LR" if header_match.group(1).upper() in {"LR", "RL"} else "TD"
    normalized = f"flowchart {direction}" + normalized[header_match.end():]
    # A semicolon is accepted only as a statement separator during repair. Any
    # forbidden statement keyword was rejected above, and the rebuilt result
    # must still pass the strict line-by-line allow-list.
    normalized = "\n".join(part.strip() for part in normalized.split(";") if part.strip())

    raw_lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    if not raw_lines:
        return None
    counter = [0]
    rebuilt: list[str] = [raw_lines[0]]
    for line in raw_lines[1:]:
        if line.lower().startswith("subgraph"):
            lane = _normalize_subgraph(line, counter)
            if lane is None:
                return None
            rebuilt.append(lane)
            continue
        if _END_LINE.fullmatch(line.lower()):
            rebuilt.append("end")
            continue
        repaired = _QUOTED_ROUND_NODE.sub(
            lambda match: f'{match.group(1)}["{match.group(2)}"]', line)
        repaired = _PLAIN_NODE_LABEL.sub(
            lambda match: (
                f'{match.group(1)}{{"{match.group(3).strip()}"}}'
                if match.group(2) == "{"
                else f'{match.group(1)}["{match.group(3).strip()}"]'
            ),
            repaired,
        )
        repaired = _PLAIN_EDGE_LABEL.sub(
            lambda match: f' |"{match.group(1).strip()}"| ', repaired)
        # Expand compact chains (A --> B --> C) into the same strict one-edge-
        # per-line representation. Every token is checked against the node
        # allow-list before it is copied into the rebuilt source.
        parts = [part.strip() for part in repaired.split("-->")]
        if len(parts) <= 2:
            rebuilt.append(repaired.strip())
            continue
        left = parts[0]
        if not _NODE_ONLY.fullmatch(left):
            return None
        for part in parts[1:]:
            match = re.fullmatch(r'(?:\|("[^"\r\n]*")\|\s*)?(.+)', part)
            if match is None or not _NODE_ONLY.fullmatch(match.group(2).strip()):
                return None
            label = f" |{match.group(1)}|" if match.group(1) else ""
            right = match.group(2).strip()
            rebuilt.append(f"{left} -->{label} {right}")
            left = right
    # Keep a usable safe diagram when a provider appends one malformed edge to
    # an otherwise valid flow. Forbidden constructs already rejected the whole
    # source above; here we retain only lines that independently match the
    # allow-list. Lane markers are dropped as a pair when either half would be
    # lost, so a surviving diagram is never left with an unbalanced subgraph.
    body = _prune_to_allow_list(rebuilt[1:])
    normalized = "\n".join([rebuilt[0], *body])
    return normalized if valid_mermaid(normalized) else None


def _prune_to_allow_list(lines: list[str]) -> list[str]:
    """Drop lines outside the allow-list, keeping subgraph/end pairs balanced."""
    kept: list[str] = []
    open_lanes: list[int] = []
    for line in lines:
        if _UNSAFE_MERMAID.search(line):
            continue
        if _SUBGRAPH_LINE.fullmatch(line):
            if len(open_lanes) >= MAX_LANE_DEPTH:
                continue
            open_lanes.append(len(kept))
            kept.append(line)
            continue
        if _END_LINE.fullmatch(line):
            if not open_lanes:
                continue
            start = open_lanes.pop()
            if len(kept) == start + 1:  # an empty lane helps nobody
                kept.pop()
            else:
                kept.append(line)
            continue
        if _MERMAID_LINE.fullmatch(line):
            kept.append(line)
    while open_lanes:  # unterminated lane: close it or discard it if empty
        start = open_lanes.pop()
        if len(kept) == start + 1:
            kept.pop()
        else:
            kept.append("end")
    return kept


def validate_state(state: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Sanitize an untrusted LLM response into a complete SessionState.

    Invalid items are dropped and described in ``problems``. This function is
    intentionally non-throwing because provider output must not break a live
    session.
    """
    problems: list[str] = []
    clean = empty_state()
    if not isinstance(state, dict):
        return clean, ["state is not an object"]

    if isinstance(state.get("title"), str):
        clean["title"] = state["title"].strip()
    elif "title" in state:
        problems.append("title: expected string; reset")
    summary = state.get("summary", [])
    if isinstance(summary, list):
        clean["summary"] = [s.strip() for s in summary if isinstance(s, str) and s.strip()]
    else:
        problems.append("summary: expected list; reset")

    specs: dict[str, tuple[dict[str, type], dict[str, set[str]]]] = {
        "requirements": ({"id": str, "text": str, "status": str},
                         {"status": REQUIREMENT_STATUSES}),
        "decisions": ({"id": str, "text": str}, {}),
        "open_questions": ({"id": str, "text": str, "status": str, "category": str},
                           {"status": QUESTION_STATUSES, "category": QUESTION_CATEGORIES}),
        "diagrams": ({"id": str, "kind": str, "title": str, "mermaid": str}, {"kind": DIAGRAM_KINDS}),
        "metrics": ({"id": str, "kind": str, "title": str, "labels": list, "values": list}, {"kind": METRIC_KINDS}),
        "gaps": ({"id": str, "text": str, "category": str}, {"category": GAP_CATEGORIES}),
    }

    for key, (required, enums) in specs.items():
        source = state.get(key, [])
        if not isinstance(source, list):
            problems.append(f"{key}: expected list; reset")
            continue
        prefix = ID_PREFIXES[key]
        seen_ids: set[str] = set()
        for original in source:
            if not isinstance(original, dict):
                problems.append(f"{key}: non-object item dropped")
                continue
            item = dict(original)
            item_id = item.get("id", "?")
            bad_field = next((name for name, kind in required.items()
                              if not isinstance(item.get(name), kind)), None)
            if bad_field:
                problems.append(f"{key}/{item_id}: bad or missing '{bad_field}'")
                continue
            if not re.fullmatch(rf"{prefix}[1-9]\d*", item["id"]):
                problems.append(f"{key}/{item_id}: invalid id; item dropped")
                continue
            if item["id"] in seen_ids:
                problems.append(f"{key}/{item_id}: duplicate id; later item dropped")
                continue
            bad_enum = next((name for name, allowed in enums.items()
                             if item.get(name) not in allowed), None)
            if bad_enum:
                problems.append(f"{key}/{item_id}: invalid '{bad_enum}'")
                continue
            if "text" in item and not item["text"].strip():
                problems.append(f"{key}/{item_id}: empty text; item dropped")
                continue
            if "title" in item and not item["title"].strip():
                problems.append(f"{key}/{item_id}: empty title; item dropped")
                continue

            if key == "requirements":
                if item.get("source") not in REQUIREMENT_SOURCES:
                    item["source"] = "transcript"
                if item.get("category") not in REQUIREMENT_CATEGORIES:
                    item["category"] = "functional"
            if key == "open_questions":
                requirement_id = item.get("requirement_id")
                if requirement_id is not None and not (
                    isinstance(requirement_id, str) and re.fullmatch(r"R[1-9]\d*", requirement_id)
                ):
                    problems.append(f"{key}/{item_id}: invalid requirement_id removed")
                    item.pop("requirement_id", None)
            else:
                item["evidence_utterances"] = _evidence(
                    item.get("evidence_utterances"), key, item["id"], problems)
            if key == "metrics":
                if (not all(isinstance(label, str) and label.strip() for label in item["labels"])
                        or not all(_finite_number(value) for value in item["values"])
                        or len(item["labels"]) != len(item["values"])
                        or not item["labels"]):
                    problems.append(f"metrics/{item_id}: invalid labels/values; item dropped")
                    continue
            elif key == "diagrams":
                normalized_mermaid = normalize_mermaid(item["mermaid"])
                if normalized_mermaid is None:
                    problems.append(f"diagrams/{item_id}: invalid or unsafe Mermaid; dropped")
                    continue
                item["mermaid"] = normalized_mermaid
                if item.get("phase") not in DIAGRAM_PHASES:
                    item["phase"] = "other"
                item["lanes"] = _lanes(item.get("lanes"), item["mermaid"])

            allowed_fields = set(required)
            if key != "open_questions":
                allowed_fields.add("evidence_utterances")
            if key == "open_questions":
                allowed_fields.add("requirement_id")
            if key == "requirements":
                allowed_fields.update({"source", "category"})
            if key == "diagrams":
                allowed_fields.update({"phase", "lanes"})
            clean[key].append({name: item[name] for name in allowed_fields if name in item})
            seen_ids.add(item["id"])

    valid_requirements = {item["id"] for item in clean["requirements"]}
    for question in clean["open_questions"]:
        if question.get("requirement_id") not in valid_requirements:
            if "requirement_id" in question:
                problems.append(
                    f"open_questions/{question['id']}: unknown requirement_id removed")
                question.pop("requirement_id", None)

    return clean, problems


def stabilize_state_ids(state: dict[str, Any], previous: dict[str, Any],
                        high_water: dict[str, int] | None = None) -> list[str]:
    """Repair provider ID drift while preserving genuine new-item ordering.

    Existing IDs win. If a provider renumbers an unchanged item, exact
    normalized text/title or overlapping evidence maps it back to the prior ID.
    Remaining genuinely new items receive the next sequential ID.
    """
    repairs: list[str] = []
    requirement_id_map: dict[str, str] = {}
    for key in STATE_LIST_KEYS:
        prefix = ID_PREFIXES[key]
        prior = previous.get(key, []) if isinstance(previous.get(key, []), list) else []
        current = state[key]
        prior_by_id = {i.get("id"): i for i in prior if isinstance(i, dict)}
        used: set[str] = set()

        def normalized(item: dict[str, Any]) -> str:
            value = str(item.get("text", item.get("title", ""))).casefold()
            return re.sub(r"\W+", " ", value).strip()

        # Keep IDs that are already valid carry-overs.
        for item in current:
            if item["id"] in prior_by_id and item["id"] not in used:
                used.add(item["id"])

        for item in current:
            old_id = item["id"]
            if old_id in used and old_id in prior_by_id:
                continue
            available = [p for p in prior if p.get("id") not in used]
            match = next((p for p in available if normalized(p) == normalized(item)), None)
            if match is None:
                evidence = set(item.get("evidence_utterances", []))
                candidates = [p for p in available
                              if evidence and evidence.intersection(p.get("evidence_utterances", []))]
                if len(candidates) == 1:
                    match = candidates[0]
            if match is not None:
                item["id"] = match["id"]
                used.add(item["id"])
                repairs.append(f"{key}: repaired {old_id} to stable {item['id']}")
                if key == "requirements":
                    requirement_id_map[old_id] = item["id"]
            else:
                item["id"] = ""  # assigned below as a genuinely new item

        highest = max(
            max((int(i["id"][1:]) for i in prior
                 if isinstance(i, dict) and re.fullmatch(
                     rf"{prefix}[1-9]\d*", str(i.get("id", "")))), default=0),
            (high_water or {}).get(key, 0),
        )
        for item in current:
            if item["id"]:
                continue
            highest += 1
            while f"{prefix}{highest}" in used:
                highest += 1
            item["id"] = f"{prefix}{highest}"
            used.add(item["id"])
        if high_water is not None:
            high_water[key] = max(highest, high_water.get(key, 0))
        # Ensure question links follow repaired requirement IDs.
        if key == "requirements":
            state_ids = {item["id"] for item in current}
            for question in state["open_questions"]:
                ref = question.get("requirement_id")
                if ref in requirement_id_map:
                    question["requirement_id"] = requirement_id_map[ref]
                if question.get("requirement_id") not in state_ids:
                    question.pop("requirement_id", None)
    return repairs
