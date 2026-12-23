/* ─────────────────────────────────────────────────────────────
   progress.js — standalone progress tab

   The MV3 service worker cannot be trusted to survive a multi-minute
   transcription, so background.js hands the job off to this page. A
   tab is not evicted, so the poll runs to completion and then swaps
   itself for the web app's result view.
   ───────────────────────────────────────────────────────────── */

const $ = (id) => document.getElementById(id);

function setProgress(status) {
  const pct = Math.max(0, Math.min(100, Number(status && status.progress) || 0));
  $('bar-fill').style.width = pct + '%';
  $('progress-pct').textContent = pct + '%';
  $('progress-label').textContent = vnStageLabel(status);
}

function fail(text) {
  $('progress').hidden = true;
  const msg = $('msg');
  msg.textContent = text;
  msg.className = 'msg is-bad';
  msg.hidden = false;
  $('video-title').textContent = 'Could not process that video';
  $('video-sub').textContent = 'Nothing was queued on the server';
}

async function init() {
  const params = new URLSearchParams(location.search);
  const errorParam = params.get('error');
  if (errorParam) {
    fail(errorParam);
    return;
  }

  const saved = await vnLoadSettings();
  const jobId = params.get('job') || (saved.job && saved.job.jobId);
  const backend = vnNormalizeBase(params.get('backend') || (saved.job && saved.job.backend) || saved.backend);

  if (!jobId) {
    fail('No job to follow.');
    return;
  }

  if (saved.job && saved.job.title) $('video-title').textContent = saved.job.title;
  $('progress-job').textContent = 'job ' + jobId;
  $('open-now').addEventListener('click', () => {
    location.replace(vnResultUrl(backend, jobId));
  });

  try {
    await vnPollUntilDone(backend, jobId, setProgress);
    setProgress({ stage: 'completed', progress: 100, message: 'Done — opening notes' });
    await vnSave({ [VN_KEYS.job]: null });
    location.replace(vnResultUrl(backend, jobId));
  } catch (err) {
    await vnSave({ [VN_KEYS.job]: null });
    fail(err.message || 'Processing failed');
  }
}

document.addEventListener('DOMContentLoaded', init);
