# ReqPilot architecture

The browser is the user interface, FastAPI owns the session and delivery
workflows, and a storage backend decides where session documents are kept.

Two deployment shapes share every line of session, analysis, and delivery
code; they differ only in where speech recognition happens and where sessions
live. See `docs/DEPLOYMENT.md`.

## System overview

```text
Browser UI
  |-- Prepare: session settings + briefing documents -> baseline canvas
  |-- Capture: local speech engine over a WebSocket,
  |            or browser recognition posting utterances over REST
  |-- Import: paste or upload TXT / VTT / DOCX
  |-- Render: transcript, canvas, process maps, questions, BRD,
  |           backlog, Jira preview, session history
  |
  +-- WebSocket /ws/session/{id} (live PCM + events)   [local build only]
  +-- REST /api/... (session, capture, import, delivery, configuration)
          |
FastAPI server
  |-- Audio: energy VAD -> streaming Zipformer -> Parakeet finals
  |           (imported lazily; absent in the hosted build)
  |-- Intelligence: settings + briefing + rolling transcript
  |                 -> configured LLM -> validated state
  |-- Delivery: BABOK BRD (Markdown/DOCX, two variants)
  |             -> epics/stories in five formats -> Jira Cloud v3
  +-- Persistence: a storage backend (filesystem or key-value)
```

## Source layout

```text
api/
  index.py                  serverless entry point (ASGI app)
  requirements.txt          serverless dependency set (no speech stack)
src/
  server.py                 FastAPI REST, WebSocket, static UI
  config.py                 environment and model paths
  audio/                    VAD, ASR decoders, live orchestration
  intelligence/             providers, prompts, state, BRD, analysis loop
  importers/                safe TXT, VTT, DOCX, and paste parsing
  delivery/                 formats, stories, overrides, DOCX, Jira
  sessions/                 settings, storage backends, session store
  web/                      accessible responsive browser application
    speech.js               browser speech capture and utterance batching
scripts/
  fetch_models.py           model bootstrap
  diagnose.py               non-destructive readiness checks
  build_offline_bundle.py   source + wheelhouse + model archive
  bundle_parts.py           checksummed split/reassembly
```

## Session settings

Settings live in `meta.json` and shape the whole pipeline, so a session
reopened months later resumes with the behaviour it was captured under:

- `analysis_depth` — `high_level`, `balanced` (default), or `detailed`. This is
  the answer to a copilot that drills into minutiae: it caps how many
  clarifying questions a requirement may attract and how far they may probe.
- `analysis_focus` — functional, functional plus integrations, or process.
- `platform` and `platform_notes` — the delivery platform the solution must fit.
  When set, requirements outside its capabilities become gaps with category
  `platform`, and uncertainty becomes a `platform` question rather than a guess.
- `story_format` — the backlog format (see Delivery model).
- `tags` and `status` — what the history page filters and reports on.

## Pre-session context

Briefing documents (scope notes, current-state documentation, prior
requirements) are stored per session in `context.jsonl` and injected into every
analysis prompt as background. `POST /api/session/{id}/baseline` runs one pass
over them alone, so the workshop opens on a canvas the room can react to.

Baseline requirements carry `source: "context"` and an empty evidence list, and
the server strips any evidence a provider invents for them: nothing said in a
document is transcript evidence. The analysis watermark is deliberately left
untouched, so the first live pass still sees every utterance.

## Capture contract

`GET /api/config/status` reports `capture.default`, and the browser picks its
path from it. Neither path can renumber evidence the canvas already refers to:
utterance ids and timestamps are assigned server-side and continue the
session's existing transcript.

- **Server speech** (local build): PCM over the WebSocket, as below.
- **Browser speech** (hosted build): the browser's recognizer produces the
  text, and `POST /api/session/{id}/utterances` stores it. Segments are
  batched on a short timer, and a failed request re-queues them rather than
  losing what was said.

## Resume

`transcript_cursor()` returns the next utterance id and the elapsed session
clock. A resumed capture continues both, so a workshop that runs over several
sittings keeps one coherent transcript instead of restarting at U1 / 00:00 and
colliding with the evidence already recorded.

## Live audio contract

The browser requests microphone access only after the analyst starts a live
session. An AudioWorklet downsamples browser audio to float32, mono, 16 kHz PCM
and sends binary frames to `/ws/session/{session_id}`.

Text control messages are `start`, `stop`, `pause`, `resume`, and `ping`.
Server events include `ready`, `partial`, `final`, `state`, `status`, `error`,
and `pong`. Audio is not retained; finalized utterances are persisted.

The server uses 300 ms VAD pre-roll and 800 ms hangover. Streaming Zipformer
produces partial text. Parakeet-TDT produces punctuated finals in chunks no
longer than 19 seconds.

## Import contract

`POST /api/session/import` accepts either multipart `file` or form `text`, plus
an optional title and filename. Input is capped at 10 MiB. Supported forms:

- plain text and copied Teams/Copilot text;
- WebVTT, including Teams cue metadata and speaker labels;
- DOCX paragraphs.

VTT timestamps are preserved. Other inputs receive deterministic synthetic
timestamps. DOCX parsing rejects unsafe ZIP paths, excessive archive expansion,
and malformed documents. The original upload is not retained.

## Intelligence state

Each analysis pass returns a full state containing title, summary,
requirements, decisions, open questions, process diagrams, metrics, and gaps.
IDs remain stable across passes. Analyst edits, pins, dismissals, and question
statuses are reapplied after every model response.

Model responses are untrusted. They are schema-checked before persistence.
Mermaid is restricted to a small flowchart allow-list; scripts, links, styling,
subgraphs, comments, and directives are rejected. Harmless unquoted edge labels
are normalized into the safe quoted form before validation.

## Provider boundary

`LlmProvider.complete_json()` is implemented by Groq, Anthropic, Ollama, and a
deterministic test provider. Speech always remains local. In Ollama mode the
analysis text remains local as well. Cloud modes send only prompt text to the
selected provider and require an explicit API key.

## BRD model

The BRD is assembled once as an ordered list of `Section` blocks and then
rendered, so Markdown and DOCX always agree on structure, numbering, and
content; a renderer only decides how a block looks.

The LLM writes the narrative sections. Everything structural — requirement
tables, the decisions log, the traceability matrix, every `[mm:ss]` evidence
reference — is assembled from the stored state, so a requirement can never go
missing because a provider was terse or failed outright. The section order
follows BABOK: need and objectives, scope, stakeholders, current state, future
state, gap analysis, business / stakeholder / functional requirements, business
rules, data, NFRs, assumptions-constraints-dependencies, risks, decisions, open
items, traceability, appendices.

Two variants share one cached narrative, so switching between them is instant
and never shows two different accounts of the same meeting:

- `summary` — the sponsor's read: outcome, scope, the shape of the change, the
  requirements that were settled, and what is still open.
- `detailed` — the working document, held to a medium depth. Prose and list
  budgets are enforced at render time, so an over-eager provider still cannot
  turn a one-hour workshop into a fifty-page report.

Requirement categories partition across the detailed sections exhaustively; an
unrecognised or missing category falls back to `functional` so a requirement
captured before categories existed cannot silently disappear.

## Delivery model

Backlogs are generated in one of five formats: `user_story`, `bdd`, `tdd`,
`job_story`, or `technical`. One story shape carries all of them — the format
decides the sentence at the top and how the Given/When/Then criteria are
labelled and rendered — so switching format never costs the requirement and
evidence links. Word, CSV, and Jira all render the chosen format. Story edits,
deletions, and merges are stored as overrides and survive regeneration.

Jira integration uses the Jira Cloud REST API v3. Preview never contacts Jira.
Sync creates parent epics before stories and records the resulting issue keys
in the session delivery snapshot. Later syncs update those keys instead of
creating duplicates. Secrets are loaded from the environment and never
returned by status endpoints.

## Persistence

`SessionStore` works in whole documents and delegates where they live to a
storage backend. That indirection exists for one reason: the local build writes
to disk, and a hosted deployment has no durable disk to write to.

```text
{session_id}/
  meta.json               id, title, started, updated, settings
  utterances.jsonl        the transcript
  context.jsonl           pre-session briefing documents
  state.json              rev, state, analysis watermark, ID high-water marks
  overrides.jsonl         when analyst overrides exist
  brd_narrative.json      the cached BRD narrative
  delivery.json           the generated backlog
  jira-mapping.json       local id -> Jira issue key
```

- `FileBackend` — the local default, under `REQPILOT_DATA_DIR`. Appends flush
  per line so a crash loses at most the line being written; whole documents are
  written to a temp file and `os.replace`d so a reader never sees a torn file.
- `KvBackend` — an Upstash-compatible Redis REST store, selected by
  `KV_REST_API_URL` and `KV_REST_API_TOKEN`. One HTTP call per operation, which
  suits a serverless function with no disk and no pool to keep warm.

A deployment with neither still runs, on a temporary directory, and reports
`storage.durable: false` so the UI can say plainly that history will not
survive rather than losing a workshop silently.

Generated exports are transient and go to a scratch directory, never into the
session store.

Analysis watermarks and ID high-water marks are persisted so a restart does not
replay or renumber existing content.

## Security boundaries

- The server binds to `127.0.0.1` by default.
- Session ids from URLs are validated against a strict pattern before any
  storage access, and derived-artifact names against an allow-list.
- `.env`, session data, build output, and credentials are ignored by Git.
- Upload validation prevents path traversal and unsafe DOCX archive expansion.
- Mermaid and model JSON are allow-list validated before browser rendering.
- Jira export requires an explicit configured project and user action.
- System-audio loopback and automatic meeting joining are deliberately absent.
- Briefing documents are background, never evidence: the server strips any
  transcript evidence a provider invents for a baseline item.
- Browser speech recognition sends audio to the browser vendor's service. The
  local build never does; the difference is documented in `docs/DEPLOYMENT.md`
  because it matters for confidential workshops.

## API summary

```text
POST   /api/session                         body {"title", "settings"}
POST   /api/session/import
GET    /api/sessions
GET    /api/session/{id}                    detail for the history page
DELETE /api/session/{id}
GET    /api/session/{id}/settings
PATCH  /api/session/{id}/settings           rename, retag, reconfigure
GET    /api/session/{id}/context
POST   /api/session/{id}/context            briefing document (file or text)
DELETE /api/session/{id}/context/{doc_id}
POST   /api/session/{id}/baseline           seed the canvas before the room
POST   /api/session/{id}/utterances         browser-captured transcript
POST   /api/session/{id}/status             recording | paused | stopped
GET    /api/session/{id}/state
GET    /api/session/{id}/transcript
POST   /api/session/{id}/analyze
POST   /api/session/{id}/override
POST   /api/session/{id}/brd                body {"variant", "regenerate"}
GET    /api/session/{id}/brd.docx?variant=
POST   /api/session/{id}/brd.docx           body {"diagrams":[{"id","png_base64"}], "variant"}
POST   /api/session/{id}/stories/generate   body {"format"}
GET    /api/session/{id}/stories
GET    /api/session/{id}/stories.docx
GET    /api/session/{id}/stories.csv
PATCH  /api/session/{id}/epics/{epic_id}
DELETE /api/session/{id}/epics/{epic_id}
PATCH  /api/session/{id}/stories/{story_id}
DELETE /api/session/{id}/stories/{story_id}
POST   /api/session/{id}/stories/merge
POST   /api/session/{id}/jira/preview
POST   /api/session/{id}/jira/sync
GET    /api/config/status
GET    /api/jira/status
```

## Deferred external validation

Physical microphone permission and audio quality require a human using the
actual device. The macOS launcher requires Mac hardware. Jira's contract is
automated, but a real sync requires the user's Jira credentials and project.
