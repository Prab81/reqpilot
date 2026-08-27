# CHANGELOG — ReqPilot

## 2026-08-27 — Workshop preparation, BABOK BRD, story formats, history, and a hosted build

**Before the workshop.** Sessions carry settings that shape every analysis pass and survive a reopen: analysis depth (high level / balanced / detailed), focus, target delivery platform plus its capability notes, story format, and tags. Depth answers a copilot that drilled into minutiae — balanced is the default and caps questions per requirement. A named platform turns capability limits into `platform` gaps and questions rather than silent guesses. Briefing documents can be uploaded per session and seed a baseline canvas (`POST /api/session/{id}/baseline`) the room can react to; they stay background and never become transcript evidence.

**Process maps.** The safe Mermaid subset now admits `subgraph` swimlanes and `LR` direction, so cross-functional maps show each actor in a lane. Diagrams carry an `as_is`/`to_be` phase and lane names, and the canvas groups them by phase with full-width horizontal scrolling — the narrow column made lane labels unreadable. Nested and unbalanced lanes are rejected or repaired; styling, click handlers, and HTML remain rejected.

**Questions.** Status may now advance from the transcript — `asked` when the room asks, `answered` when the transcript answers — so the analyst is not left tidying the queue. Status only moves forward, a parked question stays parked, and an explicit analyst override always wins.

**BRD.** Rebuilt around a shared section model that Markdown and DOCX both render, in a BABOK-aligned structure, in two variants from one cached narrative: a detailed working document and an executive summary. Prose and list budgets are enforced at render time so a one-hour workshop cannot produce a fifty-page report. New sections: objectives, scope in/out, stakeholder analysis with involvement, gap analysis, platform fit, business rules, data requirements, separated assumptions/constraints/dependencies, risks, a traceability matrix, and a glossary. Requirement categories partition the sections exhaustively, so an uncategorised requirement cannot silently disappear.

**Backlog.** Five story formats — user story, BDD scenarios, test-first (TDD), job story, technical enabler — over one story shape, so switching format keeps every requirement and evidence link. Word, CSV, and Jira render the chosen format.

**History.** A full page replacing the sessions dialog: search, tag filters, what each session captured and generated, rename, retag, delete, and resume. A resumed session continues the same transcript rather than restarting utterance ids and the session clock.

**Hosted build.** Session persistence moved behind a storage backend (filesystem or an Upstash-compatible KV store); the speech stack is imported lazily; and browser speech recognition posts finished segments over REST where no server-side model exists. `api/index.py` and `vercel.json` deploy the result; without a linked KV store the app still runs and says plainly that history will not survive. See `docs/DEPLOYMENT.md`.

**Bugs found and fixed along the way.**
- A failing speech engine emitted its error *after* the queue terminator, so the browser saw nothing and waited forever on a socket that never spoke again.
- A resumed session restarted utterance ids and the clock at zero, colliding with evidence the canvas already referenced.
- Requirements with no category, and diagrams with no phase, fell out of every BRD section — the exact sessions captured before those fields existed.
- The session name was replaced by "Untitled discovery" until the first analysis produced a title of its own.
- `validate_package`'s narrative check was vacuous, because the display helper it used falls back to the story title.

Suite: 230 passed, 1 skipped. Verified end to end in a real browser (setup → baseline → canvas → swimlanes → both BRD variants → BDD backlog → history rename/tag/search) and in the exact serverless dependency set with numpy, sherpa-onnx, and soundfile absent.

## 2026-07-16 — Backlog exports and BRD diagram images
- Epics & stories now export as a styled Word backlog document and a flat RFC 4180 CSV (`GET /api/session/{id}/stories.docx|.csv`), with download controls in the Epics & stories tab; the BRD Word download posts the canvas-rendered Mermaid diagrams as PNGs (`POST /api/session/{id}/brd.docx`) so they embed as images with captions and evidence, falling back to text lines when images are absent or invalid. Suite: 125 passed, 1 skipped.

## 2026-07-16 — Local MVP shipped and verified
- Live mic pipeline: browser AudioWorklet capture → energy VAD → InkVoice-derived dual-model ASR (Zipformer partials + Parakeet punctuated finals, ≤19 s chunked decode). Human mic smoke (E2E-05) pending.
- Transcript import: paste / TXT / VTT (Teams) / DOCX with speaker + timestamp preservation.
- Intelligence: provider-pluggable (Groq/Anthropic/Ollama/mock) analysis → validated SessionState (summary, requirements, decisions, questions, diagrams, metrics, gaps) with stable IDs and durable analyst overrides; safe-subset Mermaid validation/normalization.
- Delivery: BRD (Markdown + styled DOCX) with timestamp evidence; epics/user stories with Gherkin ACs and traceability; Jira Cloud v3 preview + idempotent sync (contract-tested; real sync awaits credentials).
- Verification: 114 automated tests passed + 3 opt-in real-model ASR tests passed; independent live E2E on 2026-07-16 (import → local Ollama qwen3:8b analysis → canvas → BRD → stories) confirmed by main session.
- Known limitation observed: small local models can hallucinate quantitative values (metric peak invented in smoke test) — quantitative items should be verified against evidence utterances before use.

## 2026-07-16 — Project pivots and scope decisions
- ReqPilot defined (successor to paused TranslatorFlow); PRD v1.0→v1.2; renamed from dictation-typo "Ritu".
- Live-first mic-only scope (system-audio loopback deferred, workplace-prohibited); foundation = InkVoice engine port, not Meetily fork.
