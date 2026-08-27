"""Where session files actually live.

:class:`SessionStore` works in whole documents — meta.json, utterances.jsonl,
state.json — and never in file handles. That indirection exists for one reason:
ReqPilot's local build writes to disk, and a hosted deployment has no durable
disk to write to. Both then run the identical session, analysis, and delivery
code.

Two backends ship:

- :class:`FileBackend` — the local default. Appends flush per line so a crash
  loses at most the line being written; whole documents are written to a temp
  file and ``os.replace``d so a reader never sees a torn file.
- :class:`KvBackend` — an HTTP key/value store speaking the Upstash Redis REST
  protocol, which is what a linked Vercel KV store provides. Documents are
  strings under ``reqpilot:{session}:{name}``, with the session ids in a sorted
  set so the history page can list them.

A deployment with neither a disk nor a KV store still runs, on a temporary
directory — :func:`describe` reports that its history is not durable so the UI
can say so plainly rather than losing a workshop silently.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Protocol

SESSION_ID_MAX = 128


class StorageError(RuntimeError):
    """The backing store could not be reached or refused a write."""


class StorageBackend(Protocol):
    """Whole-document storage for one session's files."""

    durable: bool
    kind: str

    def create(self, session_id: str) -> None: ...

    def exists(self, session_id: str) -> bool: ...

    def delete(self, session_id: str) -> None: ...

    def session_ids(self) -> list[str]: ...

    def read(self, session_id: str, name: str) -> str | None: ...

    def write(self, session_id: str, name: str, text: str) -> None: ...

    def append(self, session_id: str, name: str, line: str) -> None: ...


class FileBackend:
    """Session documents as files under ``<data_dir>/sessions/<id>/``."""

    kind = "filesystem"

    def __init__(self, data_dir: Path | str, *, durable: bool = True) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.sessions_dir = self.data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.durable = durable

    def path(self, session_id: str) -> Path:
        return self.sessions_dir / session_id

    def create(self, session_id: str) -> None:
        self.path(session_id).mkdir(parents=False)

    def exists(self, session_id: str) -> bool:
        return self.path(session_id).is_dir()

    def delete(self, session_id: str) -> None:
        import shutil

        shutil.rmtree(self.path(session_id))

    def session_ids(self) -> list[str]:
        return sorted(
            (entry.name for entry in self.sessions_dir.iterdir()
             if entry.is_dir() and (entry / "meta.json").is_file()),
            reverse=True,
        )

    def read(self, session_id: str, name: str) -> str | None:
        path = self.path(session_id) / name
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StorageError(f"could not read {name}") from exc

    def write(self, session_id: str, name: str, text: str) -> None:
        path = self.path(session_id) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as exc:
            raise StorageError(f"could not write {name}") from exc
        finally:
            tmp.unlink(missing_ok=True)

    def append(self, session_id: str, name: str, line: str) -> None:
        path = self.path(session_id) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (line.rstrip("\n") + "\n").encode("utf-8")
        try:
            with path.open("a+b") as fh:
                fh.seek(0, os.SEEK_END)
                if fh.tell():
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        fh.seek(0, os.SEEK_END)
                        fh.write(b"\n")
                fh.seek(0, os.SEEK_END)
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise StorageError(f"could not append to {name}") from exc


class KvBackend:
    """Session documents in an Upstash-compatible Redis REST store.

    Every operation is a single HTTP call, which suits a serverless function
    with no local disk and no connection pool to keep warm.
    """

    kind = "kv"
    durable = True

    def __init__(self, base_url: str, token: str, *,
                 namespace: str = "reqpilot", timeout: float = 10.0) -> None:
        if not base_url or not token:
            raise ValueError("KV backend needs a base URL and a token")
        self.base_url = base_url.rstrip("/")
        self.namespace = namespace
        self._timeout = timeout
        self._headers = {"Authorization": f"Bearer {token}"}

    # -- key layout ---------------------------------------------------------

    def _document_key(self, session_id: str, name: str) -> str:
        return f"{self.namespace}:doc:{session_id}:{name}"

    @property
    def _index_key(self) -> str:
        return f"{self.namespace}:sessions"

    # -- transport ----------------------------------------------------------

    def _command(self, *parts: str) -> Any:
        import httpx

        try:
            response = httpx.post(self.base_url, json=list(parts),
                                  headers=self._headers, timeout=self._timeout)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:  # network, HTTP status, or malformed JSON
            raise StorageError(f"session store request failed: {exc}") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise StorageError(f"session store rejected the request: {payload['error']}")
        return payload.get("result") if isinstance(payload, dict) else None

    # -- backend interface ---------------------------------------------------

    def create(self, session_id: str) -> None:
        if self.exists(session_id):
            raise FileExistsError(session_id)
        # The index doubles as the existence check and the listing order.
        self._command("SADD", self._index_key, session_id)

    def exists(self, session_id: str) -> bool:
        return bool(self._command("SISMEMBER", self._index_key, session_id))

    def delete(self, session_id: str) -> None:
        keys = self._command("KEYS", f"{self.namespace}:doc:{session_id}:*") or []
        if isinstance(keys, list) and keys:
            self._command("DEL", *[str(key) for key in keys])
        self._command("SREM", self._index_key, session_id)

    def session_ids(self) -> list[str]:
        members = self._command("SMEMBERS", self._index_key) or []
        # Ids begin with a sortable UTC timestamp, so reverse order is newest
        # first — the same ordering the filesystem backend gives.
        return sorted((str(member) for member in members), reverse=True)

    def read(self, session_id: str, name: str) -> str | None:
        value = self._command("GET", self._document_key(session_id, name))
        return None if value is None else str(value)

    def write(self, session_id: str, name: str, text: str) -> None:
        self._command("SET", self._document_key(session_id, name), text)

    def append(self, session_id: str, name: str, line: str) -> None:
        self._command("APPEND", self._document_key(session_id, name),
                      line.rstrip("\n") + "\n")


def from_environment(data_dir: Path | str | None = None) -> StorageBackend:
    """Pick a backend from the environment.

    An explicitly configured KV store wins. Otherwise session files go to disk,
    which is durable on a normal machine and is marked non-durable when the
    only writable location is a temporary directory — the shape a serverless
    deployment has when no KV store has been linked.
    """
    url = os.environ.get("KV_REST_API_URL", "").strip()
    token = os.environ.get("KV_REST_API_TOKEN", "").strip()
    if url and token:
        return KvBackend(url, token,
                         namespace=os.environ.get("REQPILOT_KV_NAMESPACE", "reqpilot"))

    target = Path(data_dir) if data_dir is not None else Path(
        os.environ.get("REQPILOT_DATA_DIR", "./data"))
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".writable-{uuid.uuid4().hex}"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return FileBackend(target)
    except OSError:
        # A read-only filesystem is normal on serverless. Keep working, but be
        # explicit that this session's history will not outlive the instance.
        return FileBackend(Path(tempfile.gettempdir()) / "reqpilot", durable=False)


def describe(backend: StorageBackend) -> dict[str, Any]:
    """Storage status for /api/config/status — never includes credentials."""
    durable = bool(getattr(backend, "durable", True))
    kind = getattr(backend, "kind", "unknown")
    if kind == "kv":
        detail = "Sessions are stored in the linked key-value store."
    elif durable:
        detail = "Sessions are stored on this machine."
    else:
        detail = ("No durable storage is configured, so sessions live only until "
                  "this instance is recycled. Link a KV store, or export the BRD "
                  "and backlog before you finish.")
    return {"kind": kind, "durable": durable, "detail": detail}


def json_lines(text: str | None) -> list[dict[str, Any]]:
    """Parse a JSONL document, skipping any line torn by a crash."""
    if not text:
        return []
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records
