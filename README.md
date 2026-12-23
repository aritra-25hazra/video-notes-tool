---
title: VideoNotes AI
emoji: 🎥
colorFrom: indigo
colorTo: purple
sdk: docker
pinned: false
---

# 🎬 VideoNotes AI

> Transform long videos into organized notes, key timestamps, and clear action items — powered by AI.

## Features

- **📝 Organized Notes** — AI-generated hierarchical notes from any video
- **🖍 Highlights** — Select text in the notes and press *Highlight*, like a marker pen; select it again to remove it. Highlights are stored as `==text==` (as in Obsidian), so they can be typed in the editor too, and show up in PDF, Google Docs, Notion and email exports. Highlighting doesn't change the words, so the quiz, exam questions and other AI panels stay cached instead of being written again
- **⏱️ Key Timestamps** — Important moments with time codes and importance ratings
- **✅ Tasks** — Action items, decisions and follow-ups extracted automatically, then tracked as tasks: status (to do / in progress / done), owner, due date, overdue flags, a "My tasks" list across every video on the History page, and export to any calendar (.ics), Google Calendar (one click per task) or CSV (Sheets, Excel, Todoist, Notion, Trello)
- **📝 Exam Mode** — Closed-book practice exams written from your notes: the notes and video hide while you answer, options are shuffled, grading happens on the server, and an optional timer submits for you. Each question has a topic, so you see which topics need work, practise only those, and jump back to the moment in the video that explains them. History lists your weak topics across every video
- **🌐 20 Languages** — Notes, recap audio and chat in English, Hindi, Bengali, Tamil, Telugu, Marathi, Gujarati, Kannada, Malayalam, Punjabi, Urdu, Spanish, French, German, Japanese, Chinese, Arabic, Portuguese, Russian & Korean
- **💬 Cited RAG Q&A** — Ask questions; every answer cites `[MM:SS]` moments that click-to-seek the embedded player
- **🎤 Voice Ask** — Speak your question into the chat; Whisper transcribes it (speech-to-text)
- **🎧 Audio Recap** — Neural text-to-speech recap of the notes (Indian English / Hindi voices), playable & downloadable as MP3
- **▶️ Embedded Player** — Timestamps, chapters and chat citations all seek the video in place
- **📋 Export** — Markdown, PDF or clipboard, a new page in your own Notion workspace, or a Google Doc in your Drive. Notion and Google Docs get the notes, key moments, tasks and your pinned notes

### 🆕 Beyond the transcript

- **🖼️ Slide Reading (OCR)** — Samples video frames and reads on-screen text, code and formulas with vision AI, so slide content lands in your notes. The rest of the pipeline is audio-only; this is the part that sees.
- **🧠 Mind Map** — Interactive, dependency-free SVG mind map of the video, colour-coded by chapter/concept/keyword, pan-zoom, click a timed node to seek. Exports as Mermaid.
- **🎬 Highlight Reel** — Cuts the high-importance moments into a single short MP4 with ffmpeg (overlapping moments are merged, not duplicated).
- **📈 Tone & Engagement Arc** — Sentiment timeline across the video with negation-aware scoring, plus the standout "moments that mattered".
- **🔍 Cross-Video Search** — Semantic search over your entire library at once, not just one video, with relevance scores and click-through-to-timestamp.
- **📚 Playlist Batch** — Expand a YouTube playlist or channel and process a whole course in one batch with live per-video progress.
- **🧩 Spaced Repetition** — Turns flashcards into a real SM-2 study deck (the algorithm Anki uses) with grading, scheduling and deck stats.
- **⚡ Live Transcription** — Streams your microphone over a WebSocket and transcribes as you speak, then turns the session into full notes.
- **🧩 Browser Extension** — Manifest V3 extension: send the YouTube video you are watching straight to the app in one click.

## Tech Stack

| Component | Technology |
|-----------|-----------|
| Backend | FastAPI (Python) |
| Speech-to-Text | OpenAI Whisper |
| Text-to-Speech | edge-tts (neural voices) |
| LLM | Ollama (local) → Google Gemini fallback |
| RAG | ChromaDB + Embeddings |
| Video Download | yt-dlp + ffmpeg |
| Frontend | Vanilla HTML/CSS/JS (SVG icon system) |
| Slide OCR | ffmpeg frame sampling + Gemini vision |
| Mind Map | Hand-rolled SVG tidy-tree (no chart library) |
| Video Editing | ffmpeg `filter_complex` trim/concat |
| Spaced Repetition | SM-2 over SQLite |
| Live Transcription | WebSocket + Whisper (cumulative WEBM buffer) |
| Extension | Chrome Manifest V3 (no build step) |

## Quick Start

### Prerequisites

- Python 3.11
- ffmpeg (`brew install ffmpeg`)
- A [Google Gemini API key](https://aistudio.google.com/apikey) (free tier)

### Setup

```bash
# 1. Navigate to the project
cd video-notes-tool

# 2. Create environment
cp .env.example .env
# Edit .env and add your GEMINI_API_KEY

# 3. Install dependencies in a Python 3.11 virtual environment
cd backend
python3.11 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 4. Start the server
python main.py
```

Open **http://localhost:8500** in your browser.

### Accounts

Login is on by default and every user sees only their own videos, decks and search results.

- The **first account** you create becomes the admin and takes over any history made before accounts existed.
- The **browser extension** needs an API key: in the app open the account menu → *Extension & API keys*, create one, and paste it into the extension's settings.
- For a single-user local demo, set `AUTH_DISABLED=1` in `.env` to turn login off.
- **Signing out** ends the session on the server, so a copied cookie stops working too. *Sign out everywhere* in the account menu ends every browser session of the account (API keys are revoked separately). Sessions last 7 days.
- **Privacy & data** (account menu, or the button at the foot of History) shows what is stored and deletes all of it: videos and their files, transcripts, chat search data, tasks, pinned notes, exams, study cards, share links and the Notion connection. Users can delete their account too, which also signs out every session and revokes API keys; the only admin keeps the account while other accounts exist. It asks for the password, or for `DELETE` typed out in single-user mode.
- **Uploads** are limited to `MAX_UPLOAD_MB` (default 500). Larger files are refused before they are read, and the app warns as soon as one is picked.
- **Email** (✉️ in the toolbar) needs `SMTP_HOST`, `SMTP_USER` and `SMTP_PASS` (see `.env.example`). It sends the same document as Notion and Google Docs to one address, and says which user sent it. Each user can send 5 an hour and 20 a day, and the server `EMAIL_DAILY_LIMIT` (default 100) a day, so the server's mail account can't be used for spam.
- **Processing queue.** Videos wait in line and `MAX_CONCURRENT_JOBS` (default 2) run at once; the page says how many are ahead. The queue is kept in the database, so a restart picks up what was waiting or processing (a video that was interrupted three times is marked failed instead). *Cancel* stops a video and deletes its files; History lists everything in progress.
- **Notifications.** On the processing screen, *Notify me* shows a browser notification when a video finishes or fails while the tab is in the background (History has the same switch), and the tab title shows the progress. *Email me when it's ready* sends one short email when SMTP is set up; it counts against the same sending limits, and links to the notes only when `APP_URL` is set.
- **Failed videos** keep only their upload, for a day, so *Try again* works; partial audio and indexes are deleted at once. On start-up the server also removes job folders older than an hour that belong to no saved or queued video.

### Notion & Google Docs

- **Notion** needs no server setup. Each user clicks **Notion** in the toolbar, pastes an internal integration secret and the link of a page or database they shared with that integration; the modal lists the steps. The server checks both with Notion, keeps the secret encrypted with a key derived from `JWT_SECRET`, and never sends it back to the browser.
- **Google Docs** appears only when `GOOGLE_CLIENT_ID` is set (steps in `.env.example`). The browser signs in with Google for the `drive.file` scope, which only reaches files this app creates, and uploads the document itself, so Google tokens never reach the server.

### Tests

```bash
cd backend
pip install -r requirements-dev.txt
python -m pytest -q
```

CI runs the same tests on Python 3.11 (`.github/workflows/ci.yml`).

### Usage

1. Paste a YouTube URL or upload a video file
2. Choose output language (English/Hindi)
3. Click **⚡ Process Video**
4. View notes, timestamps, and actions in the results tabs
5. Ask questions about the video in the chat

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/process` | Start processing (URL or file) |
| GET | `/api/status-poll/{job_id}` | Get processing status |
| GET | `/api/queue` | The caller's videos that are waiting, processing or failed |
| POST | `/api/jobs/{job_id}/cancel` | Stop a waiting or processing video (or drop a failed one) and delete its files |
| POST / DELETE | `/api/jobs/{job_id}/notify` | Email `email` (form field) once the video is done or fails / stop |
| POST | `/api/jobs/{job_id}/retry` | Run a failed video again from its kept upload or URL |
| GET | `/api/results/{job_id}` | Get results |
| POST | `/api/chat/{job_id}` | Q&A over video (answers cite `[MM:SS]`, sources carry `start` seconds) |
| POST | `/api/podcast/{job_id}` | Generate (or reuse) the neural-TTS audio recap |
| GET | `/api/podcast/{job_id}/audio` | Stream / download the recap MP3 |
| POST | `/api/transcribe-audio` | Transcribe a short voice clip (chat voice input) |
| GET | `/api/export/{job_id}` | Export as Markdown |
| GET | `/api/tasks` | The caller's tasks across all videos (`include_done=true` adds finished ones) |
| GET / POST | `/api/tasks/{job_id}` | A video's tasks (first call turns its action items into tasks) / add a task |
| PATCH / DELETE | `/api/tasks/{job_id}/{task_id}` | Change status, owner, due date, text or priority (`null` clears owner/date) / delete |
| GET | `/api/tasks/{job_id}/export?format=ics\|csv` | Calendar file of open dated tasks, or a CSV of all tasks |
| GET | `/api/exam/{job_id}` | Topic mastery, past attempts and any unfinished exam (never calls the LLM) |
| POST | `/api/exam/{job_id}/start` | Start an exam: `count`, `mode` (`all` or `weak`), `timed`, `fresh` (new question set) |
| GET | `/api/exam/{job_id}/attempts/{attempt_id}` | Resume an unfinished exam, or review a finished one |
| POST | `/api/exam/{job_id}/attempts/{attempt_id}/submit` | Grade once: `{"answers": {question_id: option_index}}` |
| GET | `/api/exam-topics` | Weak topics across all of the caller's videos |
| GET | `/api/integrations` | Notion connection status (never the secret) and whether Google Docs is configured |
| PUT / DELETE | `/api/integrations/notion` | Connect (`token`, `parent` page or database link; omit `token` to keep the saved one) / disconnect |
| POST | `/api/notion/export/{job_id}` | Create a Notion page from the results; returns its `url` |
| GET | `/api/export/{job_id}/doc` | The results as one HTML document (`title`, `html`) for the Google Docs upload |
| POST | `/api/export/email/{job_id}` | Email the results to `to_email` (form field); 400 bad address, 429 over the limit, 502 send failed, 503 SMTP not set up |
| POST | `/api/export/slack/{job_id}` | Post the results to Slack: `webhook_url` (form field) must be a `https://hooks.slack.com/...` incoming webhook; 400 other URLs, 502 Slack refused |
| GET | `/api/limits` | Upload limit (`max_upload_mb`) |
| POST | `/api/auth/logout` / `/api/auth/logout-all` | Sign out (ends this session on the server) / end every session of the account |
| GET | `/api/account/data` | What the caller has stored (counts by kind) and whether the account can be deleted |
| POST | `/api/account/erase` | Delete all of the caller's data: `password` (or `confirm: "DELETE"` in single-user mode), `delete_account` to remove the account too |
