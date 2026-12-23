/**
 * VideoNotes AI — Feature Expansion
 *
 * Adds: slide OCR, mind map, highlight reel, 20-language output,
 * cross-video semantic search, playlist batch processing,
 * SM-2 spaced repetition, live WebSocket transcription, emotion arc.
 *
 * Loaded AFTER app.js, so it shares `state`, `$`, `toast`, `seekVideo`, etc.
 * All new UI is namespaced under `feat*` / `mm*` / `srs*` to avoid collisions.
 */

const feat = {
  mindmap: null,
  slides: null,
  emotion: null,
  playlist: [],
  batchJobs: [],
  batchTimer: null,
  srsQueue: [],
  srsIndex: 0,
  srsRevealed: false,
  live: { ws: null, recorder: null, sessionId: null, timer: null, seconds: 0, text: '', active: false },
  mmView: { x: 0, y: 0, k: 1 },
  langMap: {},
  langsReady: null,
};

const esc = (s) => (typeof escapeHtml === 'function'
  ? escapeHtml(String(s ?? ''))
  : String(s ?? '').replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));

const say = (m, t) => (typeof toast === 'function' ? toast(m, t) : console.log(m));

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const pad = (n) => String(n).padStart(2, '0');
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

// ═══════════════════════════════════════════════════════════
//  Init
// ═══════════════════════════════════════════════════════════
document.addEventListener('DOMContentLoaded', () => {
  feat.langsReady = loadLanguageOptions();
  setupFeatureTabs();
  setupFeatureToolbar();
  setupGlobalSearch();
  setupPlaylist();
  setupSRS();
  setupLiveTranscribe();
});

// ═══════════════════════════════════════════════════════════
//  Languages — replace the 2-button toggle with a full picker
// ═══════════════════════════════════════════════════════════
async function loadLanguageOptions() {
  const sel = $('#lang-select');
  if (!sel) return;
  try {
    const res = await fetch('/api/languages');
    if (!res.ok) throw new Error('bad status');
    const langs = await res.json();
    if (!Array.isArray(langs) || !langs.length) throw new Error('empty');
    feat.langMap = {};
    langs.forEach(l => { feat.langMap[l.code] = l; });
    sel.innerHTML = langs.map(l =>
      `<option value="${esc(l.code)}">${esc(l.flag || '')} ${esc(l.native || l.name)}</option>`
    ).join('');
    const saved = localStorage.getItem('vn_language');
    if (saved && langs.some(l => l.code === saved)) sel.value = saved;
    state.language = sel.value || 'en';
  } catch {
    // Backend unreachable or older build — keep a usable minimum
    sel.innerHTML = '<option value="en">🇬🇧 English</option><option value="hi">🇮🇳 हिंदी</option>';
    state.language = sel.value;
  }
  sel.addEventListener('change', () => {
    state.language = sel.value;
    localStorage.setItem('vn_language', sel.value);
  });
}

// ═══════════════════════════════════════════════════════════
//  Result tabs — mindmap / slides / emotion
// ═══════════════════════════════════════════════════════════
function setupFeatureTabs() {
  document.addEventListener('click', (e) => {
    const tab = e.target.closest('.result-tab');
    if (!tab) return;
    const name = tab.dataset.tab;
    if (name === 'mindmap' && !feat.mindmap) loadMindmap();
    if (name === 'slides' && !feat.slides) renderSlidesPanel(null);
    if (name === 'emotion' && !feat.emotion) loadEmotion();
  });
}

/** Called at the end of app.js's renderResults(). */
function renderFeatureTabs(data) {
  feat.mindmap = null; feat.slides = null; feat.emotion = null;
  const mm = $('#mindmap-content'); if (mm) mm.innerHTML = '';
  const sl = $('#slides-content'); if (sl) sl.innerHTML = '';
  const em = $('#emotion-content'); if (em) em.innerHTML = '';
  const reel = $('#reel-content'); if (reel) reel.innerHTML = '';

  // The registry loads asynchronously, so wait for it rather than reading
  // a <select> that may still be empty when the first results land.
  if (data && data.language) {
    Promise.resolve(feat.langsReady).then(() => {
      const meta = $('#meta-lang');
      const l = feat.langMap[data.language];
      if (meta && l) meta.textContent = `${l.flag || '🌐'} ${l.name}`;
    });
  }
}
window.renderFeatureTabs = renderFeatureTabs;

// ═══════════════════════════════════════════════════════════
//  Mind map — dependency-free SVG tidy tree with pan/zoom
// ═══════════════════════════════════════════════════════════
// The server caches the AI map; "Rebuild" (regenerate=true) asks for a new one.
async function loadMindmap(regenerate) {
  const host = $('#mindmap-content');
  if (!host || !state.jobId) return;
  host.innerHTML = '<div class="feat-empty"><span class="feat-spinner"></span><p style="margin-top:12px">Building mind map…</p></div>';
  try {
    const res = await fetch(`/api/mindmap/${state.jobId}${regenerate === true ? '?regenerate=true' : ''}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    feat.mindmap = data;
    renderMindmap(data);
  } catch (err) {
    host.innerHTML = `<div class="feat-empty"><span class="icon">🧠</span><p>Could not build the mind map.</p><p class="feat-hint">${esc(err.message)}</p></div>`;
  }
}

function renderMindmap(data) {
  const host = $('#mindmap-content');
  const tree = data && data.tree;
  if (!tree) { host.innerHTML = '<div class="feat-empty"><span class="icon">🧠</span><p>No mind map data</p></div>'; return; }

  host.innerHTML = `
    <div class="feat-toolbar">
      <button class="toolbar-btn" id="mm-refresh">↻ <span class="btn-label">Rebuild</span></button>
      <button class="toolbar-btn" id="mm-copy">⧉ <span class="btn-label">Copy Mermaid</span></button>
      <span class="feat-hint">${data.node_count || 0} nodes · drag to pan, scroll to zoom, click a timed node to seek</span>
    </div>
    <div class="mindmap-wrap" id="mm-wrap">
      <div class="mm-legend">
        <span><i style="background:#6366f1"></i>Topic</span>
        <span><i style="background:#8b5cf6"></i>Chapter</span>
        <span><i style="background:#06b6d4"></i>Concept</span>
        <span><i style="background:#ec4899"></i>Keyword</span>
      </div>
      <svg id="mm-svg"><g id="mm-root-g"></g></svg>
      <div class="mindmap-controls">
        <button class="mm-ctrl" id="mm-in" title="Zoom in">+</button>
        <button class="mm-ctrl" id="mm-out" title="Zoom out">−</button>
        <button class="mm-ctrl" id="mm-fit" title="Fit to view">⤢</button>
      </div>
    </div>`;

  const layout = layoutTree(tree);
  drawMindmap(layout);

  $('#mm-refresh').addEventListener('click', () => { feat.mindmap = null; loadMindmap(true); });
  $('#mm-copy').addEventListener('click', () => {
    navigator.clipboard.writeText(data.mermaid || '')
      .then(() => say('Mermaid diagram copied', 'success'))
      .catch(() => say('Could not copy', 'error'));
  });
  $('#mm-in').addEventListener('click', () => zoomMindmap(1.25));
  $('#mm-out').addEventListener('click', () => zoomMindmap(0.8));
  $('#mm-fit').addEventListener('click', () => fitMindmap(layout));
  attachMindmapPanZoom(layout);
  fitMindmap(layout);
}

/** Reingold-Tilford-ish tidy layout: depth -> x, leaf order -> y. */
function layoutTree(root) {
  const NODE_H = 30, V_GAP = 12, H_GAP = 60;
  const nodes = [], links = [];
  let leafY = 0;

  const charW = 6.6;
  const widthOf = (label) => Math.min(230, Math.max(70, String(label || '').length * charW + 26));

  function walk(node, depth, parent) {
    const label = String(node.label || '').slice(0, 46);
    const n = {
      label, depth, kind: node.kind || (depth === 0 ? 'root' : 'detail'),
      seconds: (node.seconds === 0 || node.seconds) ? Number(node.seconds) : null,
      w: widthOf(label), h: NODE_H, x: 0, y: 0, parent,
    };
    nodes.push(n);
    const kids = Array.isArray(node.children) ? node.children : [];
    if (!kids.length) {
      n.y = leafY;
      leafY += NODE_H + V_GAP;
    } else {
      const childNodes = kids.map(k => walk(k, depth + 1, n));
      n.y = (childNodes[0].y + childNodes[childNodes.length - 1].y) / 2;
      childNodes.forEach(c => links.push({ from: n, to: c }));
    }
    return n;
  }
  walk(root, 0, null);

  // depth -> x, using the widest node at each shallower depth
  const maxWByDepth = {};
  nodes.forEach(n => { maxWByDepth[n.depth] = Math.max(maxWByDepth[n.depth] || 0, n.w); });
  const xByDepth = {};
  let acc = 0;
  Object.keys(maxWByDepth).map(Number).sort((a, b) => a - b).forEach(d => {
    xByDepth[d] = acc;
    acc += maxWByDepth[d] + H_GAP;
  });
  nodes.forEach(n => { n.x = xByDepth[n.depth]; });

  const maxX = Math.max(...nodes.map(n => n.x + n.w), 1);
  const maxY = Math.max(...nodes.map(n => n.y + n.h), 1);
  return { nodes, links, width: maxX, height: maxY };
}

function drawMindmap(layout) {
  const g = $('#mm-root-g');
  const SVGNS = 'http://www.w3.org/2000/svg';
  const parts = [];

  layout.links.forEach(l => {
    const x1 = l.from.x + l.from.w, y1 = l.from.y + l.from.h / 2;
    const x2 = l.to.x, y2 = l.to.y + l.to.h / 2;
    const mx = (x1 + x2) / 2;
    parts.push(`<path class="mm-link" d="M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}"/>`);
  });

  layout.nodes.forEach((n, i) => {
    const seekable = n.seconds !== null && !isNaN(n.seconds);
    parts.push(
      `<g class="mm-node mm-${esc(n.kind)}${seekable ? ' seekable' : ''}" data-i="${i}"` +
      `${seekable ? ` data-seconds="${n.seconds}"` : ''}>` +
      `<rect x="${n.x}" y="${n.y}" width="${n.w}" height="${n.h}"/>` +
      `<text x="${n.x + 13}" y="${n.y + n.h / 2}">${esc(n.label)}</text>` +
      `<title>${esc(n.label)}${seekable ? ` — ${fmtTime(n.seconds)}` : ''}</title>` +
      `</g>`
    );
  });

  g.innerHTML = parts.join('');
  g.querySelectorAll('.mm-node.seekable').forEach(el => {
    el.addEventListener('click', () => {
      const s = Number(el.dataset.seconds);
      if (!isNaN(s) && typeof window.seekVideo === 'function') window.seekVideo(s);
    });
  });
}

function applyMindmapTransform() {
  const g = $('#mm-root-g');
  if (g) g.setAttribute('transform',
    `translate(${feat.mmView.x},${feat.mmView.y}) scale(${feat.mmView.k})`);
}

function zoomMindmap(factor) {
  feat.mmView.k = Math.min(3, Math.max(0.2, feat.mmView.k * factor));
  applyMindmapTransform();
}

function fitMindmap(layout) {
  const wrap = $('#mm-wrap');
  if (!wrap || !layout) return;
  const pad = 30;
  const kw = (wrap.clientWidth - pad * 2) / Math.max(layout.width, 1);
  const kh = (wrap.clientHeight - pad * 2) / Math.max(layout.height, 1);
  feat.mmView.k = Math.min(1.15, Math.max(0.2, Math.min(kw, kh)));
  feat.mmView.x = pad;
  feat.mmView.y = Math.max(pad, (wrap.clientHeight - layout.height * feat.mmView.k) / 2);
  applyMindmapTransform();
}

function attachMindmapPanZoom(layout) {
  const wrap = $('#mm-wrap');
  if (!wrap) return;
  let dragging = false, sx = 0, sy = 0, ox = 0, oy = 0;

  wrap.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.mm-ctrl') || e.target.closest('.mm-node')) return;
    dragging = true; wrap.classList.add('dragging');
    sx = e.clientX; sy = e.clientY; ox = feat.mmView.x; oy = feat.mmView.y;
    wrap.setPointerCapture(e.pointerId);
  });
  wrap.addEventListener('pointermove', (e) => {
    if (!dragging) return;
    feat.mmView.x = ox + (e.clientX - sx);
    feat.mmView.y = oy + (e.clientY - sy);
    applyMindmapTransform();
  });
  const stop = (e) => {
    dragging = false; wrap.classList.remove('dragging');
    try { wrap.releasePointerCapture(e.pointerId); } catch {}
  };
  wrap.addEventListener('pointerup', stop);
  wrap.addEventListener('pointercancel', stop);
  wrap.addEventListener('wheel', (e) => {
    e.preventDefault();
    zoomMindmap(e.deltaY < 0 ? 1.12 : 0.89);
  }, { passive: false });
  window.addEventListener('resize', () => fitMindmap(layout));
}

// ═══════════════════════════════════════════════════════════
//  Slides (OCR)
// ═══════════════════════════════════════════════════════════
function renderSlidesPanel(data) {
  const host = $('#slides-content');
  if (!host) return;
  if (!data) {
    host.innerHTML = `
      <div class="feat-toolbar">
        <button class="toolbar-btn" id="slides-run">🖼️ <span class="btn-label">Read Slides</span></button>
        <span class="feat-hint">Extracts on-screen text, code and formulas from the video's slides using vision AI. Needs the source video — uploads work best.</span>
      </div>
      <div id="slides-body"><div class="feat-empty"><span class="icon">🖼️</span><p>No slides read yet</p></div></div>`;
    $('#slides-run').addEventListener('click', () => runSlides(false));
    return;
  }
  feat.slides = data;
  const slides = data.slides || [];
  const body = $('#slides-body') || host;
  if (!slides.length) {
    body.innerHTML = `<div class="feat-empty"><span class="icon">🖼️</span><p>No readable slide text found.</p><p class="feat-hint">${esc(data.source || '')}</p></div>`;
    return;
  }
  body.innerHTML = `<div class="slides-grid">${slides.map(s => `
    <div class="slide-card${s.is_duplicate ? ' dup' : ''}">
      <img class="slide-thumb" loading="lazy" src="${esc(s.frame_url)}" alt="Slide at ${esc(s.time)}"
           onclick="window.seekVideo && window.seekVideo(${Number(s.seconds) || 0})">
      <div class="slide-body">
        <span class="slide-time" onclick="window.seekVideo && window.seekVideo(${Number(s.seconds) || 0})">▸ ${esc(s.time)}</span>
        ${badgeFor(s)}
        <div class="slide-text">${s.text ? esc(s.text) : '<span style="color:var(--text-muted)">No text on this frame.</span>'}</div>
      </div>
    </div>`).join('')}</div>`;
}

/** A frame with no text is not a "repeat" — label the two cases distinctly. */
function badgeFor(slide) {
  if (!(slide.text || '').trim()) return '<span class="slide-dup-badge">no text</span>';
  if (slide.is_duplicate) return '<span class="slide-dup-badge">repeat</span>';
  return '';
}

async function runSlides(regenerate) {
  if (!state.jobId) return;
  const btn = $('#slides-run');
  const body = $('#slides-body');
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="feat-spinner"></span> <span class="btn-label">Reading slides…</span>'; }
  if (body) body.innerHTML = '<div class="feat-empty"><span class="feat-spinner"></span><p style="margin-top:12px">Sampling frames and running vision OCR — this can take a minute.</p></div>';
  try {
    const res = await fetch(`/api/slides/${state.jobId}?regenerate=${regenerate ? 'true' : 'false'}`, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    renderSlidesPanel(data);
    say(`Read ${data.count || 0} slides`, 'success');
  } catch (err) {
    if (body) body.innerHTML = `<div class="feat-empty"><span class="icon">⚠️</span><p>Slide reading failed</p><p class="feat-hint">${esc(err.message)}</p></div>`;
    say('Slide reading failed', 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = '🖼️ <span class="btn-label">Read Slides</span>'; }
  }
}

// ═══════════════════════════════════════════════════════════
//  Emotion arc
// ═══════════════════════════════════════════════════════════
async function loadEmotion() {
  const host = $('#emotion-content');
  if (!host || !state.jobId) return;
  host.innerHTML = '<div class="feat-empty"><span class="feat-spinner"></span><p style="margin-top:12px">Analyzing tone…</p></div>';
  try {
    const res = await fetch(`/api/emotion/${state.jobId}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    feat.emotion = data;
    renderEmotion(data);
  } catch (err) {
    host.innerHTML = `<div class="feat-empty"><span class="icon">📉</span><p>Could not analyze tone.</p><p class="feat-hint">${esc(err.message)}</p></div>`;
  }
}

function renderEmotion(data) {
  const host = $('#emotion-content');
  const tl = data.timeline || [];
  const sm = data.summary || {};
  if (!tl.length) {
    host.innerHTML = '<div class="feat-empty"><span class="icon">📉</span><p>Not enough speech to chart tone</p></div>';
    return;
  }
  host.innerHTML = `
    <div class="emotion-summary">
      <div class="em-stat"><span class="v">${esc(sm.overall || '—')}</span><span class="k">Overall</span></div>
      <div class="em-stat"><span class="v" style="color:#10b981">${Math.round(sm.positive_pct || 0)}%</span><span class="k">Positive</span></div>
      <div class="em-stat"><span class="v" style="color:#ef4444">${Math.round(sm.negative_pct || 0)}%</span><span class="k">Negative</span></div>
      <div class="em-stat"><span class="v">${Math.round(sm.neutral_pct || 0)}%</span><span class="k">Neutral</span></div>
      <div class="em-stat"><span class="v">${(sm.volatility ?? 0).toFixed(2)}</span><span class="k">Volatility</span></div>
    </div>
    <div class="emotion-chart" id="em-chart"></div>
    <h4 style="margin:var(--space-lg) 0 var(--space-md)">Moments that mattered</h4>
    <div class="em-peaks">${(data.peaks || []).map(p => `
      <div class="em-peak">
        <span class="t" onclick="window.seekVideo && window.seekVideo(${Number(p.seconds) || 0})">▸ ${esc(p.time)}</span>
        <span class="em-pill ${esc(p.label)}">${esc(p.label)}</span>
        <span class="txt">${esc(p.text)}</span>
      </div>`).join('') || '<p class="feat-hint">No standout moments detected.</p>'}
    </div>`;
  drawEmotionChart(tl);
}

function drawEmotionChart(tl) {
  const host = $('#em-chart');
  if (!host) return;
  const W = 900, H = 240, PAD = { l: 34, r: 14, t: 16, b: 26 };
  const iw = W - PAD.l - PAD.r, ih = H - PAD.t - PAD.b;
  const n = tl.length;
  const xAt = (i) => PAD.l + (n === 1 ? iw / 2 : (i / (n - 1)) * iw);
  const yAt = (v) => PAD.t + ih / 2 - (Math.max(-1, Math.min(1, v)) * ih) / 2;

  const pts = tl.map((d, i) => [xAt(i), yAt(d.score || 0)]);
  const line = pts.map((p, i) => `${i ? 'L' : 'M'}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(' ');
  const zeroY = yAt(0);
  const areaPos = `${line} L${pts[pts.length - 1][0].toFixed(1)},${zeroY} L${pts[0][0].toFixed(1)},${zeroY} Z`;

  const dots = tl.map((d, i) => {
    const color = d.label === 'positive' ? '#10b981' : d.label === 'negative' ? '#ef4444' : '#71717a';
    return `<circle class="em-dot" cx="${xAt(i).toFixed(1)}" cy="${yAt(d.score || 0).toFixed(1)}" r="3.5"
      fill="${color}" onclick="window.seekVideo && window.seekVideo(${Number(d.seconds) || 0})">
      <title>${esc(d.time)} — ${esc(d.label)} (${(d.score ?? 0).toFixed(2)})\n${esc((d.text || '').slice(0, 120))}</title>
    </circle>`;
  }).join('');

  const ticks = tl.filter((_, i) => n <= 8 || i % Math.ceil(n / 8) === 0)
    .map((d) => {
      const i = tl.indexOf(d);
      return `<text class="em-label" x="${xAt(i).toFixed(1)}" y="${H - 8}" text-anchor="middle">${esc(d.time)}</text>`;
    }).join('');

  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
    <clipPath id="em-clip-pos"><rect x="0" y="${PAD.t}" width="${W}" height="${(zeroY - PAD.t).toFixed(1)}"/></clipPath>
    <clipPath id="em-clip-neg"><rect x="0" y="${zeroY.toFixed(1)}" width="${W}" height="${(PAD.t + ih - zeroY).toFixed(1)}"/></clipPath>
    <path class="em-area-pos" d="${areaPos}" clip-path="url(#em-clip-pos)"/>
    <path class="em-area-neg" d="${areaPos}" clip-path="url(#em-clip-neg)"/>
    <line class="em-zero" x1="${PAD.l}" y1="${zeroY.toFixed(1)}" x2="${W - PAD.r}" y2="${zeroY.toFixed(1)}"/>
    <line class="em-axis" x1="${PAD.l}" y1="${PAD.t}" x2="${PAD.l}" y2="${PAD.t + ih}"/>
    <text class="em-label" x="6" y="${PAD.t + 8}">+1</text>
    <text class="em-label" x="8" y="${zeroY + 3}">0</text>
    <text class="em-label" x="6" y="${PAD.t + ih}">−1</text>
    <path class="em-line" d="${line}"/>
    ${dots}${ticks}
  </svg>`;
}

// ═══════════════════════════════════════════════════════════
//  Highlight reel
// ═══════════════════════════════════════════════════════════
async function makeHighlightReel() {
  if (!state.jobId) { say('Process a video first', 'error'); return; }
  const btn = $('#btn-reel');
  if (typeof btnLabel === 'function') btnLabel(btn, 'Cutting…');
  showSection('reel-section');
  const host = $('#reel-content');
  host.innerHTML = '<div class="feat-empty"><span class="feat-spinner"></span><p style="margin-top:12px">Cutting the best moments together — this re-encodes video, give it a moment.</p></div>';
  try {
    const res = await fetch(`/api/highlights/${state.jobId}`, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (!data.video_url) throw new Error(data.error || 'No reel produced');
    host.innerHTML = `
      <div class="reel-wrap">
        <video id="reel-video" controls preload="metadata" src="${esc(data.video_url)}"></video>
        <div class="feat-toolbar" style="margin-top:var(--space-md)">
          <a class="toolbar-btn" href="${esc(data.video_url)}" download="highlights.mp4">⬇ <span class="btn-label">Download MP4</span></a>
          <span class="feat-hint">${(data.clips || []).length} clips · ${fmtTime(data.duration_s)} · ${(data.size_mb ?? 0).toFixed(1)} MB</span>
        </div>
        <div class="reel-clips">${(data.clips || []).map((c, i) =>
          `<span class="reel-clip" data-t="${Number(c.start) || 0}" title="${esc(c.summary || '')}">${i + 1}. ${fmtTime(c.start)}</span>`
        ).join('')}</div>
      </div>`;
    host.querySelectorAll('.reel-clip').forEach(el => {
      el.addEventListener('click', () => window.seekVideo && window.seekVideo(Number(el.dataset.t)));
    });
    say('Highlight reel ready', 'success');
  } catch (err) {
    host.innerHTML = `<div class="feat-empty"><span class="icon">🎬</span><p>Could not build a highlight reel</p><p class="feat-hint">${esc(err.message)}</p></div>`;
    say('Highlight reel failed', 'error');
  } finally {
    if (typeof btnLabel === 'function') btnLabel(btn, 'Highlight Reel');
  }
}

// ═══════════════════════════════════════════════════════════
//  Toolbar wiring
// ═══════════════════════════════════════════════════════════
function setupFeatureToolbar() {
  $('#btn-reel')?.addEventListener('click', makeHighlightReel);
  $('#btn-gsearch')?.addEventListener('click', () => openFeatModal('gsearch-modal', () => $('#gsearch-input')?.focus()));
  $('#btn-study')?.addEventListener('click', openStudy);
  document.addEventListener('click', (e) => {
    const c = e.target.closest('[data-feat-close]');
    if (c) closeFeatModal(c.getAttribute('data-feat-close'));
  });
}

function openFeatModal(id, after) {
  $(`#${id}`)?.classList.remove('hidden');
  if (after) setTimeout(after, 60);
}
function closeFeatModal(id) { $(`#${id}`)?.classList.add('hidden'); }

// ═══════════════════════════════════════════════════════════
//  Cross-video semantic search
// ═══════════════════════════════════════════════════════════
function setupGlobalSearch() {
  const input = $('#gsearch-input');
  const btn = $('#gsearch-go');
  if (!input) return;
  const run = () => runGlobalSearch(input.value);
  btn?.addEventListener('click', run);
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') run(); });
  $('#gsearch-backfill')?.addEventListener('click', async () => {
    const b = $('#gsearch-backfill');
    b.disabled = true; b.textContent = 'Indexing…';
    try {
      const res = await fetch('/api/search/global/backfill', { method: 'POST' });
      const d = await res.json();
      say(`Indexed ${d.indexed || 0} past videos`, 'success');
    } catch { say('Backfill failed', 'error'); }
    finally { b.disabled = false; b.textContent = 'Index past videos'; }
  });
}

async function runGlobalSearch(q) {
  const host = $('#gsearch-results');
  if (!q || !q.trim()) { say('Type something to search for', 'error'); return; }
  host.innerHTML = '<div class="feat-empty"><span class="feat-spinner"></span></div>';
  try {
    const res = await fetch(`/api/search/global?q=${encodeURIComponent(q.trim())}&limit=15`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    const hits = data.results || [];
    if (!hits.length) {
      host.innerHTML = '<div class="feat-empty"><span class="icon">🔍</span><p>No matches across your library.</p><p class="feat-hint">If you processed videos before this feature existed, click “Index past videos” first.</p></div>';
      return;
    }
    host.innerHTML = hits.map(h => `
      <div class="gs-hit" data-job="${esc(h.job_id)}" data-t="${Number(h.start) || 0}">
        <div class="title">${esc(h.title || 'Untitled')}</div>
        <div class="meta"><span>▸ ${esc(h.time_range || '')}</span><span class="gs-score">${Math.round((h.score || 0) * 100)}% match</span></div>
        <div class="snippet">${esc((h.text || '').slice(0, 260))}…</div>
      </div>`).join('');
    host.querySelectorAll('.gs-hit').forEach(el => {
      el.addEventListener('click', () => {
        const job = el.dataset.job, t = el.dataset.t;
        if (job === state.jobId) {
          closeFeatModal('gsearch-modal');
          window.seekVideo && window.seekVideo(Number(t));
        } else {
          window.location.href = `/app?job=${encodeURIComponent(job)}&t=${t}`;
        }
      });
    });
  } catch (err) {
    host.innerHTML = `<div class="feat-empty"><span class="icon">⚠️</span><p>${esc(err.message)}</p></div>`;
  }
}

// ═══════════════════════════════════════════════════════════
//  Playlist / batch
// ═══════════════════════════════════════════════════════════
function setupPlaylist() {
  $('#btn-playlist')?.addEventListener('click', expandPlaylist);
  $('#pl-select-all')?.addEventListener('change', (e) => {
    $$('#pl-list input[type="checkbox"]').forEach(cb => { cb.checked = e.target.checked; });
  });
  $('#pl-process')?.addEventListener('click', processPlaylistBatch);
}

async function expandPlaylist() {
  const url = ($('#video-url')?.value || '').trim();
  if (!url) { say('Paste a playlist URL first', 'error'); return; }
  const btn = $('#btn-playlist');
  btn.disabled = true;
  const orig = btn.innerHTML;
  btn.innerHTML = '<span class="feat-spinner"></span>';
  try {
    const fd = new FormData();
    fd.append('url', url);
    fd.append('max_videos', '20');
    const res = await fetch('/api/playlist/expand', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    const vids = data.videos || [];
    if (!vids.length) throw new Error(data.error || 'No videos found — is this really a playlist URL?');
    feat.playlist = vids;
    $('#pl-title').textContent = data.playlist_title || 'Playlist';
    $('#pl-count').textContent = `${data.count || vids.length} videos`;
    $('#pl-list').innerHTML = vids.map(v => `
      <label class="pl-item">
        <input type="checkbox" checked value="${esc(v.url)}">
        <span class="idx">${v.index}</span>
        <span class="t" title="${esc(v.title)}">${esc(v.title)}</span>
        <span class="d">${esc(v.duration || '')}</span>
      </label>`).join('');
    $('#pl-batch-status').innerHTML = '';
    openFeatModal('playlist-modal');
  } catch (err) {
    say(err.message, 'error');
  } finally {
    btn.disabled = false; btn.innerHTML = orig;
  }
}

async function processPlaylistBatch() {
  const urls = Array.from($$('#pl-list input[type="checkbox"]'))
    .filter(cb => cb.checked).map(cb => cb.value);
  if (!urls.length) { say('Select at least one video', 'error'); return; }
  const btn = $('#pl-process');
  btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append('urls', JSON.stringify(urls));
    fd.append('language', state.language || 'en');
    fd.append('note_style', state.noteStyle || 'standard');
    const res = await fetch('/api/playlist/process', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    feat.batchJobs = (data.jobs || []).map(j => ({ ...j, progress: 0, stage: 'queued' }));
    say(`Queued ${data.count} videos`, 'success');
    pollBatch();
  } catch (err) {
    say(err.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

function pollBatch() {
  clearInterval(feat.batchTimer);
  const render = () => {
    $('#pl-batch-status').innerHTML = feat.batchJobs.map(j => `
      <div class="pl-job">
        <span style="width:64px;font-family:'JetBrains Mono',monospace;font-size:0.72rem">${esc(j.job_id)}</span>
        <span class="bar"><i style="width:${Math.max(0, j.progress)}%"></i></span>
        <span style="width:120px;text-align:right;color:var(--text-muted)">${esc(j.stage)}</span>
        ${j.progress >= 100 ? `<a class="toolbar-btn" href="/app?job=${esc(j.job_id)}" target="_blank" style="padding:3px 9px;font-size:0.72rem">Open</a>` : ''}
      </div>`).join('');
  };
  render();
  feat.batchTimer = setInterval(async () => {
    let allDone = true;
    await Promise.all(feat.batchJobs.map(async (j) => {
      if (j.progress >= 100 || j.stage === 'failed') return;
      allDone = false;
      try {
        const r = await fetch(`/api/status-poll/${j.job_id}`);
        if (!r.ok) return;
        const s = await r.json();
        j.progress = s.progress ?? j.progress;
        j.stage = s.stage || j.stage;
      } catch {}
    }));
    render();
    if (allDone) clearInterval(feat.batchTimer);
  }, 2500);
}

// ═══════════════════════════════════════════════════════════
//  Spaced repetition (SM-2)
// ═══════════════════════════════════════════════════════════
function setupSRS() {
  $('#srs-seed')?.addEventListener('click', seedSRS);
  $('#srs-reveal')?.addEventListener('click', revealSRS);
  $$('.srs-grade').forEach(b => b.addEventListener('click', () => gradeSRS(Number(b.dataset.q))));
}

async function openStudy() {
  openFeatModal('srs-modal');
  await refreshSRS();
}

async function refreshSRS() {
  try {
    const [dueRes, statRes] = await Promise.all([
      fetch('/api/srs/due?limit=40'), fetch('/api/srs/stats'),
    ]);
    const due = await dueRes.json();
    const stats = await statRes.json();
    $('#srs-stats').innerHTML = `
      <div class="em-stat"><span class="v">${stats.total || 0}</span><span class="k">Cards</span></div>
      <div class="em-stat"><span class="v" style="color:#f59e0b">${stats.due_today || 0}</span><span class="k">Due</span></div>
      <div class="em-stat"><span class="v" style="color:#10b981">${stats.learned || 0}</span><span class="k">Mature</span></div>
      <div class="em-stat"><span class="v">${(stats.avg_ease ?? 2.5).toFixed(2)}</span><span class="k">Avg ease</span></div>`;
    feat.srsQueue = due.cards || [];
    feat.srsIndex = 0;
    showSRSCard();
  } catch {
    $('#srs-stats').innerHTML = '<p class="feat-hint">Could not load your deck.</p>';
  }
}

function showSRSCard() {
  const stage = $('#srs-stage'), grades = $('#srs-grades'), reveal = $('#srs-reveal');
  const card = feat.srsQueue[feat.srsIndex];
  feat.srsRevealed = false;
  if (!card) {
    stage.innerHTML = '<div class="srs-card"><div><span style="font-size:2rem">🎉</span><p style="margin-top:10px">Nothing due right now.</p><p class="feat-hint" style="margin-top:6px">Add this video\'s flashcards to keep going.</p></div></div>';
    grades.classList.add('hidden'); reveal.classList.add('hidden');
    $('#srs-progress').textContent = '';
    return;
  }
  stage.innerHTML = `<div class="srs-card" id="srs-face"><span class="side-label">Question</span><div>${esc(card.front)}</div></div>`;
  grades.classList.add('hidden');
  reveal.classList.remove('hidden');
  $('#srs-progress').textContent = `${feat.srsIndex + 1} of ${feat.srsQueue.length} · ${card.title || ''}`;
  $('#srs-face').addEventListener('click', revealSRS);
}

function revealSRS() {
  const card = feat.srsQueue[feat.srsIndex];
  if (!card || feat.srsRevealed) return;
  feat.srsRevealed = true;
  $('#srs-stage').innerHTML =
    `<div class="srs-card"><span class="side-label">Answer</span><div>${esc(card.back)}</div></div>`;
  $('#srs-reveal').classList.add('hidden');
  $('#srs-grades').classList.remove('hidden');
}

async function gradeSRS(quality) {
  const card = feat.srsQueue[feat.srsIndex];
  if (!card) return;
  try {
    const res = await fetch(`/api/srs/review/${card.card_id}?quality=${quality}`, { method: 'POST' });
    const d = await res.json();
    if (res.ok) {
      const days = d.interval === 1 ? '1 day' : `${d.interval} days`;
      say(`Next review in ${days}`, 'info');
    }
  } catch {}
  feat.srsIndex += 1;
  showSRSCard();
  if (feat.srsIndex >= feat.srsQueue.length) refreshSRS();
}

async function seedSRS() {
  if (!state.jobId) { say('Process a video first', 'error'); return; }
  const btn = $('#srs-seed');
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = 'Generating…';
  try {
    const res = await fetch(`/api/srs/seed/${state.jobId}`, { method: 'POST' });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    say(`Added ${d.added} cards (${d.skipped} already known)`, 'success');
    await refreshSRS();
  } catch (err) {
    say(err.message, 'error');
  } finally {
    btn.disabled = false; btn.textContent = orig;
  }
}

// ═══════════════════════════════════════════════════════════
//  Live transcription over WebSocket
// ═══════════════════════════════════════════════════════════
function setupLiveTranscribe() {
  $('#live-start')?.addEventListener('click', startLive);
  $('#live-stop')?.addEventListener('click', stopLive);
  $('#live-finalize')?.addEventListener('click', finalizeLive);
}

async function startLive() {
  if (feat.live.active) return;
  if (!navigator.mediaDevices?.getUserMedia) { say('Microphone not available in this browser', 'error'); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const sessionId = `live_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
    feat.live.sessionId = sessionId;
    feat.live.text = '';
    feat.live.seconds = 0;

    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${location.host}/ws/live/${sessionId}`);
    ws.binaryType = 'arraybuffer';
    feat.live.ws = ws;

    ws.onmessage = (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'partial') {
        feat.live.text = msg.full_text || (feat.live.text + ' ' + (msg.text || ''));
        const host = $('#live-transcript');
        if (host) {
          host.innerHTML = `${esc(feat.live.text)}<span class="fresh"></span>`;
          host.scrollTop = host.scrollHeight;
        }
      } else if (msg.type === 'error') {
        say(msg.message || 'Live transcription error', 'error');
      }
    };
    ws.onerror = () => say('Live connection failed', 'error');

    await new Promise((resolve, reject) => {
      ws.onopen = resolve;
      setTimeout(() => reject(new Error('WebSocket timeout')), 8000);
    });

    const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
      ? 'audio/webm;codecs=opus' : 'audio/webm';
    const rec = new MediaRecorder(stream, { mimeType: mime });
    rec.ondataavailable = (e) => {
      if (e.data && e.data.size > 0 && ws.readyState === WebSocket.OPEN) {
        e.data.arrayBuffer().then(buf => ws.send(buf)).catch(() => {});
      }
    };
    rec.start(3000);  // 3s chunks — the server buffers them cumulatively
    feat.live.recorder = rec;
    feat.live.active = true;

    $('#live-dot')?.classList.add('on');
    $('#live-start').classList.add('hidden');
    $('#live-stop').classList.remove('hidden');
    $('#live-state').textContent = 'Recording — transcribing as you speak';
    feat.live.timer = setInterval(() => {
      feat.live.seconds += 1;
      const t = $('#live-timer'); if (t) t.textContent = fmtTime(feat.live.seconds);
    }, 1000);
  } catch (err) {
    say(`Microphone access failed: ${err.message}`, 'error');
  }
}

function stopLive() {
  const L = feat.live;
  if (!L.active) return;
  L.active = false;
  clearInterval(L.timer);
  try { L.recorder?.stop(); L.recorder?.stream?.getTracks().forEach(t => t.stop()); } catch {}
  try { if (L.ws?.readyState === WebSocket.OPEN) L.ws.send('stop'); } catch {}
  $('#live-dot')?.classList.remove('on');
  $('#live-stop').classList.add('hidden');
  $('#live-start').classList.remove('hidden');
  $('#live-finalize').classList.remove('hidden');
  $('#live-state').textContent = 'Stopped — turn it into notes when ready';
}

async function finalizeLive() {
  const L = feat.live;
  if (!L.sessionId) return;
  const btn = $('#live-finalize');
  btn.disabled = true; btn.textContent = 'Building notes…';
  try {
    const fd = new FormData();
    fd.append('language', state.language || 'en');
    fd.append('title', $('#live-title')?.value?.trim() || 'Live Recording');
    fd.append('note_style', state.noteStyle || 'standard');
    const res = await fetch(`/api/live/${L.sessionId}/finalize`, { method: 'POST', body: fd });
    const d = await res.json();
    if (!res.ok) throw new Error(d.detail || `HTTP ${res.status}`);
    say(`Transcribed ${d.word_count} words — generating notes`, 'success');
    state.jobId = d.job_id;
    hideSection('input-section');
    showSection('processing-section');
    if (typeof startPolling === 'function') startPolling();
    try { L.ws?.close(); } catch {}
    feat.live = { ws: null, recorder: null, sessionId: null, timer: null, seconds: 0, text: '', active: false };
  } catch (err) {
    say(err.message, 'error');
  } finally {
    btn.disabled = false; btn.textContent = '✨ Make Notes';
  }
}
