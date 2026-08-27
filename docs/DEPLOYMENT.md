# Deploying ReqPilot

ReqPilot runs in two shapes. They share every line of session, analysis, and
delivery code; what differs is where speech recognition happens and where
sessions are kept.

| | Local build | Hosted build (Vercel) |
|---|---|---|
| Speech | sherpa-onnx with downloaded models, over a WebSocket | The browser's own recognizer, posting finished segments over REST |
| Sessions | Files under `REQPILOT_DATA_DIR` | A linked KV store, or non-durable temporary storage |
| Analysis | The configured LLM provider | The configured LLM provider |
| Audio leaves the machine | Never | Never — recognition happens in the browser |

The app reports which shape it is in at `/api/config/status`, and the browser
picks its capture path from that. You do not configure it by hand.

---

## Hosted build on Vercel

### 1. Deploy

The dashboard route needs no CLI and no secrets:

1. Push this repository to GitHub.
2. In the Vercel dashboard choose **Add New → Project**, then **Import Git
   Repository** and pick this repository.
3. Leave every build setting at its default. `vercel.json` already routes all
   traffic to the ASGI app in `api/index.py`, and `api/requirements.txt` pins
   the serverless dependency set.
4. Click **Deploy**.

To deploy from CI instead, `.github/workflows/deploy-vercel.yml` does the same
thing. It needs three repository secrets — `VERCEL_TOKEN`, `VERCEL_ORG_ID`, and
`VERCEL_PROJECT_ID` — and skips itself cleanly when they are absent.

### 2. Set the analysis provider

Under **Project Settings → Environment Variables**, add whichever provider you
intend to use:

| Variable | Value |
|---|---|
| `REQPILOT_PROVIDER` | `openrouter`, `gemini`, `anthropic`, or `groq` |
| `OPENROUTER_API_KEY` | your key, when the provider is `openrouter` |
| `OPENROUTER_MODEL` | optional; defaults to `google/gemini-2.5-pro` |
| `GEMINI_API_KEY` | your key, when the provider is `gemini` |
| `GEMINI_MODEL` | optional; defaults to `gemini-2.5-pro` |
| `ANTHROPIC_API_KEY` | your key, when the provider is `anthropic` |
| `ANTHROPIC_MODEL` | optional; defaults to `claude-sonnet-5` |
| `GROQ_API_KEY` | your key, when the provider is `groq` |

One model serves every task — the live analysis loop, process maps, questions,
the BRD, and the backlog. `gemini-2.5-pro` is the default because four of those
five passes are quality-sensitive; set `GEMINI_MODEL=gemini-2.5-flash` if the
live loop feels slow or costly during a workshop.

**OpenRouter** is the option to reach for when you want one key and the freedom
to change model without changing code — `OPENROUTER_MODEL` accepts any
`vendor/model` id the gateway serves. Two things to know when picking one:

- The **live analysis loop dominates the bill.** It fires roughly every 15
  seconds for the whole workshop, and each call resends the previous state plus
  the briefing documents, so input tokens grow as the session runs. A one-hour
  workshop is dozens of input-heavy calls against five one-off generation calls.
  Optimise for input price first.
- The model must **hold strict JSON over long structured output.** BRD and
  backlog generation ask for up to 8192 tokens of schema-bound JSON. ReqPilot
  repairs fences and malformed replies and retries once, but a model that
  cannot keep the shape will burn that retry every pass. Small models also
  invent quantitative values — see the note in `docs/CHANGELOG.md` from an
  earlier local-model run.

Check current models and prices at <https://openrouter.ai/models>; the gateway's
catalogue changes often enough that hard-coding a recommendation here would go
stale.

`ollama` is a local-only provider: a serverless function has no Ollama to talk
to. Without a configured key the app still starts, and the Settings panel says
the provider is not configured rather than failing at the first analysis.

### 3. Make sessions durable

**This step is not optional if you want a history page.** A serverless function
has no disk that survives, so without a store ReqPilot keeps sessions in the
instance's temporary space and they vanish when it is recycled. The app says so
plainly — in Settings, and in `/api/config/status` — rather than losing a
workshop quietly.

1. In the Vercel dashboard open **Storage → Create Database → Upstash Redis**
   (available on the free tier) and connect it to the project.
2. Vercel sets `KV_REST_API_URL` and `KV_REST_API_TOKEN` for you.
3. Redeploy.

`Settings → Session storage` should then read "Sessions are stored in the linked
key-value store."

Any Upstash-compatible Redis REST endpoint works; set the same two variables by
hand if you host one elsewhere. Set `REQPILOT_KV_NAMESPACE` to keep several
deployments apart in one store.

### 4. Jira, optionally

`JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, and `JIRA_PROJECT_KEY` enable
the Jira export. Leave them unset to keep it disabled. The token is read by the
server and is never returned to the browser.

### What the hosted build cannot do

- **Server-side speech.** Browser recognition needs Chrome or Edge on the
  desktop; Safari and Firefox do not implement it. Everywhere else, import a
  transcript instead — the pipeline from there is identical. The browser says
  which it is doing in the capture strip.
- **Long single requests.** Serverless functions have an execution limit.
  Analysis passes and BRD generation fit comfortably; a very large transcript
  import may not. Import in parts, or run the local build for those.
- **WebSockets.** The hosted build never opens one; capture posts over REST.

### A note on browser speech recognition

Chrome's implementation sends audio to Google's speech service. That is a real
difference from the local build, where audio never leaves the machine, and it
matters if your workshops are confidential. For confidential sessions, run the
local build, or import a transcript your organization already trusts.

---

## Local build

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python scripts/fetch_models.py                    # once: downloads the speech models
cp .env.example .env                              # then fill in your provider key
python -m src.server
```

Then open <http://127.0.0.1:8765>. `run_mac.sh` and `run_windows.bat` do the
same thing in one step.

Skip `fetch_models.py` if you only intend to import transcripts, or to use
browser capture: the app starts without the models and says which capture path
is available.

### Environment

See `.env.example` for the full list. The ones that matter most:

| Variable | Default | Purpose |
|---|---|---|
| `REQPILOT_PROVIDER` | `groq` | `groq`, `anthropic`, `gemini`, `openrouter`, `ollama`, or `mock` |
| `REQPILOT_DATA_DIR` | `./data` | Where sessions are stored |
| `REQPILOT_HOST` / `REQPILOT_PORT` | `127.0.0.1` / `8765` | Bind address |
| `KV_REST_API_URL` / `KV_REST_API_TOKEN` | unset | Use a KV store instead of files |

`REQPILOT_PROVIDER=ollama` keeps the analysis on your machine as well as the
speech, at the cost of quality relative to a frontier model.

---

## Moving sessions between deployments

Sessions are plain JSON. To move a local session into a hosted deployment,
export what you need (BRD Markdown or DOCX, backlog CSV or DOCX) and import the
transcript on the other side. There is deliberately no bulk transfer: session
files carry meeting transcripts, and copying them around should be a decision
someone makes on purpose.
