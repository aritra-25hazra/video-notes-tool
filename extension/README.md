# VideoNotes AI — Browser Extension

A Manifest V3 extension for Chrome, Edge, Brave and any other Chromium browser.
One click on a YouTube video sends it to your locally-running VideoNotes AI
server and opens the finished notes.

---

## 1. Start the backend first

The extension is a thin client — it does no processing of its own. The server
must already be running and reachable at **http://localhost:8500**:

```bash
cd video-notes-tool/backend
./venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8500
```

Confirm it is up by opening <http://localhost:8500/api/health> — you should see
`{"status":"healthy", ...}`. The dot in the extension popup turns **green** when
that check succeeds and **red** when it does not.

## 2. Load the extension (unpacked)

1. Open **`chrome://extensions`** (Edge: `edge://extensions`, Brave: `brave://extensions`).
2. Turn on **Developer mode** — the toggle in the top-right corner.
3. Click **Load unpacked**.
4. Select **this `extension/` folder** (the one containing `manifest.json`) and
   click *Select*.
5. VideoNotes AI now appears in the extensions list. Click the puzzle-piece icon
   in the toolbar and pin it so the button is always visible.

To pick up code changes later, press the ↻ **Reload** button on the extension's
card in `chrome://extensions`.

## 3. Use it

**From the popup**

1. Open any YouTube video (`youtube.com/watch`, `youtu.be/…`, Shorts or Live).
2. Click the VideoNotes AI toolbar button.
3. Check the detected title, pick a **notes language**, hit **Generate Notes**.
4. A progress bar tracks the pipeline (download → transcribe → notes → analyze).
   When it completes, a new tab opens at `http://localhost:8500/app?job=<id>`
   with the notes, timestamps, action items and chat.

You can close the popup while a job runs — the server keeps going, and reopening
the popup picks the progress bar back up. Nothing is lost.

**From the right-click menu**

Right-click a YouTube link anywhere on the web, or right-click the YouTube page
you are already watching, and choose **Send to VideoNotes AI**. A small progress
tab opens and forwards you to the results when the job finishes.

## 4. Settings

Click the ⚙ button in the popup header to change the **Backend URL**. It
defaults to `http://localhost:8500` and is saved in `chrome.storage.local`, as is
your chosen language.

If you point it at anything other than `localhost:8500` (a LAN IP, a Cloudflare
tunnel, a different port), Chrome will ask for permission to talk to that host —
approve the prompt or the requests will be blocked.

## 5. Files

| File | Role |
|---|---|
| `manifest.json` | MV3 manifest — permissions, action, service worker |
| `shared.js` | Backend URL, storage keys and all API calls (the single place the port is written) |
| `popup.html` / `popup.css` / `popup.js` | The 340px toolbar popup |
| `background.js` | Service worker: the "Send to VideoNotes AI" context menu |
| `progress.html` / `progress.js` | Progress tab the context menu hands long jobs to |
| `icons/` | 16/48/128px PNGs, plus `make_icons.py` which generates them from stdlib only |

No build step, no npm, no bundler — the folder loads exactly as it sits. To
regenerate the icons after changing the colours:

```bash
cd extension/icons && python3 make_icons.py
```

## 6. Endpoints it talks to

| Call | Used for |
|---|---|
| `GET /api/health` | The green/red server dot |
| `GET /api/languages` | Populating the language menu (falls back to English/Hindi if absent) |
| `POST /api/process` | Starting a job — `multipart/form-data` with `url` and `language` |
| `GET /api/status-poll/{job_id}` | The progress bar |
| `/app?job={job_id}` | The results page opened on completion |

## 7. Troubleshooting

**Red dot / "Server offline"** — the backend is not running, or it is on a
different port than the one in ⚙ Settings.

**"GEMINI_API_KEY not configured"** — set `GEMINI_API_KEY` in the project's
`.env` and restart the server.

**"Job not found (did the server restart?)"** — jobs live in the server's memory
while they run; restarting the backend mid-job loses them. Start over.

**The context menu is missing** — reload the extension in `chrome://extensions`.
The menu is rebuilt on install and on browser start.

**Nothing happens on a non-YouTube page** — that is deliberate. The button stays
disabled unless the active tab is a YouTube video URL.
