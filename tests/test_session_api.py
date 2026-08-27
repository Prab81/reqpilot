"""Session settings, briefing context, history, and browser-capture ingest."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.intelligence.providers import MockProvider
from src.intelligence.state import Utterance, empty_state
from src.server import create_app
from src.sessions.store import SessionStore


def build(tmp_path, responses=None):
    store = SessionStore(tmp_path / "data")
    app = create_app(store=store, provider=MockProvider(list(responses or [])))
    return TestClient(app), store


def baseline_state() -> dict:
    state = empty_state()
    state["title"] = "Pega document generation"
    state["requirements"] = [
        {"id": "R1", "text": "Consolidate missing-document requests into one PDF.",
         "status": "captured", "category": "functional", "source": "context",
         "evidence_utterances": [999]},
    ]
    state["open_questions"] = [
        {"id": "Q1", "text": "Which template drives the consolidated PDF?",
         "status": "suggested", "category": "data", "requirement_id": "R1"},
    ]
    return state


# -- settings and tagging ----------------------------------------------------


def test_a_session_is_created_with_its_analysis_settings(tmp_path) -> None:
    client, _store = build(tmp_path)

    created = client.post("/api/session", json={
        "title": "Pega PULS discovery",
        "settings": {"platform": "Pega", "analysis_depth": "high_level",
                     "tags": ["pega", "ccm"], "story_format": "bdd"},
    }).json()

    assert created["settings"]["platform"] == "Pega"
    assert created["settings"]["analysis_depth"] == "high_level"
    assert created["settings"]["tags"] == ["pega", "ccm"]
    assert created["settings"]["story_format"] == "bdd"


def test_settings_can_be_renamed_retagged_and_reconfigured(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session", json={"title": "Untitled"}).json()["id"]

    updated = client.patch(f"/api/session/{sid}/settings", json={
        "title": "Fraud front door",
        "settings": {"tags": ["fraud", "  fraud  "], "analysis_depth": "detailed"},
    })

    assert updated.status_code == 200
    assert updated.json()["title"] == "Fraud front door"
    # Duplicate tags collapse rather than accumulating.
    assert updated.json()["settings"]["tags"] == ["fraud"]
    assert store.load_settings(sid)["analysis_depth"] == "detailed"


def test_a_patch_only_changes_the_keys_it_carries(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session", json={
        "settings": {"platform": "Pega", "tags": ["ccm"]}}).json()["id"]

    client.patch(f"/api/session/{sid}/settings", json={"settings": {"status": "paused"}})

    settings = store.load_settings(sid)
    assert settings["status"] == "paused"
    assert settings["platform"] == "Pega"
    assert settings["tags"] == ["ccm"]


def test_unknown_settings_values_are_ignored_not_stored(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    client.patch(f"/api/session/{sid}/settings", json={"settings": {
        "analysis_depth": "microscopic", "story_format": "waterfall",
        "status": "on fire",
    }})

    settings = store.load_settings(sid)
    assert settings["analysis_depth"] == "balanced"
    assert settings["story_format"] == "user_story"
    assert settings["status"] == "new"


def test_a_session_can_be_deleted(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    assert client.delete(f"/api/session/{sid}").status_code == 200

    assert client.get(f"/api/session/{sid}").status_code == 404
    with pytest.raises(KeyError):
        store.load_meta(sid)


# -- briefing context and the baseline pass -----------------------------------


def test_briefing_documents_are_stored_and_summarized_without_their_body(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    added = client.post(f"/api/session/{sid}/context",
                        data={"text": "Scope: replace the manual checklist.",
                              "filename": "scope.txt"})

    assert added.status_code == 200
    document = added.json()["document"]
    assert document["id"] == "C1"
    assert document["name"] == "scope.txt"
    assert document["characters"] == len("Scope: replace the manual checklist.")
    assert "text" not in document  # only a preview leaves the server
    assert store.load_context_documents(sid)[0]["text"].startswith("Scope:")


def test_briefing_documents_can_be_listed_and_removed(tmp_path) -> None:
    client, _store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]
    client.post(f"/api/session/{sid}/context", data={"text": "one", "filename": "a.txt"})
    client.post(f"/api/session/{sid}/context", data={"text": "two", "filename": "b.md"})

    assert len(client.get(f"/api/session/{sid}/context").json()["documents"]) == 2
    remaining = client.delete(f"/api/session/{sid}/context/C1").json()["documents"]

    assert [item["name"] for item in remaining] == ["b.md"]


def test_an_unsupported_briefing_file_type_is_refused(tmp_path) -> None:
    client, _store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    response = client.post(f"/api/session/{sid}/context",
                           files={"file": ("notes.exe", b"MZ", "application/octet-stream")})

    assert response.status_code == 415


def test_the_baseline_pass_seeds_the_canvas_from_the_documents(tmp_path) -> None:
    client, store = build(tmp_path, [baseline_state()])
    sid = client.post("/api/session", json={"settings": {"platform": "Pega"}}).json()["id"]
    client.post(f"/api/session/{sid}/context",
                data={"text": "The checklist is maintained in Excel today.",
                      "filename": "as-is.txt"})

    result = client.post(f"/api/session/{sid}/baseline")

    assert result.status_code == 200
    requirement = result.json()["state"]["requirements"][0]
    assert requirement["source"] == "context"
    # Nothing has been said in the room, so no baseline item may claim evidence.
    assert requirement["evidence_utterances"] == []
    assert store.load_state(sid)[1] == 1


def test_the_baseline_pass_needs_a_document_first(tmp_path) -> None:
    client, _store = build(tmp_path, [baseline_state()])
    sid = client.post("/api/session").json()["id"]

    response = client.post(f"/api/session/{sid}/baseline")

    assert response.status_code == 422
    assert "briefing document" in response.json()["detail"]


def test_the_baseline_leaves_the_watermark_so_live_analysis_sees_everything(tmp_path) -> None:
    client, store = build(tmp_path, [baseline_state()])
    sid = client.post("/api/session").json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 5.0, "Said in the room"))
    client.post(f"/api/session/{sid}/context", data={"text": "brief", "filename": "b.txt"})

    client.post(f"/api/session/{sid}/baseline")

    assert store.load_analysis_watermark(sid) == -1


# -- history -------------------------------------------------------------------


def test_the_session_list_carries_what_the_history_page_shows(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session", json={
        "title": "Pega PULS discovery",
        "settings": {"platform": "Pega", "tags": ["pega"]},
    }).json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 42.5, "hello"))
    store.snapshot_state(sid, baseline_state(), 1)

    row = client.get("/api/sessions").json()[0]

    assert row["id"] == sid
    assert row["title"] == "Pega PULS discovery"
    assert row["tags"] == ["pega"]
    assert row["platform"] == "Pega"
    assert row["status"] == "new"
    assert row["duration"] == 42.5
    assert row["utterance_count"] == 1
    assert row["requirement_count"] == 1
    assert row["open_question_count"] == 1


def test_the_session_detail_reports_what_was_generated(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session", json={"title": "Discovery"}).json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 12.0, "first"))
    store.snapshot_state(sid, baseline_state(), 1)
    client.post(f"/api/session/{sid}/context", data={"text": "brief", "filename": "b.txt"})

    detail = client.get(f"/api/session/{sid}").json()

    assert detail["title"] == "Discovery"
    assert detail["utterance_count"] == 1
    assert detail["duration"] == 12.0
    assert detail["next_utterance_id"] == 2
    assert detail["backlog"] == {"format": "user_story", "epics": 0, "stories": 0}
    assert detail["brd_ready"] is False
    assert [d["name"] for d in detail["context"]] == ["b.txt"]


def test_an_unknown_session_is_a_404_everywhere(tmp_path) -> None:
    client, _store = build(tmp_path)

    for path in ("", "/settings", "/state", "/context", "/transcript"):
        assert client.get(f"/api/session/20200101-000000-dead{path}").status_code == 404


def test_a_path_like_session_id_is_refused(tmp_path) -> None:
    client, _store = build(tmp_path)

    assert client.get("/api/session/..%2F..%2Fetc/state").status_code == 404


# -- browser capture ingest ------------------------------------------------------


def test_browser_captured_utterances_continue_the_transcript(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 10.0, "from an earlier sitting"))

    result = client.post(f"/api/session/{sid}/utterances", json={"utterances": [
        {"text": "the room resumes", "t0": 10.0, "t1": 14.0},
        {"text": "and continues", "t0": 14.0, "t1": 19.0},
    ]}).json()

    assert [u["id"] for u in result["utterances"]] == [2, 3]
    assert result["next_utterance_id"] == 4
    assert [u.id for u in store.load_utterances(sid)] == [1, 2, 3]
    assert store.load_settings(sid)["status"] == "recording"


def test_the_browser_cannot_choose_its_own_utterance_ids(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 10.0, "already captured"))

    client.post(f"/api/session/{sid}/utterances",
                json={"utterances": [{"id": 1, "text": "impostor"}]})

    stored = store.load_utterances(sid)
    assert [u.id for u in stored] == [1, 2]
    assert stored[0].text == "already captured"


def test_a_speaker_label_is_folded_into_the_utterance_text(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    client.post(f"/api/session/{sid}/utterances",
                json={"text": "we need a single PDF", "speaker": "Savita"})

    assert store.load_utterances(sid)[0].text == "Savita: we need a single PDF"


def test_silent_recognition_results_are_skipped_not_stored(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    response = client.post(f"/api/session/{sid}/utterances", json={"utterances": [
        {"text": "   "}, {"text": "a real sentence"}, {"text": ""},
    ]})

    assert len(response.json()["utterances"]) == 1
    assert len(store.load_utterances(sid)) == 1


def test_a_batch_with_no_text_at_all_is_rejected(tmp_path) -> None:
    client, _store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    response = client.post(f"/api/session/{sid}/utterances",
                           json={"utterances": [{"text": "  "}]})

    assert response.status_code == 422


def test_nonsense_timestamps_fall_back_to_the_session_clock(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]
    store.append_utterance(sid, Utterance(1, 0.0, 8.0, "earlier"))

    client.post(f"/api/session/{sid}/utterances", json={"utterances": [
        {"text": "no times at all"},
        {"text": "negative", "t0": -5, "t1": "later"},
    ]})

    stored = store.load_utterances(sid)
    assert stored[1].t0 == 8.0
    assert stored[2].t0 >= 0.0 and stored[2].t1 >= stored[2].t0


def test_ingest_can_trigger_analysis_in_the_same_request(tmp_path) -> None:
    client, _store = build(tmp_path, [baseline_state()])
    sid = client.post("/api/session").json()["id"]

    result = client.post(f"/api/session/{sid}/utterances", json={
        "utterances": [{"text": "we need one consolidated PDF"}],
        "analyze": True, "force": True,
    }).json()

    assert result["rev"] == 1
    assert result["state"]["requirements"][0]["id"] == "R1"


def test_status_transitions_are_recorded_for_browser_capture(tmp_path) -> None:
    client, store = build(tmp_path)
    sid = client.post("/api/session").json()["id"]

    for status in ("recording", "paused", "stopped"):
        assert client.post(f"/api/session/{sid}/status",
                           json={"status": status}).status_code == 200
        assert store.load_settings(sid)["status"] == status

    assert client.post(f"/api/session/{sid}/status",
                       json={"status": "dancing"}).status_code == 422


def test_config_status_tells_the_browser_how_to_capture_and_where_state_lives(tmp_path) -> None:
    client, _store = build(tmp_path)

    status = client.get("/api/config/status").json()

    assert status["capture"]["default"] in {"server", "browser"}
    assert "browser" in status["capture"]["modes"]
    assert status["storage"]["kind"] == "filesystem"
    assert status["storage"]["durable"] is True
    assert [choice["key"] for choice in status["story_formats"]][0] == "user_story"
    assert status["brd_variants"] == ["summary", "detailed"]
