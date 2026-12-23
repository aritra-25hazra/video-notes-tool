/* ─────────────────────────────────────────────────────────────
   background.js — VideoNotes AI MV3 service worker

   Adds a "Send to VideoNotes AI" context-menu item on YouTube links
   and on YouTube pages, and POSTs the video to the local server.

   MV3 service workers are EPHEMERAL: Chrome tears this worker down
   after ~30s idle and re-spawns it for the next event. So:
     * no module-level mutable state is ever trusted between events;
     * settings are re-read from chrome.storage.local on every click;
     * menus are (re)created from onInstalled/onStartup, which fire
       on every profile launch;
     * the long-running poll is handed to progress.html — a real tab,
       which cannot be evicted mid-job the way this worker can.
   ───────────────────────────────────────────────────────────── */

importScripts('shared.js');

const MENU_LINK = 'vn-send-link';
const MENU_PAGE = 'vn-send-page';
const MENU_TITLE = 'Send to VideoNotes AI';
const YT_PATTERNS = [
  '*://*.youtube.com/*',
  '*://youtu.be/*',
  '*://*.youtube-nocookie.com/*',
];

/* ─── Context menus ───────────────────────────────────────── */

function createMenus() {
  chrome.contextMenus.removeAll(() => {
    // Right-clicking a YouTube link anywhere on the web.
    chrome.contextMenus.create({
      id: MENU_LINK,
      title: MENU_TITLE,
      contexts: ['link'],
      targetUrlPatterns: YT_PATTERNS,
    });
    // Right-clicking the YouTube page (or its player) you are watching.
    chrome.contextMenus.create({
      id: MENU_PAGE,
      title: MENU_TITLE,
      contexts: ['page', 'video', 'selection'],
      documentUrlPatterns: YT_PATTERNS,
    });
    void chrome.runtime.lastError; // menus already gone / duplicate id — ignore
  });
}

chrome.runtime.onInstalled.addListener(createMenus);
chrome.runtime.onStartup.addListener(createMenus);

/* ─── Badge feedback ──────────────────────────────────────── */

function setBadge(text, color) {
  try {
    chrome.action.setBadgeText({ text: text || '' });
    if (color) chrome.action.setBadgeBackgroundColor({ color: color });
  } catch (e) {
    /* action API unavailable during teardown — cosmetic only */
  }
}

function flashBadge(text, color, ms) {
  setBadge(text, color);
  setTimeout(() => setBadge(''), ms || 4000);
}

/* ─── Click handling ──────────────────────────────────────── */

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId !== MENU_LINK && info.menuItemId !== MENU_PAGE) return;
  // The listener itself must stay synchronous; the async work is detached.
  handleSend(info, tab);
});

async function handleSend(info, tab) {
  const target = info.linkUrl || info.pageUrl || (tab && tab.url) || '';

  if (!vnIsYouTubeVideo(target)) {
    flashBadge('!', '#ef4444');
    openProgressTab({ error: 'That link is not a YouTube video URL.' });
    return;
  }

  // Ephemeral worker: always read settings fresh, never from a global.
  const settings = await vnLoadSettings();
  setBadge('…', '#6366f1');

  let jobId;
  try {
    jobId = await vnSubmitJob(settings.backend, target, settings.language);
  } catch (err) {
    flashBadge('!', '#ef4444');
    openProgressTab({ error: err.message || 'Could not reach the VideoNotes AI server.' });
    return;
  }

  await vnSave({
    [VN_KEYS.job]: {
      jobId: jobId,
      backend: settings.backend,
      url: target,
      title: vnCleanTitle(tab && tab.title) || 'YouTube video',
      startedAt: Date.now(),
    },
  });

  flashBadge('▶', '#6366f1', 2500);
  // progress.html owns the poll and the final redirect into the web app.
  openProgressTab({ job: jobId, backend: settings.backend });
}

function openProgressTab(params) {
  const query = new URLSearchParams();
  Object.keys(params).forEach((k) => {
    if (params[k]) query.set(k, params[k]);
  });
  chrome.tabs.create({ url: chrome.runtime.getURL('progress.html?' + query.toString()) });
}
