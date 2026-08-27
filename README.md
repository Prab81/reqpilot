# ReqPilot

ReqPilot is a requirements elicitation copilot for business analysts. It listens
to an in-room workshop through the microphone or imports an existing
Teams/Copilot transcript, then maintains a live transcript, a visual
requirements canvas the room can watch, targeted clarifying questions, a
traceable BABOK business requirements document, and a delivery-ready backlog.

It runs in two shapes — a local-first build that transcribes on your machine,
and a hosted build where the browser transcribes instead. Both run the same
session, analysis, and delivery code. See `docs/DEPLOYMENT.md`.

ReqPilot runs beside Microsoft Teams rather than inside it. It does not join a
meeting, install a Teams application, or capture system audio. For remote work
meetings, use the organisation-approved Teams transcript export after the
meeting. For in-person workshops, use live microphone mode with participant
knowledge and consent.

## Product modes

### Before the workshop

- Name and tag the session, and choose how deeply the copilot should probe:
  high level, balanced, or detailed. Balanced is the default and deliberately
  stops short of field-level minutiae.
- Name the delivery platform (Pega, Salesforce, ServiceNow, anything) and paste
  its capability constraints. Requirements that sit outside what the platform
  offers are then raised as platform-fit gaps rather than passing silently.
- Upload the briefing documents — scope notes, current-state documentation,
  prior requirements — and ReqPilot builds a baseline canvas the room can react
  to instead of starting blank. Briefing content stays background: it never
  becomes transcript evidence.

### Live workshop

- Microphone capture with explicit permission: local speech models where they
  are installed, the browser's own recognizer otherwise.
- Live one-page canvas containing summary, requirements, decisions, gaps,
  process maps, and metrics — shareable on the room's screen as it fills in.
- Cross-functional process maps in swimlanes, kept separate for the current
  (as-is) and future (to-be) state, alongside the charts the discussion
  supports.
- Copilot questions targeted at actors, data, volumes, exceptions, NFRs,
  acceptance, process, scope, and platform fit. Questions mark themselves as
  asked and answered as the conversation covers them; the analyst can park
  anything not worth pursuing, and the analyst's judgement always wins.
- Gaps, conflicts, and platform-fit concerns on a watch list, with both sides
  of a contradiction cited.
- Pause and resume mid-session, or stop and resume days later — a workshop that
  runs across several sittings keeps one continuous transcript.

### Transcript import

- Paste Teams/Copilot text or upload TXT, Microsoft Teams VTT, or DOCX.
- Speaker labels and VTT timestamps are retained when supplied.
- The same canvas, question, BRD, story, and traceability pipeline runs without
  constructing microphone or speech-model components.

### Delivery

- A BABOK-structured BRD in two variants from one analysis: a **detailed**
  working document and a short **executive summary**. Both in preview,
  Markdown, and styled Word. The detailed variant is deliberately held to a
  medium depth — a one-hour workshop should not produce a fifty-page report.
- Both variants carry the as-is and to-be process maps, a gap analysis, a
  platform-fit section where a platform was named, and a traceability matrix
  linking every requirement to its epic, stories, open questions, and
  transcript evidence.
- The BRD Word download embeds the process diagrams rendered on the canvas as
  images (with caption and evidence); sessions without rendered diagrams keep
  the text-only diagram references.
- Epics and stories in the format the team works in — user stories, BDD
  scenarios, a test-first (TDD) specification, job stories, or technical
  enablers — with acceptance criteria and source evidence. Regenerating in a
  different format keeps every requirement and evidence link.
- Backlog file exports: a styled Word backlog document (per-epic sections,
  Given/When/Then tables, requirement and timestamp traceability) and a flat
  CSV with one row per epic and story for spreadsheet or tracker import.
- Analyst edit, merge, and delete controls that persist across regeneration.
- Jira preview and idempotent Jira Cloud REST export. Re-export updates the
  issues recorded for the session rather than creating duplicates.

### Session history

- Every session listed with what it captured and generated, searchable and
  filterable by tag.
- Rename and retag a session, reopen it to review the transcript, canvas, BRD,
  and backlog, or resume it to keep recording into the same transcript.

## Hosted quick start (Vercel)

Import this repository in the Vercel dashboard, set `REQPILOT_PROVIDER` and the
matching API key, and link an Upstash Redis store so sessions persist. Full
steps, including what the hosted build cannot do, are in
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Windows quick start

Requirements: Python 3.11 or newer. Ollama is recommended for private, local
analysis; OpenRouter, Gemini, Groq, and Anthropic are supported alternatives.
One model serves every task — there is no per-task model routing to configure.

1. Copy `.env.example` to `.env` and select a provider.
2. Double-click `run_windows.bat`.
3. Open <http://127.0.0.1:8765>.
4. Choose **Live session** or **Import transcript**.

The first connected installation creates `.venv`, installs Python packages,
and downloads the speech models if they are not already available. A bundle
created by `scripts/build_offline_bundle.py` includes platform wheels and
models so installation can run without internet access.

## macOS quick start

```bash
cp .env.example .env
chmod +x run_mac.sh
./run_mac.sh
```

Open <http://127.0.0.1:8765> and allow microphone access when live mode is used.
Build an offline macOS bundle on a Mac with the same architecture as the target
machine because Python wheels are platform-specific.

macOS notes:

- Python 3.11+ is required; on a fresh Mac, `brew install python@3.12` (or
  newer) is the simplest route. `run_mac.sh` creates `.venv`, installs
  dependencies (sherpa-onnx publishes Apple Silicon arm64 wheels), fetches
  models if needed, and starts the server — no other setup.
- Use Chrome or Edge for live capture if possible: they honour the 16 kHz
  `AudioContext` request directly. Safari works too — the capture layer
  detects the actual sample rate and resamples in the worklet.
- Microphone permission is granted to the *browser*, not to ReqPilot. If the
  prompt never appears, check System Settings → Privacy & Security →
  Microphone and enable the browser there, then reload the page.
- The speech engine itself is portable Python (no native shell) — nothing in
  `src/` requires macOS-specific changes. If anything platform-specific ever
  surfaces, it belongs in the pluggable audio-source boundary, not the engine.

## Speech models

ReqPilot needs two sherpa-onnx model sets. Three ways to get them, checked in
this order by `src/config.py` / `scripts/fetch_models.py`:

1. **Automatic (default).** The launcher downloads both sets from the official
   `k2-fsa/sherpa-onnx` GitHub releases into `./models/` on first run. No
   action needed on an unrestricted network.
2. **From your own GitHub releases (office laptop / restricted networks).**
   Both models are mirrored under this account so no third-party download is
   required — grab the files in a browser and place them as follows:
   - **Parakeet (finals)** — assets of
     [`Prab81/inkvoice` release v0.1.0](https://github.com/Prab81/inkvoice/releases/tag/v0.1.0):
     `encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx`, `tokens.txt`
     → put all four in `models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/`
   - **Zipformer (live partials)** — assets of
     [`Prab81/reqpilot` release v0.1.0](https://github.com/Prab81/reqpilot/releases/tag/v0.1.0):
     `encoder-epoch-99-avg-1.int8.onnx`, `decoder-epoch-99-avg-1.int8.onnx`,
     `joiner-epoch-99-avg-1.int8.onnx`, `tokens.txt`
     → put all four in `models/sherpa-onnx-streaming-zipformer-en-2023-06-21/`
   Folder names matter; create them under the repo's `models/` directory (it
   is git-ignored). Alternatively put them anywhere and point
   `REQPILOT_OFFLINE_MODEL_DIR` / `REQPILOT_STREAMING_MODEL_DIR` at the
   directories in `.env`.
3. **Existing InkVoice checkout (dev machine).** If the InkVoice project is
   present at its standard path, both model directories are auto-detected and
   nothing is downloaded.

The offline bundle (`scripts/build_offline_bundle.py`) embeds the models, so a
bundled install needs none of the above.

## Offline install when PyPI is blocked

Corporate networks that block `pypi.org` / `files.pythonhosted.org` do not
block this install path — pip never contacts an index:

1. Download the wheelhouse zip for your OS from
   [release v0.1.1](https://github.com/Prab81/reqpilot/releases/tag/v0.1.1)
   (`...-windows-amd64-...` or `...-macos-arm64-...`; each covers CPython
   3.11–3.14).
2. Extract the zip's **contents** into a folder named `wheelhouse/` at the
   repo root (so the `.whl` files sit directly inside `wheelhouse/`).
3. Run `run_windows.bat` / `run_mac.sh`. The launcher detects `wheelhouse/`
   and installs with `pip --no-index --find-links wheelhouse` — a purely
   local operation.

Combined with the model downloads above (also plain GitHub release assets),
the only remaining prerequisites are Python 3.11+ itself (the Microsoft
Store / `winget install Python.Python.3.12` route is usually permitted on
managed Windows devices) and, for fully local analysis, an Ollama install
with your chosen model — or set `REQPILOT_PROVIDER=groq` if cloud analysis
is acceptable. GitHub release assets are served from
`objects.githubusercontent.com`; if that host is blocked too, transfer the
same zips by any approved file channel — nothing in the install itself needs
network access.

## Local-only configuration

Example using Ollama:

```dotenv
REQPILOT_PROVIDER=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:8b
```

Speech recognition and session storage stay local. With Ollama selected, the
requirements analysis also stays local. Groq or Anthropic modes send the text
included in an analysis prompt to the selected provider; audio is never sent to
the language-model provider.

## Jira configuration

Jira export is disabled until all required variables are configured locally:

```dotenv
JIRA_BASE_URL=https://your-domain.atlassian.net
JIRA_EMAIL=your.account@example.com
JIRA_API_TOKEN=replace-with-a-scoped-token
JIRA_PROJECT_KEY=ABC
```

Secrets belong in `.env`, which is ignored by Git. The UI reports whether Jira
is ready but never returns the token. Use preview before export to review the
exact epic/story payloads.

## Verification

```powershell
python -m pytest -q
$env:REQPILOT_REAL_ASR_TEST='1'
python -m pytest tests/test_decoder.py::test_real_models_decode_known_english_fixture -q
```

The normal suite is cloud-free. Provider and Jira contract tests use simulated
HTTP transports; real-service calls are opt-in.

Run the readiness diagnostic before a workshop, optionally including the live
server probe:

```powershell
python -m scripts.diagnose --server
```

## Offline bundle

Build on the same operating system and CPU architecture as the destination:

```powershell
python -m scripts.build_offline_bundle
```

The resulting zip under `dist/` contains the application, current-platform
wheelhouse, speech models, documentation, and a SHA-256 checksum in the build
output. Model files dominate the archive size and are already quantised, so
splitting the zip for transport is usually more effective than trying stronger
compression.

```powershell
python -m scripts.bundle_parts split dist\ReqPilot-offline-windows-amd64.zip --part-mb 95
python -m scripts.bundle_parts reassemble dist\ReqPilot-offline-windows-amd64.zip-parts\ReqPilot-offline-windows-amd64.zip.parts.json
```

Each part and the reconstructed archive are SHA-256 checked before use.

The verified Windows build is written to
`dist/ReqPilot-offline-windows-amd64.zip`; its companion `-parts` directory is
ready for constrained file-transfer channels.

## Data and security

- Sessions are stored under `data/` unless `REQPILOT_DATA_DIR` is set.
- API keys and Jira credentials are loaded from environment variables/`.env`.
- Uploaded transcript files are parsed in memory; the original upload is not
  retained.
- Imports have type, path, archive-safety, and size checks.
- The server binds to `127.0.0.1` by default and is not exposed to the network.
- System-audio loopback remains deliberately deferred behind the pluggable
  audio-source boundary.

## Project documentation

- `docs/PRD.md` - approved product requirements and phase decisions.
- `docs/ARCHITECTURE.md` - interface and persistence contracts.
- `docs/STORIES.md` - user stories and acceptance criteria.
- `docs/TEST_SCENARIOS.md` - executable scenario catalogue.
- `docs/BUILD_LOG.md` - delivered work and verification evidence.
- `docs/CONTEXT.md` - append-only decision log.

## Known external verification items

- Physical microphone capture requires a human to grant browser permission and
  speak into the chosen device.
- The macOS launcher and microphone path must be checked on actual Mac hardware.
- A real Jira export requires the user's Jira site, project, and scoped token.
