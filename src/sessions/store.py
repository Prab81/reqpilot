"""Local session persistence (docs/ARCHITECTURE.md — Session store).

Layout, all under data_dir/sessions/<session_id>/:
    meta.json          {"id", "title", "started", "settings"} (atomic replace)
    utterances.jsonl   one Utterance JSON per line          (append, flushed)
    overrides.jsonl    one override dict per line           (append, flushed)
    context.jsonl      one pre-session briefing doc per line (append, flushed)
    state.json         {"rev": int, "state": SessionState}  (atomic replace)

Appends flush per line so a crash loses at most the line being written;
state snapshots are written to a temp file and os.replace'd so readers never
see a torn file (TS-011-01).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.intelligence.state import Utterance, empty_state
from src.sessions.settings import MAX_TITLE, merge_settings, normalize_settings


# One briefing document is capped so a pasted 200-page policy PDF cannot fill
# the analysis prompt; the analyst can add several documents instead.
MAX_CONTEXT_CHARS = 40_000


class SessionStore:
    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.sessions_dir = self.data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # -- session lifecycle -------------------------------------------------

    def create_session(self, title: str = "",
                       settings: dict[str, Any] | None = None) -> str:
        with self._lock:
            while True:
                sid = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
                path = self.sessions_dir / sid
                try:
                    path.mkdir(parents=False)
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
            self._atomic_write_json(path / "meta.json", meta)
        return sid

    def session_dir(self, session_id: str) -> Path:
        # Session ids come from URLs — refuse anything path-like.
        if not isinstance(session_id, str) or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,126}[A-Za-z0-9_-])?", session_id
        ) or ".." in session_id:
            raise ValueError(f"invalid session id {session_id!r}")
        path = self.sessions_dir / session_id
        if not path.is_dir():
            raise KeyError(f"unknown session {session_id!r}")
        return path

    # -- metadata and settings -----------------------------------------------

    def load_meta(self, session_id: str) -> dict[str, Any]:
        """Full meta record, with settings normalized for older sessions."""
        path = self.session_dir(session_id) / "meta.json"
        try:
            with path.open("r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, json.JSONDecodeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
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
            self._atomic_write_json(self.session_dir(session_id) / "meta.json", meta)
        return meta

    def load_settings(self, session_id: str) -> dict[str, Any]:
        return self.load_meta(session_id)["settings"]

    def write_session_json(self, session_id: str, name: str,
                           document: dict[str, Any]) -> None:
        """Atomically store one derived artifact (a cached BRD narrative)."""
        if not re.fullmatch(r"[a-z0-9_]+\.json", name):
            raise ValueError(f"invalid artifact name {name!r}")
        with self._lock:
            self._atomic_write_json(self.session_dir(session_id) / name, document)

    def read_session_json(self, session_id: str, name: str) -> dict[str, Any] | None:
        """The stored artifact, or None when absent or unreadable."""
        if not re.fullmatch(r"[a-z0-9_]+\.json", name):
            raise ValueError(f"invalid artifact name {name!r}")
        path = self.session_dir(session_id) / name
        if not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8") as fh:
                document = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
        return document if isinstance(document, dict) else None

    def delete_session(self, session_id: str) -> None:
        """Remove a session and everything under it."""
        with self._lock:
            shutil.rmtree(self.session_dir(session_id))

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
            self._append_jsonl(self.session_dir(session_id) / "context.jsonl", record)
        return record

    def load_context_documents(self, session_id: str) -> list[dict[str, Any]]:
        return self._read_jsonl(self.session_dir(session_id) / "context.jsonl")

    def delete_context_document(self, session_id: str, document_id: str) -> None:
        """Rewrite the context log without one document (analyst removed it)."""
        with self._lock:
            path = self.session_dir(session_id) / "context.jsonl"
            kept = [d for d in self._read_jsonl(path) if d.get("id") != document_id]
            with path.open("w", encoding="utf-8") as fh:
                for record in kept:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    # -- utterances ----------------------------------------------------------

    def append_utterance(self, session_id: str, utterance: Utterance) -> None:
        if not isinstance(utterance, Utterance):
            raise TypeError("utterance must be an Utterance")
        with self._lock:
            self._append_jsonl(self.session_dir(session_id) / "utterances.jsonl",
                               utterance.to_json())

    def load_utterances(self, session_id: str) -> list[Utterance]:
        return [Utterance.from_json(d) for d in
                self._read_jsonl(self.session_dir(session_id) / "utterances.jsonl")]

    def transcript_cursor(self, session_id: str) -> tuple[int, float]:
        """(next utterance id, elapsed seconds) for resuming a saved session.

        A workshop that spans several sittings must keep one continuous
        transcript: a resumed capture continues the id sequence and the session
        clock instead of restarting both at zero and colliding with the
        evidence references already recorded in the canvas.
        """
        records = self._read_jsonl(self.session_dir(session_id) / "utterances.jsonl")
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
            path = self.session_dir(session_id) / "state.json"
            existing: dict[str, Any] = {}
            if path.is_file():
                try:
                    with path.open("r", encoding="utf-8") as fh:
                        existing = json.load(fh)
                except (OSError, json.JSONDecodeError):
                    existing = {}
            doc: dict[str, Any] = {"rev": rev, "state": state}
            watermark = (analyzed_through if analyzed_through is not None
                         else existing.get("analyzed_through"))
            counters = (id_high_water if id_high_water is not None
                        else existing.get("id_high_water"))
            if isinstance(watermark, int) and not isinstance(watermark, bool):
                doc["analyzed_through"] = watermark
            if isinstance(counters, dict):
                doc["id_high_water"] = counters
            self._atomic_write_json(path, doc)

    def load_state(self, session_id: str) -> tuple[dict[str, Any], int]:
        """Return (state, rev); (empty_state(), 0) when no snapshot exists yet."""
        path = self.session_dir(session_id) / "state.json"
        if not path.is_file():
            return empty_state(), 0
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc["state"], int(doc["rev"])

    def load_analysis_watermark(self, session_id: str) -> int:
        """Highest utterance included in the latest state, or -1 for old snapshots."""
        path = self.session_dir(session_id) / "state.json"
        if not path.is_file():
            return -1
        with path.open("r", encoding="utf-8") as fh:
            doc = json.load(fh)
        value = doc.get("analyzed_through", -1)
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    def load_id_high_water(self, session_id: str) -> dict[str, int]:
        """Persisted next-ID guards used to avoid reusing retired item IDs."""
        path = self.session_dir(session_id) / "state.json"
        if not path.is_file():
            return {}
        with path.open("r", encoding="utf-8") as fh:
            value = json.load(fh).get("id_high_water", {})
        if not isinstance(value, dict):
            return {}
        return {str(key): number for key, number in value.items()
                if isinstance(number, int) and not isinstance(number, bool) and number >= 0}

    # -- overrides -------------------------------------------------------------

    def append_override(self, session_id: str, override: dict[str, Any]) -> None:
        if not isinstance(override, dict):
            raise TypeError("override must be an object")
        with self._lock:
            self._append_jsonl(self.session_dir(session_id) / "overrides.jsonl",
                               dict(override))

    def load_overrides(self, session_id: str) -> list[dict[str, Any]]:
        return self._read_jsonl(self.session_dir(session_id) / "overrides.jsonl")

    # -- listing / loading -------------------------------------------------------

    def list_sessions(self) -> list[dict[str, Any]]:
        """Summaries (id, title, started, duration, utterance_count), newest first."""
        out: list[dict[str, Any]] = []
        for path in sorted(self.sessions_dir.iterdir(), reverse=True):
            if not path.is_dir():
                continue
            meta_path = path / "meta.json"
            if not meta_path.is_file():
                continue
            with meta_path.open("r", encoding="utf-8") as fh:
                meta = json.load(fh)
            utterances = self._read_jsonl(path / "utterances.jsonl")
            duration = max((u.get("t1", 0.0) for u in utterances), default=0.0)
            title = meta.get("title", "")
            if not title:
                state_path = path / "state.json"
                if state_path.is_file():
                    try:
                        with state_path.open("r", encoding="utf-8") as fh:
                            title = json.load(fh).get("state", {}).get("title", "")
                    except (OSError, json.JSONDecodeError, AttributeError):
                        title = ""
            settings = normalize_settings(meta.get("settings"))
            requirement_count = 0
            question_count = 0
            state_path = path / "state.json"
            if state_path.is_file():
                try:
                    with state_path.open("r", encoding="utf-8") as fh:
                        snapshot = json.load(fh).get("state", {})
                    requirement_count = len(snapshot.get("requirements", []) or [])
                    question_count = len([
                        q for q in (snapshot.get("open_questions", []) or [])
                        if q.get("status") in {"suggested", "asked"}
                    ])
                except (OSError, json.JSONDecodeError, AttributeError):
                    pass
            out.append({
                "id": meta["id"],
                "title": title,
                "started": meta.get("started", ""),
                "updated": meta.get("updated", meta.get("started", "")),
                "duration": duration,
                "utterance_count": len(utterances),
                "requirement_count": requirement_count,
                "open_question_count": question_count,
                "tags": settings["tags"],
                "status": settings["status"],
                "platform": settings["platform"],
                "analysis_depth": settings["analysis_depth"],
                "has_context": (path / "context.jsonl").is_file(),
            })
        return out

    def load_session(self, session_id: str) -> dict[str, Any]:
        """Full session: meta, utterances, latest state+rev, overrides."""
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

    # -- low-level file helpers -----------------------------------------------------

    @staticmethod
    def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
        line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        with path.open("a+b") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    fh.seek(0, os.SEEK_END)
                    fh.write(b"\n")
            fh.seek(0, os.SEEK_END)
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    @staticmethod
    def _read_jsonl(path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        out: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # torn final line after a crash — skip, keep the rest
        return out

    @staticmethod
    def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
