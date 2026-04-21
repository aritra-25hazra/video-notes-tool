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
- **⏱️ Key Timestamps** — Important moments with time codes and importance ratings
- **✅ Action Items** — Tasks, decisions, and follow-ups extracted automatically
- **🌐 Bilingual** — English & Hindi output support
- **💬 RAG Q&A** — Ask questions about the video content
- **📋 Export** — Download as Markdown or copy to clipboard

## Tech Stack

| Component | Technology |
|-----------|-----------|
| Backend | FastAPI (Python) |
| Speech-to-Text | OpenAI Whisper |
| LLM | Google Gemini 2.0 Flash |
| RAG | ChromaDB + Embeddings |
| Video Download | yt-dlp + ffmpeg |
| Frontend | Vanilla HTML/CSS/JS |

## Quick Start

### Prerequisites

- Python 3.10+
- ffmpeg (`brew install ffmpeg`)
- A [Google Gemini API key](https://aistudio.google.com/apikey) (free tier)

### Setup

```bash
# 1. Navigate to the project
cd video-notes-tool

# 2. Create environment
cp .env.example .env
# Edit .env and add your GEMINI_API_KEY

# 3. Install dependencies
cd backend
pip install -r requirements.txt

# 4. Start the server
python main.py
```

Open **http://localhost:8500** in your browser.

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
| GET | `/api/results/{job_id}` | Get results |
| POST | `/api/chat/{job_id}` | Q&A over video |
| GET | `/api/export/{job_id}` | Export as Markdown |
