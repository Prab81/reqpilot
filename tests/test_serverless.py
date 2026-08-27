"""The hosted deployment shape: no speech stack, no durable disk.

A serverless function cannot carry sherpa-onnx and 600 MB of speech models, and
may have no writable disk at all. ReqPilot has to start anyway and tell the
browser to capture speech itself. These tests pin that down, because the
failure mode is a deployment that imports fine locally and 500s in production.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.intelligence.providers import MockProvider
from src.server import create_app, default_asr_factory, speech_available
from src.sessions.store import SessionStore

ROOT = Path(__file__).parents[1]

BLOCK_SPEECH_STACK = """
import sys

class Block:
    \"\"\"Refuse the packages a serverless deployment cannot install.\"\"\"

    def find_module(self, name, path=None):
        if name.split('.')[0] in {'numpy', 'sherpa_onnx', 'soundfile'}:
            raise ImportError(name)
        return None

sys.meta_path.insert(0, Block())
import api.index

assert api.index.app.title == 'ReqPilot'
assert 'numpy' not in sys.modules
assert 'sherpa_onnx' not in sys.modules
print('ok')
"""


def test_the_vercel_entry_point_imports_without_the_speech_stack() -> None:
    result = subprocess.run([sys.executable, "-c", BLOCK_SPEECH_STACK],
                            cwd=ROOT, capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ok")


def test_the_serverless_dependency_set_excludes_the_speech_stack() -> None:
    lines = (ROOT / "api" / "requirements.txt").read_text(encoding="utf-8").splitlines()
    # The comments explain why the speech stack is absent, so only the
    # requirement lines themselves are checked.
    required = [line.strip() for line in lines
                if line.strip() and not line.lstrip().startswith("#")]

    assert any(line.startswith("fastapi") for line in required)
    for excluded in ("sherpa-onnx", "numpy", "soundfile", "uvicorn"):
        assert not any(line.startswith(excluded) for line in required), excluded


def test_vercel_config_serves_everything_through_the_asgi_app() -> None:
    import json

    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))

    assert config["builds"][0]["src"] == "api/index.py"
    # The browser assets live in src/web and are served by the app itself, so
    # they must be bundled with the function.
    assert config["builds"][0]["config"]["includeFiles"] == "src/**"
    assert config["routes"] == [{"src": "/(.*)", "dest": "api/index.py"}]


def test_a_deployment_without_speech_models_advertises_browser_capture(tmp_path) -> None:
    store = SessionStore(tmp_path / "data")
    app = create_app(store=store, provider=MockProvider([]))
    # create_app keeps the real factory, so the reported capability reflects
    # what this machine can actually do.
    assert app.state.asr_factory is default_asr_factory
    client = TestClient(app)

    status = client.get("/api/config/status").json()

    if speech_available():
        assert status["capture"]["default"] == "server"
        assert status["capture"]["modes"] == ["server", "browser"]
    else:
        assert status["capture"]["default"] == "browser"
        assert status["capture"]["modes"] == ["browser"]
        assert status["asr"]["ready"] is False


def test_the_whole_pipeline_runs_with_browser_supplied_utterances(tmp_path) -> None:
    """No microphone, no speech model — the deliverables still come out."""
    from tests.fixtures.meeting_transcript import brd_narrative, pass2_state

    state = pass2_state()
    stories = {
        "title": "Backlog",
        "epics": [{"id": "E1", "title": "Intake", "description": "Capture once.",
                   "requirement_ids": ["R1"], "evidence_utterances": []}],
        "stories": [{"id": "US1", "epic_id": "E1", "title": "Ingest applications",
                     "as_a": "analyst", "i_want": "automatic capture",
                     "so_that": "nothing is re-keyed",
                     "acceptance_criteria": [{"given": "an application",
                                              "when": "it is submitted",
                                              "then": "it is recorded once"}],
                     "requirement_ids": ["R1"], "evidence_utterances": []}],
    }
    store = SessionStore(tmp_path / "data")
    client = TestClient(create_app(
        store=store, provider=MockProvider([state, brd_narrative(), stories])))

    session_id = client.post("/api/session", json={"title": "Hosted workshop"}).json()["id"]
    ingest = client.post(f"/api/session/{session_id}/utterances", json={
        "utterances": [
            {"text": "We need applications captured straight from the web form.",
             "t0": 0.0, "t1": 6.0},
            {"text": "Anything incomplete goes to a manual review queue.",
             "t0": 6.0, "t1": 12.0},
        ],
        "analyze": True, "force": True,
    })
    assert ingest.status_code == 200
    assert ingest.json()["rev"] == 1

    brd = client.post(f"/api/session/{session_id}/brd", json={"variant": "summary"})
    assert brd.status_code == 200
    assert "Executive Summary" in brd.json()["markdown"]

    backlog = client.post(f"/api/session/{session_id}/stories/generate", json={})
    assert backlog.status_code == 200
    assert backlog.json()["package"]["stories"][0]["id"] == "US1"

    docx = client.get(f"/api/session/{session_id}/brd.docx?variant=summary")
    assert docx.status_code == 200
    assert docx.content[:2] == b"PK"  # a real Word package


def test_export_scratch_files_do_not_need_the_session_store(tmp_path) -> None:
    """Generated documents are transient and must not require durable storage."""
    store = SessionStore(tmp_path / "data")
    session_id = store.create_session("Hosted")

    scratch = store.scratch_dir(session_id)

    assert scratch.is_dir()
    assert scratch.name == "exports"


@pytest.mark.parametrize("variable", ["KV_REST_API_URL", "KV_REST_API_TOKEN"])
def test_a_half_configured_kv_store_falls_back_rather_than_failing(
        monkeypatch, tmp_path, variable) -> None:
    from src.sessions import backends

    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
    monkeypatch.setenv(variable, "half-configured")

    backend = backends.from_environment(tmp_path / "data")

    assert isinstance(backend, backends.FileBackend)
