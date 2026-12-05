# VisionMeet

Meeting-intelligence platform: Chrome/Edge extension (capture) + Next.js web app + FastAPI backend. Gemini is optional; audio transcription and meeting analysis both have local open-source fallbacks.

---

## Directory structure

```
visionmeet/
  backend/           FastAPI backend (auth, meetings, tasks, Gemini/Whisper/Ollama AI)
  frontend/          Next.js 14 web app (Tailwind CSS, design system, dark/light mode)
  extension/         Chrome/Edge Manifest V3 extension (tabCapture, popup UI)
  tests/             pytest unit and integration test suites
```

---

## Backend setup

```bash
cd backend
python -m venv .venv

# On Windows (PowerShell)
.venv\Scripts\activate

# On macOS / Linux
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Configure secrets
copy .env.example .env   # On Windows
cp .env.example .env     # On macOS/Linux

# Start API server
uvicorn app.main:app --reload --port 8000
```

The interactive API documentation is accessible at `http://localhost:8000/docs`.

### Run tests

```bash
cd backend
pytest -v
```

### Free local AI fallback

The backend keeps transcription and meeting analysis as separate provider choices:

- **Transcription:** faster-whisper `base`, CPU, INT8. `base` is the default for an 8 GB development machine.
- **Meeting analysis:** Ollama with `qwen2.5:3b`. `qwen2.5:1.5b` is available for tighter memory budgets, but review its extracted tasks carefully.

#### Install and start Ollama

1. Install Ollama from [ollama.com](https://ollama.com/) for your operating system.
2. On Windows, launch **Ollama** from the Start menu and leave it running while VisionMeet processes meetings. On macOS or Linux, start the Ollama service using the instructions for that platform.
3. Download the default model:

```bash
ollama pull qwen2.5:3b
```

Confirm the model is installed and the local API is responding:

```bash
ollama list
curl http://localhost:11434/api/tags
```

Ollama normally serves its API at `http://localhost:11434`. Keep the Ollama service running while the FastAPI backend performs analysis. If the service is already running through the desktop app, do not start a second server process.

#### Configure VisionMeet

Copy `backend/.env.example` to `backend/.env`, then set the provider options. With a Gemini key configured, Gemini is tried first and Ollama is the analysis fallback. To run meeting analysis locally as the primary provider, set:

```dotenv
ANALYSIS_PRIMARY_PROVIDER=ollama
ANALYSIS_FALLBACK_PROVIDER=
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:3b
OLLAMA_NUM_CTX=8192
OLLAMA_MAX_TRANSCRIPT_CHARS=12000
```

For a fully local transcription-and-analysis setup, also set:

```dotenv
TRANSCRIPTION_PROVIDER=faster-whisper
TRANSCRIPTION_FALLBACK_PROVIDER=
FASTER_WHISPER_MODEL=base
FASTER_WHISPER_DEVICE=cpu
FASTER_WHISPER_COMPUTE_TYPE=int8
```

Restart FastAPI after changing `backend/.env`. The first faster-whisper run downloads its configured model. Keep API keys in `.env`; do not commit them.

On an 8 GB machine, keep `OLLAMA_NUM_CTX` at or below 8192 and avoid running multiple analyses concurrently. Ollama uses CPU when no supported GPU is available. Meeting audio sent to Ollama stays on the local machine; Gemini may receive audio or transcript data when configured as a provider.

#### Troubleshooting

- **“Ollama is not reachable”**: the Ollama service is stopped or `OLLAMA_BASE_URL` is incorrect. Start Ollama and verify the API with the `curl` command above, then retry analysis.
- **Model missing**: run `ollama pull qwen2.5:3b` (or pull the value configured by `OLLAMA_MODEL`) and confirm it appears in `ollama list`.
- **Analysis failed while Ollama was stopped**: the uploaded recording and saved transcript are preserved. Start Ollama and use the meeting’s re-analysis action; it reuses the saved transcript rather than uploading or transcribing the recording again.
- **Slow or memory-constrained machine**: try `OLLAMA_MODEL=qwen2.5:1.5b`. Review extracted tasks and assignments before confirming them.

---

## Frontend setup

```bash
cd frontend
npm install
npm run dev
```

The web app will run at `http://localhost:3000`.

---

## Chrome / Edge extension setup

1. Open `chrome://extensions` (or `edge://extensions`) in your browser.
2. Enable **Developer mode** toggle in the top right.
3. Click **Load unpacked** and select the `extension/` directory.
4. Pin the VisionMeet extension icon in your browser toolbar.
5. Click the extension popup to sign in, verify consent, optionally enable microphone capture, and start recording.

The extension records tab output by default. The optional microphone checkbox is needed when the local participant's microphone audio is not present in the captured tab output. The meeting page polls processing status every three seconds; live transcription streaming is not currently used.

---

## Design and product conventions

- Neutral sans font (Inter) for UI; IBM Plex Mono for timestamps and code.
- Sentence case across all headings and buttons.
- Deep navy primary color (`#1F3A5F`), muted teal accent (`#0F766E`).
- No purple, no gradients, no emojis anywhere in code, comments, or UI.
- All extracted tasks include timestamp and verbatim evidence quote.
