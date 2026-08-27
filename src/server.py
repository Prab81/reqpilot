"""ReqPilot localhost REST/WebSocket server."""
from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import (
    Body,
    FastAPI,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response

from src import config
from src.delivery import (
    DeliveryNotFound,
    DeliveryRepository,
    DeliveryValidationError,
    JiraCloudClient,
    JiraConfig,
    JiraError,
    JiraSyncService,
    StoryService,
    build_stories_docx,
    export_brd_docx,
    stories_csv,
)
from src.delivery import formats as story_formats
from src.importers import (
    MAX_IMPORT_BYTES,
    TranscriptImportError,
    extract_document_text,
    import_transcript,
)
from src.intelligence import brd
from src.intelligence.brd import generate_brd
from src.intelligence.engine import IntelligenceEngine, _apply_overrides
from src.intelligence.providers import LlmProvider, ProviderError, get_provider
from src.intelligence.state import Utterance
from src.sessions import backends, settings as session_settings
from src.sessions.store import SessionStore


def speech_available() -> bool:
    """Whether server-side speech recognition can run in this deployment.

    ReqPilot's local build transcribes with sherpa-onnx and downloaded models.
    Neither is present in a serverless deployment, where the browser's own
    speech recognition supplies the transcript over REST instead. Import
    failure is a legitimate deployment shape here, not an error.
    """
    try:
        import numpy  # noqa: F401
        import sherpa_onnx  # noqa: F401
    except Exception:
        return False
    return config.OFFLINE_MODEL_DIR.is_dir() and config.STREAMING_MODEL_DIR.is_dir()


def default_asr_factory(**kwargs: Any) -> Any:
    """Import the speech engine only when a live capture actually starts."""
    from src.audio.engine import AsrEngine

    return AsrEngine(**kwargs)


def create_app(
    *,
    store: SessionStore | None = None,
    provider: LlmProvider | None = None,
    asr_factory: Callable[..., Any] | None = None,
    jira_client: JiraCloudClient | None = None,
) -> FastAPI:
    app = FastAPI(title="ReqPilot", version="0.1.0")
    app.state.store = store or SessionStore(
        backend=backends.from_environment(config.DATA_DIR))
    app.state.provider = provider or get_provider()
    app.state.intelligence = IntelligenceEngine(app.state.provider, app.state.store)
    app.state.asr_factory = asr_factory or default_asr_factory
    app.state.delivery_repo = DeliveryRepository(app.state.store)
    app.state.story_service = StoryService(
        app.state.store, app.state.provider, app.state.delivery_repo
    )
    app.state.jira_client = jira_client

    def known_session(session_id: str) -> None:
        try:
            app.state.store.session_id(session_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def delivery_call(call: Callable[[], Any]) -> Any:
        """Translate service errors into stable API responses without secrets."""
        try:
            return call()
        except DeliveryNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (DeliveryValidationError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except JiraError as exc:
            raise HTTPException(status_code=502, detail={
                "message": str(exc), "jira_status": exc.status_code,
                "details": exc.details,
            }) from exc

    def jira_configuration(project_key: str = "") -> JiraConfig:
        injected = app.state.jira_client
        if injected is not None:
            current = injected.config
            chosen = project_key.strip().upper() or current.project_key
            if chosen == current.project_key:
                return current
            return JiraConfig(
                base_url=current.base_url,
                email=current.email,
                api_token=current.api_token,
                project_key=chosen,
                epic_issue_type=current.epic_issue_type,
                story_issue_type=current.story_issue_type,
            )
        values = {
            "base_url": os.environ.get("JIRA_BASE_URL", "").strip(),
            "email": os.environ.get("JIRA_EMAIL", "").strip(),
            "api_token": os.environ.get("JIRA_API_TOKEN", "").strip(),
            "project_key": project_key.strip().upper()
                           or os.environ.get("JIRA_PROJECT_KEY", "").strip().upper(),
        }
        if not all(values.values()):
            raise HTTPException(
                status_code=503,
                detail="Jira is not configured; set JIRA_BASE_URL, JIRA_EMAIL, "
                       "JIRA_API_TOKEN, and JIRA_PROJECT_KEY",
            )
        return JiraConfig(**values)

    def jira_for(project_key: str = "") -> tuple[JiraCloudClient, bool]:
        configuration = jira_configuration(project_key)
        injected = app.state.jira_client
        if injected is not None and configuration is injected.config:
            return injected, False
        return JiraCloudClient(configuration), True

    @app.post("/api/session")
    def create_session(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        body = payload if isinstance(payload, dict) else {}
        title = body.get("title", "")
        settings = body.get("settings") if isinstance(body.get("settings"), dict) else body
        session_id = app.state.store.create_session(str(title), settings)
        return {"id": session_id,
                "settings": app.state.store.load_settings(session_id)}

    # -- session settings, tagging, and lifecycle ---------------------------

    @app.get("/api/session/{session_id}/settings")
    def get_settings(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        meta = app.state.store.load_meta(session_id)
        return {"id": session_id, "title": meta["title"],
                "settings": meta["settings"], "started": meta.get("started", ""),
                "updated": meta.get("updated", "")}

    @app.patch("/api/session/{session_id}/settings")
    def update_settings(session_id: str,
                        payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Rename, retag, or reconfigure a session. Unknown values are ignored."""
        known_session(session_id)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="settings payload must be an object")
        title = payload.get("title")
        if title is not None and not isinstance(title, str):
            raise HTTPException(status_code=422, detail="title must be a string")
        patch = payload.get("settings") if isinstance(payload.get("settings"), dict) else {
            key: payload[key] for key in session_settings.default_settings()
            if key in payload
        }
        meta = app.state.store.update_meta(session_id, title=title,
                                           settings_patch=patch or None)
        return {"id": session_id, "title": meta["title"], "settings": meta["settings"]}

    @app.delete("/api/session/{session_id}")
    def delete_session(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        app.state.store.delete_session(session_id)
        return {"deleted": session_id}

    @app.get("/api/session/{session_id}")
    def get_session(session_id: str) -> dict[str, Any]:
        """Everything the history page needs to show one saved session."""
        known_session(session_id)
        store = app.state.store
        meta = store.load_meta(session_id)
        state, rev = store.load_state(session_id)
        utterances = store.load_utterances(session_id)
        next_id, elapsed = store.transcript_cursor(session_id)
        try:
            package = app.state.delivery_repo.load(session_id)
        except (DeliveryNotFound, DeliveryValidationError):
            package = None
        return {
            "id": session_id,
            "title": meta["title"],
            "started": meta.get("started", ""),
            "updated": meta.get("updated", ""),
            "settings": meta["settings"],
            "state": state,
            "rev": rev,
            "utterance_count": len(utterances),
            "duration": elapsed,
            "next_utterance_id": next_id,
            "context": [_context_view(item) for item in
                        store.load_context_documents(session_id)],
            "backlog": {
                "format": (package or {}).get("format", meta["settings"]["story_format"]),
                "epics": len((package or {}).get("epics", [])),
                "stories": len((package or {}).get("stories", [])),
            },
            "brd_ready": store.read_session_json(session_id, brd.NARRATIVE_CACHE) is not None,
        }

    # -- pre-session context ------------------------------------------------

    @app.get("/api/session/{session_id}/context")
    def list_context(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        documents = app.state.store.load_context_documents(session_id)
        return {"documents": [_context_view(item) for item in documents]}

    @app.post("/api/session/{session_id}/context")
    async def add_context(
        session_id: str,
        file: UploadFile | None = File(default=None),
        text: str | None = Form(default=None),
        filename: str | None = Form(default=None),
        kind: str = Form(default="document"),
    ) -> dict[str, Any]:
        """Store one briefing document to seed the session before it starts."""
        known_session(session_id)
        if (file is None) == (text is None):
            raise HTTPException(
                status_code=400,
                detail="provide exactly one document source: file or text",
            )
        try:
            if file is not None:
                source_name = filename or file.filename or "document.txt"
                try:
                    content = await file.read(MAX_IMPORT_BYTES + 1)
                finally:
                    await file.close()
            else:
                source_name = filename or "pasted-note.txt"
                content = text or ""
            safe_name, body = extract_document_text(content, source_name)
        except TranscriptImportError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        record = app.state.store.append_context_document(
            session_id, {"name": safe_name, "kind": kind, "text": body})
        return {"document": _context_view(record),
                "documents": [_context_view(item) for item
                              in app.state.store.load_context_documents(session_id)]}

    @app.delete("/api/session/{session_id}/context/{document_id}")
    def remove_context(session_id: str, document_id: str) -> dict[str, Any]:
        known_session(session_id)
        app.state.store.delete_context_document(session_id, document_id)
        return {"documents": [_context_view(item) for item
                              in app.state.store.load_context_documents(session_id)]}

    @app.post("/api/session/{session_id}/baseline")
    async def baseline(session_id: str) -> dict[str, Any]:
        """Seed the canvas from the briefing documents before the room starts."""
        known_session(session_id)
        if not app.state.store.load_context_documents(session_id):
            raise HTTPException(
                status_code=422,
                detail="add at least one briefing document before building a baseline",
            )
        state = await asyncio.to_thread(app.state.intelligence.baseline, session_id)
        if state is None:
            raise HTTPException(
                status_code=502,
                detail="intelligence provider did not return a valid baseline",
            )
        _state, rev = app.state.store.load_state(session_id)
        return {"state": state, "rev": rev}

    @app.post("/api/session/import")
    async def import_session(
        file: UploadFile | None = File(default=None),
        text: str | None = Form(default=None),
        filename: str | None = Form(default=None),
        title: str = Form(default=""),
    ) -> dict[str, Any]:
        """Create, persist, and fully analyze one imported transcript."""
        if (file is None) == (text is None):
            raise HTTPException(
                status_code=400,
                detail="provide exactly one transcript source: file or text",
            )

        try:
            if file is not None:
                source_name = filename or file.filename or ""
                try:
                    content = await file.read(MAX_IMPORT_BYTES + 1)
                finally:
                    await file.close()
            else:
                source_name = filename or "pasted.txt"
                content = text or ""
            parsed = import_transcript(content, source_name)
        except TranscriptImportError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

        clean_title = title.strip()
        if len(clean_title) > 200:
            raise HTTPException(status_code=422, detail="title must be at most 200 characters")
        if not clean_title:
            clean_title = Path(parsed.filename).stem[:200]

        # Parsing happens first: malformed input never leaves an empty session behind.
        session_id = app.state.store.create_session(clean_title)
        for utterance in parsed.utterances:
            app.state.store.append_utterance(session_id, utterance)

        state = await asyncio.to_thread(app.state.intelligence.analyze, session_id)
        if state is None:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "transcript was imported but intelligence analysis failed",
                    "session_id": session_id,
                },
            )
        _state, rev = app.state.store.load_state(session_id)
        return {
            "session": {"id": session_id, "title": clean_title,
                        "filename": parsed.filename, "format": parsed.format},
            "state": state,
            "rev": rev,
            "count": len(parsed.utterances),
        }

    @app.get("/api/session/{session_id}/state")
    def get_state(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        state, _rev = app.state.store.load_state(session_id)
        return state

    @app.get("/api/session/{session_id}/transcript")
    def get_transcript(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        utterances = [item.to_json() for item in app.state.store.load_utterances(session_id)]
        return {"session": session_id, "count": len(utterances), "utterances": utterances}

    @app.post("/api/session/{session_id}/utterances")
    async def append_utterances(session_id: str,
                                payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Append transcript segments captured outside the server's own ASR.

        This is the ingest path for browser speech recognition, which is what
        runs where no local speech model can (a hosted deployment, or a machine
        without the models installed). Ids and timestamps are assigned here,
        continuing the session's own transcript, so the browser cannot
        renumber evidence the canvas already refers to.
        """
        known_session(session_id)
        segments = payload.get("utterances", payload.get("segments"))
        if segments is None and isinstance(payload.get("text"), str):
            segments = [payload]
        if not isinstance(segments, list) or not segments:
            raise HTTPException(status_code=422, detail="utterances must be a non-empty list")
        if len(segments) > MAX_UTTERANCE_BATCH:
            raise HTTPException(
                status_code=422,
                detail=f"send at most {MAX_UTTERANCE_BATCH} utterances per request",
            )

        store = app.state.store
        next_id, elapsed = store.transcript_cursor(session_id)
        accepted: list[dict[str, Any]] = []
        for segment in segments:
            if not isinstance(segment, dict):
                raise HTTPException(status_code=422, detail="each utterance must be an object")
            text = segment.get("text")
            if not isinstance(text, str) or not text.strip():
                continue  # a silent recognition result is not an error
            speaker = segment.get("speaker")
            if isinstance(speaker, str) and speaker.strip():
                text = f"{speaker.strip()[:80]}: {text.strip()}"
            t0 = _seconds(segment.get("t0"), elapsed)
            t1 = _seconds(segment.get("t1"), t0)
            utterance = Utterance(id=next_id, t0=t0, t1=max(t0, t1),
                                  text=text.strip()[:MAX_UTTERANCE_CHARS])
            store.append_utterance(session_id, utterance)
            accepted.append(utterance.to_json())
            next_id += 1
            elapsed = max(elapsed, utterance.t1)
        if not accepted:
            raise HTTPException(status_code=422, detail="no utterance carried any text")

        store.update_meta(session_id, settings_patch={"status": "recording"})
        response: dict[str, Any] = {"utterances": accepted, "next_utterance_id": next_id}
        if payload.get("analyze"):
            analyzer = (app.state.intelligence.analyze if payload.get("force")
                        else app.state.intelligence.maybe_analyze)
            state = await asyncio.to_thread(analyzer, session_id)
            if state is not None:
                _state, rev = store.load_state(session_id)
                response["state"] = state
                response["rev"] = rev
        return response

    @app.post("/api/session/{session_id}/status")
    def set_status(session_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Record recording/paused/stopped for a browser-captured session."""
        known_session(session_id)
        status = payload.get("status")
        if status not in session_settings.SESSION_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"status must be one of {', '.join(session_settings.SESSION_STATUSES)}",
            )
        meta = app.state.store.update_meta(session_id, settings_patch={"status": status})
        return {"id": session_id, "settings": meta["settings"]}

    @app.post("/api/session/{session_id}/analyze")
    def analyze(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        state = app.state.intelligence.analyze(session_id)
        if state is None:
            raise HTTPException(status_code=502, detail="intelligence provider did not return valid state")
        _state, rev = app.state.store.load_state(session_id)
        return {"state": state, "rev": rev}

    def brd_variant(value: Any) -> str:
        if value in (None, ""):
            return brd.DEFAULT_VARIANT
        if value not in brd.VARIANTS:
            raise HTTPException(
                status_code=422,
                detail=f"variant must be one of {', '.join(brd.VARIANTS)}",
            )
        return value

    def stored_package(session_id: str) -> dict[str, Any] | None:
        """The backlog, when one exists, so the BRD can trace to it."""
        try:
            return app.state.delivery_repo.load(session_id)
        except (DeliveryNotFound, DeliveryValidationError):
            return None

    @app.post("/api/session/{session_id}/brd")
    async def brd_markdown(session_id: str,
                           payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """Generate one BRD variant. Both variants share one cached narrative."""
        known_session(session_id)
        body = payload if isinstance(payload, dict) else {}
        variant = brd_variant(body.get("variant"))
        markdown = await asyncio.to_thread(
            generate_brd, session_id, app.state.store, app.state.provider,
            variant=variant, regenerate=bool(body.get("regenerate")),
            delivery_package=stored_package(session_id),
        )
        return {"markdown": markdown, "variant": variant,
                "variants": list(brd.VARIANTS)}

    DOCX_MEDIA_TYPE = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    MAX_DIAGRAM_PAYLOAD_BYTES = 20 * 1024 * 1024

    def diagram_images_from(payload: dict[str, Any] | None) -> dict[str, str]:
        """Extract {diagram id: png base64}, bounding the total decoded size."""
        if not isinstance(payload, dict) or not isinstance(payload.get("diagrams"), list):
            return {}
        images: dict[str, str] = {}
        total = 0
        for item in payload["diagrams"]:
            if not isinstance(item, dict):
                continue
            diagram_id = item.get("id")
            png_base64 = item.get("png_base64")
            if not isinstance(diagram_id, str) or not isinstance(png_base64, str) or not png_base64:
                continue
            total += len(png_base64) * 3 // 4  # decoded-size estimate
            if total > MAX_DIAGRAM_PAYLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="embedded diagram images exceed the 20 MB limit",
                )
            images[diagram_id] = png_base64
        return images

    async def render_brd_docx(session_id: str, images: dict[str, str],
                              variant: str) -> FileResponse:
        output = app.state.store.scratch_dir(session_id) / f"brd-{variant}.docx"
        path = await asyncio.to_thread(
            delivery_call,
            lambda: export_brd_docx(
                session_id, app.state.store, app.state.provider, output,
                diagram_images=images, variant=variant,
                delivery_package=stored_package(session_id),
            ),
        )
        return FileResponse(
            path,
            media_type=DOCX_MEDIA_TYPE,
            filename=f"{session_id}-brd-{variant}.docx",
        )

    @app.get("/api/session/{session_id}/brd.docx")
    async def brd_docx(session_id: str, variant: str | None = None) -> FileResponse:
        known_session(session_id)
        return await render_brd_docx(session_id, {}, brd_variant(variant))

    @app.post("/api/session/{session_id}/brd.docx")
    async def brd_docx_with_diagrams(
        session_id: str, variant: str | None = None,
        payload: dict[str, Any] | None = Body(default=None)
    ) -> FileResponse:
        """BRD export with browser-rendered diagram PNGs embedded when valid."""
        known_session(session_id)
        body = payload if isinstance(payload, dict) else {}
        chosen = brd_variant(variant if variant is not None else body.get("variant"))
        return await render_brd_docx(session_id, diagram_images_from(payload), chosen)

    @app.get("/api/session/{session_id}/stories.docx")
    async def stories_docx(session_id: str) -> FileResponse:
        known_session(session_id)

        def render() -> Path:
            package = app.state.delivery_repo.load(session_id)
            session = app.state.store.load_session(session_id)
            output = app.state.store.scratch_dir(session_id) / "backlog.docx"
            build_stories_docx(package, session).save(output)
            return output

        path = await asyncio.to_thread(delivery_call, render)
        return FileResponse(
            path,
            media_type=DOCX_MEDIA_TYPE,
            filename=f"reqpilot-backlog-{session_id}.docx",
        )

    @app.get("/api/session/{session_id}/stories.csv")
    def stories_csv_export(session_id: str) -> Response:
        known_session(session_id)
        package = delivery_call(lambda: app.state.delivery_repo.load(session_id))
        return Response(
            content=stories_csv(package),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition":
                    f'attachment; filename="reqpilot-backlog-{session_id}.csv"',
            },
        )

    @app.get("/api/session/{session_id}/stories")
    def get_stories(session_id: str) -> dict[str, Any]:
        known_session(session_id)
        settings = app.state.store.load_settings(session_id)
        try:
            package = app.state.story_service.get(session_id)
        except DeliveryNotFound:
            # An empty backlog is a valid pre-generation workspace state.
            package = {"version": 1, "revision": 0, "title": "",
                       "format": settings["story_format"], "epics": [], "stories": []}
        return {**package, "formats": story_formats.format_choices()}

    @app.post("/api/session/{session_id}/stories")
    @app.post("/api/session/{session_id}/stories/generate")
    async def generate_stories(session_id: str,
                               payload: dict[str, Any] | None = Body(default=None)
                               ) -> dict[str, Any]:
        known_session(session_id)
        body = payload if isinstance(payload, dict) else {}
        chosen = body.get("format") or body.get("story_format")
        if chosen is not None and chosen not in story_formats.FORMATS:
            raise HTTPException(
                status_code=422,
                detail=f"format must be one of {', '.join(story_formats.FORMATS)}",
            )
        result = await asyncio.to_thread(
            delivery_call,
            lambda: app.state.story_service.generate(session_id, story_format=chosen),
        )
        result["formats"] = story_formats.format_choices()
        return result

    @app.patch("/api/session/{session_id}/epics/{epic_id}")
    def update_epic(session_id: str, epic_id: str,
                    payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        known_session(session_id)
        return delivery_call(
            lambda: app.state.story_service.update_epic(session_id, epic_id, payload)
        )

    @app.delete("/api/session/{session_id}/epics/{epic_id}")
    def delete_epic(session_id: str, epic_id: str) -> dict[str, Any]:
        known_session(session_id)
        return delivery_call(
            lambda: app.state.story_service.delete_epic(session_id, epic_id)
        )

    @app.patch("/api/session/{session_id}/stories/{story_id}")
    def update_story(session_id: str, story_id: str,
                     payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        known_session(session_id)
        return delivery_call(
            lambda: app.state.story_service.update_story(session_id, story_id, payload)
        )

    @app.delete("/api/session/{session_id}/stories/{story_id}")
    def delete_story(session_id: str, story_id: str) -> dict[str, Any]:
        known_session(session_id)
        return delivery_call(
            lambda: app.state.story_service.delete_story(session_id, story_id)
        )

    @app.post("/api/session/{session_id}/stories/merge")
    def merge_stories(session_id: str,
                      payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        known_session(session_id)
        target_id = payload.get("target_id")
        source_ids = payload.get("source_ids")
        if not isinstance(target_id, str) or not isinstance(source_ids, list):
            raise HTTPException(
                status_code=422, detail="target_id and source_ids are required"
            )
        return delivery_call(
            lambda: app.state.story_service.merge_stories(
                session_id, target_id, source_ids
            )
        )

    @app.post("/api/session/{session_id}/stories/override")
    def story_override(session_id: str,
                       payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Compact browser adapter over the explicit story resource routes."""
        known_session(session_id)
        action = payload.get("action")
        ids = payload.get("ids", [payload.get("id")])
        if (not isinstance(ids, list) or not ids
                or not all(isinstance(value, str) and value for value in ids)):
            raise HTTPException(status_code=422, detail="one or more story ids are required")
        if action == "delete":
            package: dict[str, Any] | None = None
            for story_id in ids:
                package = delivery_call(
                    lambda story_id=story_id: app.state.story_service.delete_story(
                        session_id, story_id
                    )
                )
            return package or {}
        if action == "merge":
            return delivery_call(
                lambda: app.state.story_service.merge_stories(
                    session_id, ids[0], ids[1:]
                )
            )
        if action == "edit":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                raise HTTPException(status_code=422, detail="edit text is required")
            return delivery_call(
                lambda: app.state.story_service.update_story(
                    session_id, ids[0], {"i_want": text}
                )
            )
        raise HTTPException(status_code=422, detail="action must be edit, delete, or merge")

    @app.get("/api/config/status")
    def configuration_status() -> dict[str, Any]:
        provider_name = app.state.provider.name
        server_speech = app.state.asr_factory is not default_asr_factory or speech_available()
        # A provider is "ready" when it has whatever credential it needs;
        # ollama and mock need none.
        provider_keys = {
            "groq": config.GROQ_API_KEY,
            "anthropic": config.ANTHROPIC_API_KEY,
            "gemini": config.GEMINI_API_KEY,
            "openrouter": config.OPENROUTER_API_KEY,
        }
        provider_ready = (provider_name in {"ollama", "mock"}
                          or bool(provider_keys.get(provider_name)))
        if app.state.jira_client is not None:
            jira = app.state.jira_client.config.safe_dict()
        else:
            jira = {
                "configured": all(os.environ.get(key, "").strip() for key in (
                    "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_PROJECT_KEY"
                )),
                "base_url": os.environ.get("JIRA_BASE_URL", "").strip(),
                "project_key": os.environ.get("JIRA_PROJECT_KEY", "").strip(),
            }
        return {
            "provider": {"name": provider_name, "configured": provider_ready},
            "local_only": provider_name in {"ollama", "mock"},
            "asr": {
                "status": "ready" if server_speech else "models_missing",
                "ready": server_speech,
            },
            # The browser picks its capture path from this: server-side speech
            # where the models are installed, its own recognition otherwise.
            "capture": {
                "server_speech": server_speech,
                "modes": ["server", "browser"] if server_speech else ["browser"],
                "default": "server" if server_speech else "browser",
            },
            "jira": jira,
            "storage": backends.describe(app.state.store.backend),
            "story_formats": story_formats.format_choices(),
            "brd_variants": list(brd.VARIANTS),
            "analysis_depths": list(session_settings.ANALYSIS_DEPTHS),
            "analysis_focuses": list(session_settings.ANALYSIS_FOCUSES),
        }

    @app.get("/api/jira/status")
    async def jira_status() -> dict[str, Any]:
        client, owned = jira_for()
        try:
            return await asyncio.to_thread(delivery_call, client.status)
        finally:
            if owned:
                client.close()

    @app.post("/api/session/{session_id}/jira/preview")
    async def jira_preview(session_id: str,
                           payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        known_session(session_id)
        project_key = payload.get("project_key", "")
        if not isinstance(project_key, str):
            raise HTTPException(status_code=422, detail="project_key must be a string")
        scope = payload.get("scope", "all")
        if scope not in {"all", "selected"}:
            raise HTTPException(status_code=422, detail="scope must be all or selected")
        story_ids = payload.get("story_ids") if scope == "selected" else None
        if scope == "selected" and not story_ids:
            raise HTTPException(
                status_code=422, detail="select at least one story for selected scope"
            )
        # Preview is a pure local plan. Do not require credentials or contact a
        # Jira site merely to let the analyst inspect issue fields. When Jira is
        # not configured, a non-routable placeholder client supplies only the
        # project/issue-type configuration consumed by JiraSyncService.preview.
        try:
            client, owned = jira_for(project_key)
        except HTTPException as exc:
            if exc.status_code != 503 or not project_key.strip():
                raise
            client = JiraCloudClient(JiraConfig(
                base_url="https://preview.invalid",
                email="",
                api_token="",
                project_key=project_key.strip().upper(),
                epic_issue_type=os.environ.get("JIRA_EPIC_ISSUE_TYPE", "Epic"),
                story_issue_type=os.environ.get("JIRA_STORY_ISSUE_TYPE", "Story"),
            ))
            owned = True
        try:
            result = await asyncio.to_thread(
                delivery_call,
                lambda: JiraSyncService(app.state.delivery_repo, client).preview(
                    session_id, story_ids=story_ids
                ),
            )
        finally:
            if owned:
                client.close()
        result["issues"] = [_jira_issue_view(item) for item in result["operations"]]
        result["story_ids"] = story_ids
        return result

    @app.post("/api/session/{session_id}/jira/sync")
    @app.post("/api/session/{session_id}/jira/export")
    async def jira_sync(session_id: str,
                        payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        known_session(session_id)
        project_key = payload.get("project_key", "")
        if not isinstance(project_key, str):
            raise HTTPException(status_code=422, detail="project_key must be a string")
        dry_run = payload.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise HTTPException(status_code=422, detail="dry_run must be a boolean")
        story_ids = payload.get("story_ids")
        supplied_preview = payload.get("preview")
        if story_ids is None and isinstance(supplied_preview, dict):
            story_ids = supplied_preview.get("story_ids")
        client, owned = jira_for(project_key)
        try:
            result = await asyncio.to_thread(
                delivery_call,
                lambda: JiraSyncService(app.state.delivery_repo, client).sync(
                    session_id, dry_run=dry_run, story_ids=story_ids
                ),
            )
        finally:
            if owned:
                client.close()
        result["issues"] = [_jira_issue_view(item) for item in result["operations"]]
        result["created_count"] = result.get("counts", {}).get("create", 0)
        return result

    @app.get("/api/sessions")
    def list_sessions() -> list[dict[str, Any]]:
        return app.state.store.list_sessions()

    @app.post("/api/session/{session_id}/override")
    def override(session_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        known_session(session_id)
        if payload.get("action") not in {"pin", "dismiss", "edit"}:
            raise HTTPException(status_code=422, detail="action must be pin, dismiss, or edit")
        if not isinstance(payload.get("kind"), str) or not isinstance(payload.get("id"), str):
            raise HTTPException(status_code=422, detail="kind and id are required strings")
        app.state.store.append_override(session_id, payload)
        state, rev = app.state.store.load_state(session_id)
        updated = json.loads(json.dumps(state))
        _apply_overrides(updated, state, [payload])
        rev += 1
        app.state.store.snapshot_state(session_id, updated, rev)
        return {"state": updated, "rev": rev}

    @app.websocket("/ws/session/{session_id}")
    async def session_socket(websocket: WebSocket, session_id: str) -> None:
        try:
            app.state.store.session_id(session_id)
        except (KeyError, ValueError):
            await websocket.close(code=4404)
            return
        await websocket.accept()
        loop = asyncio.get_running_loop()
        events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        running = False

        def emit(event: dict[str, Any]) -> None:
            """Queue one event from either the loop thread or an ASR worker.

            Ordering matters at shutdown: the terminator is queued directly
            from the loop thread, so an event emitted there (an ASR startup
            failure, for instance) must be queued directly too or it would be
            scheduled after the terminator and never reach the browser.
            """
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if on_loop:
                events.put_nowait(event)
            else:
                loop.call_soon_threadsafe(events.put_nowait, event)

        def on_partial(text: str, utterance_id: int) -> None:
            emit({"type": "partial", "text": text, "utterance_id": utterance_id})

        def on_final(utterance: Utterance) -> None:
            app.state.store.append_utterance(session_id, utterance)
            emit({"type": "final", **utterance.to_json(), "utterance_id": utterance.id})
            state = app.state.intelligence.maybe_analyze(session_id)
            if state is not None:
                _state, rev = app.state.store.load_state(session_id)
                emit({"type": "state", "state": state, "rev": rev})

        async def send_events() -> None:
            while True:
                event = await events.get()
                if event is None:
                    return
                await websocket.send_json(event)

        sender = asyncio.create_task(send_events())
        asr: AsrEngine | None = None
        try:
            # Resuming a saved session continues its transcript rather than
            # restarting the ids and the clock (see AsrEngine).
            first_id, elapsed = app.state.store.transcript_cursor(session_id)
            try:
                asr = await asyncio.to_thread(
                    app.state.asr_factory, on_partial=on_partial, on_final=on_final,
                    first_utterance_id=first_id, time_offset=elapsed,
                )
            except Exception as exc:
                # The browser must be told why capture cannot start, and the
                # socket must then close rather than leave the analyst waiting.
                # Drain the queue before closing so the error is actually sent.
                emit({"type": "error", "where": "asr", "message": str(exc)})
                events.put_nowait(None)
                await sender
                await websocket.close(code=1011)
                return
            emit({"type": "ready", "first_utterance_id": first_id,
                  "elapsed": elapsed})
            emit({"type": "status", "asr": "running", "engine": "idle",
                  "provider": app.state.provider.name})

            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                raw = message.get("bytes")
                if raw is not None:
                    if not running:
                        continue
                    if len(raw) % 4:
                        emit({"type": "error", "where": "asr",
                              "message": "PCM binary payload length must be a multiple of 4"})
                        continue
                    import numpy as np

                    pcm = np.frombuffer(raw, dtype="<f4").copy()
                    if not np.all(np.isfinite(pcm)):
                        emit({"type": "error", "where": "asr",
                              "message": "PCM payload contains NaN or infinity"})
                        continue
                    try:
                        await asyncio.to_thread(asr.feed, pcm)
                    except Exception as exc:
                        running = False
                        emit({"type": "error", "where": "asr", "message": str(exc)})
                    continue

                text = message.get("text")
                try:
                    control = json.loads(text or "")
                except json.JSONDecodeError:
                    emit({"type": "error", "where": "asr", "message": "invalid control JSON"})
                    continue
                command = control.get("type")
                if command == "start":
                    running = True
                    app.state.store.update_meta(
                        session_id, settings_patch={"status": "recording"})
                elif command == "pause":
                    running = False
                    app.state.store.update_meta(
                        session_id, settings_patch={"status": "paused"})
                elif command == "resume":
                    running = True
                    app.state.store.update_meta(
                        session_id, settings_patch={"status": "recording"})
                elif command == "stop":
                    running = False
                    app.state.store.update_meta(
                        session_id, settings_patch={"status": "stopped"})
                    try:
                        await asyncio.to_thread(asr.flush)
                    except Exception as exc:
                        emit({"type": "error", "where": "asr", "message": str(exc)})
                        continue
                    state = await asyncio.to_thread(app.state.intelligence.analyze, session_id)
                    if state is not None:
                        _state, rev = app.state.store.load_state(session_id)
                        emit({"type": "state", "state": state, "rev": rev})
                    else:
                        emit({"type": "error", "where": "provider",
                              "message": "final analysis did not return valid state"})
                elif command == "ping":
                    emit({"type": "pong"})
                else:
                    emit({"type": "error", "where": "asr",
                          "message": f"unknown control type {command!r}"})
        except WebSocketDisconnect:
            pass
        finally:
            if running and asr is not None:
                try:
                    await asyncio.to_thread(asr.flush)
                except Exception:
                    pass
            events.put_nowait(None)
            try:
                await sender
            except (WebSocketDisconnect, RuntimeError):
                sender.cancel()

    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        # Mounted last so API and WebSocket routes retain precedence.
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")
    return app


MAX_UTTERANCE_BATCH = 50
MAX_UTTERANCE_CHARS = 4000


def _seconds(value: Any, fallback: float) -> float:
    """A finite, non-negative session-relative time, or the fallback."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return fallback
    return number


def _context_view(document: dict[str, Any]) -> dict[str, Any]:
    """Briefing-document summary for the UI: identity and size, not the body."""
    text = str(document.get("text", ""))
    return {
        "id": document.get("id", ""),
        "name": document.get("name", ""),
        "kind": document.get("kind", "document"),
        "added": document.get("added", ""),
        "characters": len(text),
        "preview": text[:280],
    }


def _jira_issue_view(operation: dict[str, Any]) -> dict[str, Any]:
    """Small, secret-free shape consumed by the browser preview."""
    fields = operation.get("fields", {})
    parent = fields.get("parent", {}) if isinstance(fields, dict) else {}
    return {
        "local_id": operation.get("local_id", ""),
        "issue_type": str(operation.get("kind", "issue")).title(),
        "summary": fields.get("summary", "") if isinstance(fields, dict) else "",
        "parent": parent.get("key", "") if isinstance(parent, dict) else "",
        "action": operation.get("action", ""),
        "jira_key": operation.get("jira_key"),
    }


app = create_app()


def main() -> None:  # pragma: no cover - exercised by launchers
    import uvicorn

    uvicorn.run("src.server:app", host=config.HOST, port=config.PORT, reload=False)


if __name__ == "__main__":
    main()
