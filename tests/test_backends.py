"""Storage backends: the same session must behave identically on either."""
from __future__ import annotations

import json

import pytest

from src.intelligence.state import Utterance
from src.sessions import backends
from src.sessions.backends import FileBackend, KvBackend, StorageError, describe
from src.sessions.store import SessionStore


class FakeKv:
    """An in-process stand-in for the Upstash Redis REST endpoint."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.commands: list[list[str]] = []

    def __call__(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        parts = [str(part) for part in (json or [])]
        self.commands.append(parts)
        return _Response(self.execute(parts))

    def execute(self, parts: list[str]):
        command, *args = parts
        command = command.upper()
        if command == "SADD":
            self.sets.setdefault(args[0], set()).add(args[1])
            return 1
        if command == "SREM":
            self.sets.setdefault(args[0], set()).discard(args[1])
            return 1
        if command == "SISMEMBER":
            return int(args[1] in self.sets.get(args[0], set()))
        if command == "SMEMBERS":
            return sorted(self.sets.get(args[0], set()))
        if command == "GET":
            return self.values.get(args[0])
        if command == "SET":
            self.values[args[0]] = args[1]
            return "OK"
        if command == "APPEND":
            self.values[args[0]] = self.values.get(args[0], "") + args[1]
            return len(self.values[args[0]])
        if command == "KEYS":
            prefix = args[0].rstrip("*")
            return [key for key in self.values if key.startswith(prefix)]
        if command == "DEL":
            for key in args:
                self.values.pop(key, None)
            return len(args)
        raise AssertionError(f"unexpected command {command}")


class _Response:
    def __init__(self, result) -> None:
        self._result = result

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return {"result": self._result}


@pytest.fixture()
def kv_store(monkeypatch):
    fake = FakeKv()
    import httpx

    monkeypatch.setattr(httpx, "post", fake)
    backend = KvBackend("https://kv.example.invalid", "token")
    return SessionStore(backend=backend), fake


def exercise(store: SessionStore) -> str:
    """One full session lifecycle, used against both backends."""
    session_id = store.create_session("Discovery", {"platform": "Pega", "tags": ["a"]})
    store.append_utterance(session_id, Utterance(1, 0.0, 4.0, "first"))
    store.append_utterance(session_id, Utterance(2, 4.0, 9.5, "second"))
    store.append_override(session_id, {"kind": "requirement", "id": "R1",
                                       "action": "dismiss"})
    store.append_context_document(session_id, {"name": "brief.txt", "text": "context"})
    store.snapshot_state(session_id, {"title": "T", "requirements": []}, 3,
                         analyzed_through=2, id_high_water={"requirements": 4})
    store.write_session_json(session_id, "brd_narrative.json", {"title": "N"})
    return session_id


@pytest.mark.parametrize("make", ["file", "kv"])
def test_both_backends_round_trip_a_whole_session(tmp_path, kv_store, make) -> None:
    store = SessionStore(tmp_path / "data") if make == "file" else kv_store[0]

    session_id = exercise(store)

    assert store.load_meta(session_id)["title"] == "Discovery"
    assert store.load_settings(session_id)["platform"] == "Pega"
    assert [u.text for u in store.load_utterances(session_id)] == ["first", "second"]
    assert store.transcript_cursor(session_id) == (3, 9.5)
    assert store.load_overrides(session_id)[0]["id"] == "R1"
    assert store.load_context_documents(session_id)[0]["text"] == "context"
    assert store.load_state(session_id) == ({"title": "T", "requirements": []}, 3)
    assert store.load_analysis_watermark(session_id) == 2
    assert store.load_id_high_water(session_id) == {"requirements": 4}
    assert store.read_session_json(session_id, "brd_narrative.json") == {"title": "N"}
    assert store.list_sessions()[0]["id"] == session_id


@pytest.mark.parametrize("make", ["file", "kv"])
def test_both_backends_delete_a_session_completely(tmp_path, kv_store, make) -> None:
    store = SessionStore(tmp_path / "data") if make == "file" else kv_store[0]
    session_id = exercise(store)

    store.delete_session(session_id)

    assert store.list_sessions() == []
    with pytest.raises(KeyError):
        store.load_meta(session_id)


def test_the_kv_backend_keeps_documents_under_one_namespace(kv_store) -> None:
    store, fake = kv_store

    session_id = exercise(store)

    assert f"reqpilot:doc:{session_id}:meta.json" in fake.values
    assert fake.sets["reqpilot:sessions"] == {session_id}
    # JSONL documents really are line-delimited, so a torn tail costs one line.
    lines = fake.values[f"reqpilot:doc:{session_id}:utterances.jsonl"].splitlines()
    assert [json.loads(line)["id"] for line in lines] == [1, 2]


def test_listing_sessions_does_not_re_probe_every_document(kv_store) -> None:
    """The history page must not cost a round trip per document per session."""
    store, fake = kv_store
    for _ in range(3):
        exercise(store)
    fake.commands.clear()

    rows = store.list_sessions()

    assert len(rows) == 3
    probes = [c for c in fake.commands if c[0].upper() == "SISMEMBER"]
    assert probes == [], "session ids come from the backend index already"
    # One listing call, then four document reads per session.
    assert len(fake.commands) == 1 + 3 * 4


def test_a_torn_jsonl_line_costs_only_that_line(kv_store) -> None:
    store, fake = kv_store
    session_id = exercise(store)
    key = f"reqpilot:doc:{session_id}:utterances.jsonl"
    fake.values[key] += '{"id": 3, "t0": 9.5, "t1'  # a crash mid-write

    assert [u.id for u in store.load_utterances(session_id)] == [1, 2]


def test_a_kv_transport_failure_surfaces_as_a_storage_error(monkeypatch) -> None:
    import httpx

    def explode(*_args, **_kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(httpx, "post", explode)
    store = SessionStore(backend=KvBackend("https://kv.example.invalid", "token"))

    with pytest.raises(StorageError):
        store.create_session("Discovery")


def test_a_kv_error_response_is_not_mistaken_for_data(monkeypatch) -> None:
    import httpx

    class ErrorResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"error": "WRONGPASS invalid credentials"}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: ErrorResponse())
    store = SessionStore(backend=KvBackend("https://kv.example.invalid", "token"))

    with pytest.raises(StorageError, match="WRONGPASS"):
        store.create_session("Discovery")


def test_the_environment_prefers_a_configured_kv_store(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("KV_REST_API_URL", "https://kv.example.invalid")
    monkeypatch.setenv("KV_REST_API_TOKEN", "token")

    backend = backends.from_environment(tmp_path / "data")

    assert isinstance(backend, KvBackend)
    assert describe(backend)["durable"] is True


def test_a_read_only_filesystem_still_runs_but_says_it_is_not_durable(
        monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
    original = backends.Path.mkdir

    def refuse(self, *args, **kwargs):
        if str(self).startswith(str(tmp_path)):
            raise OSError("read-only file system")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(backends.Path, "mkdir", refuse)

    backend = backends.from_environment(tmp_path / "data")

    assert isinstance(backend, FileBackend)
    status = describe(backend)
    assert status["durable"] is False
    assert "recycled" in status["detail"]


def test_derived_artifact_names_are_restricted(tmp_path) -> None:
    store = SessionStore(tmp_path / "data")
    session_id = store.create_session()

    for name in ("../escape.json", "notes.txt", "Upper.json", "a/b.json"):
        with pytest.raises(ValueError):
            store.write_session_json(session_id, name, {})


def test_scratch_files_never_land_in_the_session_store(tmp_path) -> None:
    store = SessionStore(tmp_path / "data")
    session_id = store.create_session()

    scratch = store.scratch_dir(session_id)

    assert scratch.is_dir()
    # A generated export is transient; it must not become a session document.
    (scratch / "brd-detailed.docx").write_bytes(b"x")
    assert "brd-detailed.docx" not in {
        item["name"] for item in store.load_context_documents(session_id)
    }
    assert store.read_session_json(session_id, "brd_narrative.json") is None
