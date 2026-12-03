// Live job status: progress, current step, running time, last sign of life.
// Rows/blocks carry data-job="<id>"; children with data-f="<field>" are filled in.
// The page reloads when jobs start or finish so lists stay in step.
(function () {
  const root = document.querySelector('[data-live]');
  if (!root) return;
  const mode = root.dataset.live;            // "active" | "job"
  const rendered = root.dataset.ids || '';    // active job ids the server rendered
  let skew = 0;                               // server clock - browser clock

  function dur(s) {
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
    if (h) return `${h}h ${m}m`;
    if (m) return `${m}m ${String(sec).padStart(2, '0')}s`;
    return `${sec}s`;
  }

  let jobs = [];
  function paint() {
    const now = Date.now() / 1000 + skew;
    for (const j of jobs) {
      for (const el of document.querySelectorAll(`[data-job="${j.id}"]`)) {
        const set = (f, v) => { const e = el.querySelector(`[data-f="${f}"]`); if (e) e.textContent = v; };
        set('status', j.status);
        if (j.status === 'running') {
          set('msg', j.message || 'Working…');
          set('pct', Math.round(j.progress * 100) + '%');
          set('elapsed', 'running ' + dur(now - j.started));
          const quiet = now - (j.beat || j.started);
          set('beat', quiet > 20 ? `last update ${dur(quiet)} ago` : 'active');
          const b = el.querySelector('.bar > div');
          if (b) b.style.width = Math.max(2, Math.round(j.progress * 100)) + '%';
          el.classList.toggle('stale', quiet > 300);
        } else if (j.status === 'queued') {
          set('msg', j.ahead ? `waiting — ${j.ahead} job(s) ahead in the ${j.lane} queue` : 'starting next');
          set('elapsed', 'queued ' + dur(now - j.created));
        }
      }
    }
  }

  async function poll() {
    try {
      const r = await fetch('/api/status', { cache: 'no-store' });
      if (r.status === 401) { location.reload(); return; }
      if (!r.ok) return;
      const d = await r.json();
      skew = d.now - Date.now() / 1000;
      jobs = d.jobs;
      if (mode === 'active') {
        const ids = d.jobs.filter(j => j.status === 'running').map(j => j.id).join(',');
        if (ids !== rendered) { location.reload(); return; }
        const badge = document.querySelector('[data-f="queued-total"]');
        if (badge) badge.textContent = d.queued;
      } else if (mode === 'job') {
        const id = Number(root.dataset.job);
        const j = d.jobs.find(x => x.id === id);
        if (!j && root.dataset.status !== 'done' && root.dataset.status !== 'failed' && root.dataset.status !== 'cancelled') {
          location.reload(); return;  // it finished
        }
        if (j && j.status !== root.dataset.status) { location.reload(); return; }
      }
      paint();
    } catch (e) { /* server restarting: try again next tick */ }
  }
  poll();
  setInterval(poll, 3000);
  setInterval(paint, 1000);  // keep the clocks ticking between polls
})();
