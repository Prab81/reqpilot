"""Session persistence (docs/ARCHITECTURE.md — Session store).

The store speaks in whole documents and delegates where they are kept to a
:mod:`src.sessions.backends` backend, so the same session, analysis, and
delivery code runs against a local disk or a hosted key-value store.

Documents held per session:
    meta.json          {"id", "title", "started", "updated", "settings"}
    utterances.jsonl   one Utterance JSON per line
    overrides.jsonl    one analyst override per line
    context.jsonl      one pre-session briefing document per line
    state.json         {"rev", "state", "analyzed_through", "id_high_water"}
    brd_narrative.json the cached BRD narrative
    delivery.json      the generated backlog
    jira-mapping.json  local id -> Jira issue key

Appends flush per line so a crash loses at most the line being written; whole
documents are replaced atomically so readers never see a torn file
(TS-011-01).
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.intelligence.state import Utterance, empty_state
from src.sessions.backends import (
    FileBackend,
    StorageBackend,
    StorageError,
    json_lines,
)
from src.sessions.settings import MAX_TITLE, merge_settings, normalize_settings

# One briefing document is capped so a pasted 200-page policy PDF cannot fill
# the analysis prompt; the analyst can add several documents instead.
MAX_CONTEXT_CHARS = 40_000

META = "meta.json"
STATE = "state.json"
UTTERANCES = "utterances.jsonl"
OVERRIDES = "overrides.jsonl"
CONTEXT = "context.jsonl"

_SESSION_ID = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9_-])?")
_ARTIFACT_NAME = re.compile(r"[a-z0-9_-]+\.json")


class SessionStore:
    def __init__(self, data_dir: Path | str | None = None, *,
                 backend: StorageBackend | None = None) -> None:
        if backend is None:
            if data_dir is None:
                raise ValueError("provide a data directory or a storage backend")
            backend = FileBackend(data_dir)
        self.backend = backend
        self._lock = threading.RLock()
        # Retained for the local build, where exports and diagnostics still
        # address session files by path.
        self.data_dir = getattr(backend, "data_dir", None)
        self.sessions_dir = getattr(backend, "sessions_dir", None)

    # -- session lifecycle -------------------------------------------------

    def create_session(self, title: str = "",
                       settings: dict[str, Any] | None = None) -> str:
        with self._lock:
            while True:
                sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
                try:
                    self.backend.create(sid)
                except FileExistsError:
                    continue
                break
            now = datetime.now(timezone.utc).isoformat()
            meta = {
                "id": sid,
                "title": (title if isinstance(title, str) else str(title))[:MAX_TITLE],
                "started": now,
                "updated": now,
                "settings": normalize_settings(settings),
            }
            self._write_json(sid, META, meta)
        return sid

    def session_id(self, session_id: str) -> str:
        """Validate an id from a URL and confirm the session exists."""
        # Session ids come from URLs — refuse anything path-like.
        if (not isinstance(session_id, str) or ".." in session_id
                or not _SESSION_ID.fullmatch(session_id)):
            raise ValueError(f"invalid session id {session_id!r}")
        if not self.backend.exists(session_id):
            raise KeyError(f"unknown session {session_id!r}")
        return session_id

    def session_dir(self, session_id: str) -> Path:
        """The on-disk session directory. Filesystem deployments only."""
        self.session_id(session_id)
        path = getattr(self.backend, "path", None)
        if path is None:
            raise StorageError("this deployment does not store sessions on disk")
        return path(session_id)

    def scratch_dir(self, session_id: str) -> Path:
        """A writable directory for transient export files.

        Generated documents are streamed straight back to the browser, so they
        need somewhere to be written but nowhere to be kept. On a hosted
        deployment that is the instance's temp space, not the session store.
        """
        self.session_id(session_id)
        path = getattr(self.backend, "path", None)
        if path is not None:
            target = path(session_id) / "exports"
        else:
            import tempfile

            target = Path(tempfile.gettempdir()) / "reqpilot-exports" / session_id
        target.mkdir(parents=True, exist_ok=True)
        return target

    # -- metadata and settings -----------------------------------------------

    def load_meta(self, session_id: str) -> dict[str, Any]:
        """Full meta record, with settings normalized for older sessions."""
        meta = self._read_json(session_id, META) or {}
        meta.setdefault("id", session_id)
        meta.setdefault("title", "")
        meta.setdefault("started", "")
        meta["settings"] = normalize_settings(meta.get("settings"))
        meta.setdefault("updated", meta.get("started", ""))
        return meta

    def update_meta(self, session_id: str, *, title: str | None = None,
                    settings_patch: dict[str, Any] | None = None) -> dict[str, Any]:
        """Rename a session and/or merge a settings patch; returns the new meta."""
        with self._lock:
            meta = self.load_meta(session_id)
            if title is not None:
                meta["title"] = " ".join(str(title).split())[:MAX_TITLE]
            if settings_patch is not None:
                meta["settings"] = merge_settings(meta["settings"], settings_patch)
            meta["updated"] = datetime.now(timezone.utc).isoformat()
            self._write_json(session_id, META, meta)
        return meta

    def load_settings(self, session_id: str) -> dict[str, Any]:
        return self.load_meta(session_id)["settings"]

    def write_session_json(self, session_id: str, name: str,
                           document: dict[str, Any]) -> None:
        """Atomically store one derived artifact (a cached BRD narrative)."""
        self._write_json(session_id, _artifact(name), document)

    def read_session_json(self, session_id: str, name: str) -> dict[str, Any] | None:
        """The stored artifact, or None when absent or unreadable."""
        return self._read_json(session_id, _artifact(name))

    def delete_session(self, session_id: str) -> None:
        """Remove a session and everything under it."""
        with self._lock:
            self.session_id(session_id)
            self.backend.delete(session_id)

    # -- pre-session context ---------------------------------------------------

    def append_context_document(self, session_id: str,
                                document: dict[str, Any]) -> dict[str, Any]:
        """Store one briefing document used to seed baseline requirements."""
        if not isinstance(document, dict):
            raise TypeError("context document must be an object")
        text = str(document.get("text", ""))
        if not text.strip():
            raise ValueError("context document text must not be empty")
        with self._lock:
            existing = self.load_context_documents(session_id)
            record = {
                "id": f"C{len(existing) + 1}",
                "name": " ".join(str(document.get("name", "")).split())[:200] or "Untitled",
                "kind": str(document.get("kind", "document"))[:40],
                "text": text[:MAX_CONTEXT_CHARS],
                "added": datetime.now(timezone.utc).isoformat(),
            }
            self._append_jsonl(session_id, CONTEXT, record)
        return record

    def load_context_documents(self, session_id: str) -> list[dict[str, Any]]:
        return self._read_jsonl(session_id, CONTEXT)

    def delete_context_document(self, session_id: str, document_id: str) -> None:
        """Rewrite the context log without one document (analyst removed it)."""
        with self._lock:
            kept = [d for d in self.load_context_documents(session_id)
                    if d.get("id") != document_id]
            self._write_jsonl(session_id, CONTEXT, kept)

    # -- utterances ----------------------------------------------------------

    def append_utterance(self, session_id: str, utterance: Utterance) -> None:
        if not isinstance(utterance, Utterance):
            raise TypeError("utterance must be an Utterance")
        with self._lock:
            self._append_jsonl(session_id, UTTERANCES, utterance.to_json())

    def load_utterances(self, session_id: str) -> list[Utterance]:
        return [Utterance.from_json(d) for d in self._read_jsonl(session_id, UTTERANCES)]

    def transcript_cursor(self, session_id: str) -> tuple[int, float]:
        """(next utterance id, elapsed seconds) for resuming a saved session.

        A workshop that spans several sittings must keep one continuous
        transcript: a resumed capture continues the id sequence and the session
        clock instead of restarting both at zero and colliding with the
        evidence references already recorded in the canvas.
        """
        records = self._read_jsonl(session_id, UTTERANCES)
        next_id = 1 + max((int(r.get("id", 0)) for r in records
                           if isinstance(r.get("id"), int)), default=0)
        elapsed = max((float(r.get("t1", 0.0)) for r in records
                       if isinstance(r.get("t1", None), (int, float))), default=0.0)
        return next_id, elapsed

    # -- state snapshots -----------------------------------------------------

    def snapshot_state(self, session_id: str, state: dict[str, Any], rev: int,
                       analyzed_through: int | None = None,
                       id_high_water: dict[str, int] | None = None) -> None:
        if not isinstance(state, dict):
            raise TypeError("state must be an object")
        if isinstance(rev, bool) or not isinstance(rev, int) or rev < 0:
            raise ValueError("rev must be a non-negative integer")
        with self._lock:
            existing = self._read_json(session_id, STATE) or {}
            doc: dict[str, Any] = {"rev": rev, "state": state}
            watermark = (analyzed_through if analyzed_through is not None
                         else existing.get("analyzed_through"))
            counters = (id_high_water if id_high_water is not None
                        else existing.get("id_high_water"))
            if isinstance(watermark, int) and not isinstance(watermark, bool):
                doc["analyzed_through"] = watermark
            if isinstance(counters, dict):
                doc["id_high_water"] = counters
            self._write_json(session_id, STATE, doc)

    def load_state(self, session_id: str) -> tuple[dict[str, Any], int]:
        """Return (state, rev); (empty_state(), 0) when no snapshot exists yet."""
        doc = self._read_json(session_id, STATE)
        if doc is None:
            return empty_state(), 0
        return doc["state"], int(doc["rev"])

    def load_analysis_watermark(self, session_id: str) -> int:
        """Highest utterance included in the latest state, or -1 for old snapshots."""
        doc = self._read_json(session_id, STATE) or {}
        value = doc.get("analyzed_through", -1)
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    def load_id_high_water(self, session_id: str) -> dict[str, int]:
        """Persisted next-ID guards used to avoid reusing retired item IDs."""
        value = (self._read_json(session_id, STATE) or {}).get("id_high_water", {})
        if not isinstance(value, dict):
            return {}
        return {str(key): number for key, number in value.items()
                if isinstance(number, int) and not isinstance(number, bool) and number >= 0}

    # -- overrides -------------------------------------------------------------

    def append_override(self, session_id: str, override: dict[str, Any]) -> None:
        if not isinstance(override, dict):
            raise TypeError("override must be an object")
        with self._lock:
            self._append_jsonl(session_id, OVERRIDES, dict(override))

    def load_overrides(self, session_id: str) -> list[dict[str, Any]]:
        return self._read_jsonl(session_id, OVERRIDES)

    # -- listing / loading -------------------------------------------------------

    def list_sessions(self) -> list[dict[str, Any]]:
        """History-page summaries, newest first.

        Reads go straight to the backend: the ids come from its own index, so
        they need no validation, and re-checking existence for every document
        would cost the history page four extra round trips per session against
        a network-backed store.
        """
        out: list[dict[str, Any]] = []
        for session_id in self.backend.session_ids():
            meta = _as_json(self.backend.read(session_id, META))
            if meta is None:
                continue  # a session whose creation did not finish
            settings = normalize_settings(meta.get("settings"))
            utterances = json_lines(self.backend.read(session_id, UTTERANCES))
            duration = max((u.get("t1", 0.0) for u in utterances), default=0.0)
            snapshot = (_as_json(self.backend.read(session_id, STATE)) or {}).get("state", {})
            if not isinstance(snapshot, dict):
                snapshot = {}
            out.append({
                "id": meta.get("id", session_id),
                "title": meta.get("title", "") or snapshot.get("title", ""),
                "started": meta.get("started", ""),
                "updated": meta.get("updated", meta.get("started", "")),
                "duration": duration,
                "utterance_count": len(utterances),
                "requirement_count": len(snapshot.get("requirements", []) or []),
                "open_question_count": len([
                    q for q in (snapshot.get("open_questions", []) or [])
                    if isinstance(q, dict) and q.get("status") in {"suggested", "asked"}
                ]),
                "tags": settings["tags"],
                "status": settings["status"],
                "platform": settings["platform"],
                "analysis_depth": settings["analysis_depth"],
                "story_format": settings["story_format"],
                "has_context": bool(json_lines(self.backend.read(session_id, CONTEXT))),
            })
        return out

    def load_session(self, session_id: str) -> dict[str, Any]:
        """Full session: meta, settings, context, utterances, state+rev, overrides."""
        meta = self.load_meta(session_id)
        state, rev = self.load_state(session_id)
        return {
            "id": session_id,
            "meta": meta,
            "settings": meta["settings"],
            "context": self.load_context_documents(session_id),
            "utterances": self.load_utterances(session_id),
            "state": state,
            "rev": rev,
            "overrides": self.load_overrides(session_id),
        }

    # -- document helpers -----------------------------------------------------

    def _read_json(self, session_id: str, name: str) -> dict[str, Any] | None:
        self.session_id(session_id)
        return _as_json(self.backend.read(session_id, name))

    def _write_json(self, session_id: str, name: str, document: dict[str, Any]) -> None:
        self.backend.write(session_id, name,
                           json.dumps(document, ensure_ascii=False, indent=2))

    def _read_jsonl(self, session_id: str, name: str) -> list[dict[str, Any]]:
        self.session_id(session_id)
        return json_lines(self.backend.read(session_id, name))

    def _append_jsonl(self, session_id: str, name: str, record: dict[str, Any]) -> None:
        self.session_id(session_id)
        self.backend.append(session_id, name, json.dumps(record, ensure_ascii=False))

    def _write_jsonl(self, session_id: str, name: str,
                     records: list[dict[str, Any]]) -> None:
        body = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        self.backend.write(session_id, name, body)


def _as_json(text: str | None) -> dict[str, Any] | None:
    """Parse one stored document, treating unreadable content as absent."""
    if text is None:
        return None
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        return None
    return document if isinstance(document, dict) else None


def _artifact(name: str) -> str:
    if not _ARTIFACT_NAME.fullmatch(name):
        raise ValueError(f"invalid artifact name {name!r}")
    return name
