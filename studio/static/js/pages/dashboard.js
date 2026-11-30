import { api } from '../api.js';
import { h, icon, badge, statusBadge, platformBadge, fmtDateTime, fmtTime, fmtRel, fmtDur, fmtSize, fmtGB, fmtNum, titleCase, act, skeleton, errorState, emptyState } from '../ui.js';
import { pageHead, card, kv, jobCard } from '../comp.js';
import { sparkline, gauge } from '../charts.js';

const hist = { queued: [], running: [], failed: [], done: [] };

function kpi(label, key, tone, jobs) {
  const arr = hist[key];
  return h('div', { class: `card kpi tone-${tone}` }, h('span', { class: 'k-l' }, label), h('span', { class: 'k-v' }, fmtNum(jobs[key] ?? 0)),
    sparkline(arr.length > 1 ? arr : [jobs[key] || 0, jobs[key] || 0], { color: `var(--${tone === 'blue' ? 'blue' : tone === 'ok' ? 'ok' : tone === 'err' ? 'err' : 'gold'})`, label: `${label} trend (this session)` }));
}

function providerRow(p) {
  return h('div', { class: 'list-item' },
    h('span', { class: `dot ${p.configured ? (p.last_error && (!p.last_ok || p.last_error_at > p.last_ok) ? 'warn' : 'ok') : 'err'}` }),
    h('div', { class: 'grow' }, h('b', {}, p.label || ({ openai: 'OpenAI', gemini: 'Gemini', groq: 'Groq', cloudflare: 'Cloudflare Workers AI', openrouter: 'OpenRouter', deepseek: 'DeepSeek', cohere: 'Cohere' }[p.id] || p.id)), h('span', { class: 'muted sm' }, `${p.model || 'no model'} · ${p.calls} calls · ${p.failures} failures`),
      p.last_error ? h('p', { class: 'txt-err sm' }, `Last error ${fmtRel(p.last_error_at)}: ${p.last_error}`) : p.last_ok ? h('p', { class: 'muted sm' }, `Last OK ${fmtRel(p.last_ok)}`) : null),
    h('div', { class: 'row' }, p.primary ? badge('Primary', 'gold') : null, badge(p.configured ? 'Configured' : 'Not configured', p.configured ? 'ok' : 'err')));
}

function quotaCard(q) {
  if (!q) return null;
  const name = (id) => ({ openai: 'OpenAI', gemini: 'Gemini', groq: 'Groq', cloudflare: 'Cloudflare Workers AI', openrouter: 'OpenRouter', deepseek: 'DeepSeek', cohere: 'Cohere' }[id] || id);
  const stateBadge = { ok: badge('Quota OK', 'ok'), exhausted: badge('Daily quota used up', 'warn'), paused: badge('Paused until reset', 'warn'), not_configured: badge('No AI key', 'err') }[q.state] || badge(q.state, 'muted');
  const rows = (q.providers || []).filter((p) => p.configured).map((p) => {
    const pct = p.daily_limit ? Math.min(100, (p.used_today / p.daily_limit) * 100) : null;
    return h('div', { class: 'stack sm' },
      h('div', { class: 'row between' }, h('b', {}, name(p.id)), p.paused ? badge(`paused · ${p.pause_kind}`, 'warn') : badge('available', 'ok')),
      pct == null ? h('p', { class: 'muted sm' }, `${p.used_today} requests today · no fixed daily limit known`)
        : gauge(pct, { label: 'Used today', value: `${p.used_today} of ${p.daily_limit} · about ${p.remaining_est} left` }),
      h('p', { class: 'muted sm' }, p.paused ? `Resumes ${fmtDateTime(p.paused_until)} (${fmtRel(p.paused_until)}).` : `${p.window}; next reset ${fmtDateTime(p.reset_at)}`));
  });
  const need = q.pending_calls
    ? h('p', { class: 'sm' }, `${q.pending_calls} request(s) still needed for ${q.pending_projects} unfinished script(s)`,
      q.extra_days_needed ? ` — about ${q.extra_days_needed} extra day(s) of free quota. Jobs pause and resume on their own; saved sections are never regenerated.` : '.')
    : h('p', { class: 'muted sm' }, 'No unfinished scripts are waiting for AI requests.');
  return card('AI quota (free tier)', h('div', { class: 'stack' }, h('div', { class: 'row' }, stateBadge), rows.length ? rows : h('p', { class: 'muted sm' }, 'Set GEMINI_API_KEY or OPENAI_API_KEY on the server.'), need,
    q.resume_at ? h('p', { class: 'sm' }, `All providers resume ${fmtDateTime(q.resume_at)} (${fmtRel(q.resume_at)}).`) : null,
    h('p', { class: 'faint sm' }, 'Remaining requests are an estimate from this server’s own request counter; Google’s limits can differ by model.')));
}

function aiProvidersCard(d) {
  const provs = d.providers || [];
  if (!provs.length) return null;
  const status = (p) => (!p.configured ? badge('No key', 'muted') : p.paused_until ? badge(`Paused · ${p.pause_kind || 'limit'}`, 'warn') : p.last_error_at && (!p.last_ok || p.last_error_at > p.last_ok) ? badge('Erroring', 'err') : badge('Ready', 'ok'));
  const rows = provs.map((p) => h('tr', {},
    h('td', {}, `${p.priority}`), h('td', {}, h('b', {}, p.label || p.id), p.primary ? h('span', { class: 'faint sm' }, ' · primary') : null),
    h('td', {}, status(p)), h('td', {}, `${p.used_today}`), h('td', {}, p.remaining_est == null ? '—' : `~${p.remaining_est}`), h('td', {}, `${p.errors_24h}`),
    h('td', { class: 'faint sm' }, p.paused_until ? `back ${fmtRel(p.paused_until)}` : (p.last_error || '').slice(0, 70))));
  const hist = (d.ai_history || []).slice(0, 8).map((e) => h('li', { class: 'sm' }, `${fmtRel(e.ts)} · `, h('b', {}, e.provider), e.event === 'fallback' ? ` → ${e.to_provider} (fallback)` : ` ${e.event}${e.status ? ' ' + e.status : ''}`, e.detail ? h('span', { class: 'faint' }, ` — ${e.detail.slice(0, 80)}`) : null));
  return card('AI providers & fallback', h('div', { class: 'stack' },
    h('div', { class: 'table-wrap' }, h('table', { class: 'table' }, h('thead', {}, h('tr', {}, ['#', 'Provider', 'Status', 'Used today', 'Left (est.)', 'Errors 24h', 'Note'].map((x) => h('th', {}, x)))), h('tbody', {}, rows))),
    h('p', { class: 'faint sm' }, 'Requests go to the first ready provider in this order and fall back automatically on quota, HTTP errors or a missing key. Keys are set as server environment variables and are never shown.'),
    hist.length ? h('div', {}, h('b', { class: 'sm' }, 'Recent fallback / error history'), h('ul', { class: 'stack sm' }, hist)) : h('p', { class: 'muted sm' }, 'No provider errors recorded yet.')));
}

function renderBackendCard(rb) {
  if (!rb) return null;
  const cls = rb.configured ? badge(rb.backend === 'kaggle' ? 'Kaggle selected' : 'Kaggle available (not selected)', rb.backend === 'kaggle' ? 'ok' : 'muted') : badge('Kaggle not configured', 'muted');
  const jobs = (rb.jobs || []).map((j) => h('li', { class: 'sm' }, `${j.job_id.slice(0, 8)} · project ${j.project_id} · `, h('b', {}, j.status), ` · attempt ${j.attempt}`, j.error ? h('span', { class: 'faint' }, ` — ${j.error.slice(0, 80)}`) : null));
  return card('Render backend', h('div', { class: 'stack' }, h('div', { class: 'row' }, badge('Render Free: control plane + local fallback', 'ok'), cls),
    h('p', { class: 'faint sm' }, 'Kaggle is optional batch rendering through the official Kaggle API (private dataset + notebook, polled by Studio). It is not a server and gives no guaranteed execution; Studio falls back to local segmented rendering.'),
    jobs.length ? h('ul', { class: 'stack' }, jobs) : null));
}

function render(d, ctx, reload) {
  const r = d.resources || {}, a = d.automation || {}, t = d.telegram || {};
  const diskUsed = r.disk_total_gb ? ((r.disk_total_gb - r.disk_free_gb) / r.disk_total_gb) * 100 : null;
  const memNote = r.mem_free_mb == null ? 'n/a' : `${fmtNum(Math.round(r.mem_free_mb))} MB free`;
  const out = h('div', { class: 'stack' });
  if (d.alerts?.length) out.append(h('div', { class: 'stack sm', role: 'region', 'aria-label': 'Alerts' }, d.alerts.map((al) => h('div', { class: `banner ${al.level === 'error' ? 'error' : al.level === 'warn' ? 'warn' : 'info'}` }, icon(al.level === 'info' ? 'info' : 'alert'), h('div', {}, al.msg, ' ', h('span', { class: 'mono faint' }, al.code))))));
  out.append(h('div', { class: 'grid cols-4 kpis' }, kpi('Queued', 'queued', 'gold', d.jobs), kpi('Running', 'running', 'blue', d.jobs), kpi('Failed', 'failed', 'err', d.jobs), kpi('Done', 'done', 'ok', d.jobs)));

  out.append(h('div', { class: 'grid cols-3' },
    card('System health', h('div', {},
      kv('Backend', h('span', {}, h('span', { class: `dot ${d.backend?.ok ? 'ok' : 'err'}` }), d.backend?.ok ? 'Healthy' : 'Down')),
      kv('Version', d.backend?.version), kv('Uptime', fmtDur(d.backend?.uptime_s)),
      kv('Studio workers', badge(d.backend?.studio_workers ? 'Running' : 'Stopped', d.backend?.studio_workers ? 'ok' : 'err')), kv('DB schema', d.backend?.db_schema)),
    { actions: h('span', { class: 'muted sm' }, `Updated ${fmtTime(d.now)}`) }),
    card('Telegram', h('div', {},
      kv('Status', t.configured ? badge(t.connected ? 'Connected' : 'Disconnected', t.connected ? 'ok' : 'err') : badge('Not configured', 'warn')),
      kv('Bot', t.bot_username ? '@' + t.bot_username : '—'), kv('Chat', badge(t.chat_configured ? 'Configured' : 'Missing', t.chat_configured ? 'ok' : 'warn')),
      kv('Pending updates', t.pending_updates ?? '—'), t.error ? h('p', { class: 'txt-err sm pad' }, t.error) : null)),
    card('AI providers', h('div', {}, (d.providers || []).map(providerRow)), { actions: h('a', { class: 'btn sm ghost', href: '#/settings' }, 'Configure') })));

  const qc = quotaCard(d.quota);
  if (qc) out.append(qc);
  const apc = aiProvidersCard(d);
  if (apc) out.append(apc);
  const rbc = renderBackendCard(d.render_backend);
  if (rbc) out.append(rbc);
  const pickList = a.today?.picks?.length ? h('div', { class: 'stack sm' }, a.today.picks.map((p) => h('div', { class: 'pick' }, h('div', { class: 'row between' }, platformBadge(p.platform), badge(p.category, 'muted')),
    h('b', {}, p.title), p.project_id ? h('a', { class: 'sm', href: `#/renderer?project=${p.project_id}` }, `Project #${p.project_id} →`) : h('span', { class: 'muted sm' }, 'Project not created yet'))))
    : emptyState({ icon: 'star', title: 'No picks for today', text: 'Picks appear once automation selects three titles.' });
  out.append(h('div', { class: 'grid split' },
    card('Automation', h('div', { class: 'stack' }, h('div', { class: 'grid cols-3 keep2' }, h('div', {}, h('p', { class: 'lbl-s' }, 'State'), statusBadge(a.state === 'running' ? 'running' : a.state)),
      h('div', {}, h('p', { class: 'lbl-s' }, 'Schedule'), h('b', {}, `${a.schedule || '—'} ICT`)), h('div', {}, h('p', { class: 'lbl-s' }, 'Next run'), h('b', {}, fmtDateTime(a.next_run)))),
    h('p', { class: 'lbl-s' }, `Today's three picks${a.today?.date ? ' · ' + a.today.date : ''}`), pickList), { actions: h('a', { class: 'btn sm ghost', href: '#/automation' }, 'Manage') }),
    card('Resources', h('div', { class: 'stack' },
      gauge(diskUsed, { label: 'Disk', value: `${fmtGB(r.disk_free_gb)} free of ${fmtGB(r.disk_total_gb)}` }),
      gauge(null, { label: 'Memory', value: memNote }),
      h('div', { class: 'gauge' }, h('div', { class: 'row' }, badge(`ffmpeg ${r.ffmpeg ? 'available' : 'missing'}`, r.ffmpeg ? 'ok' : 'err'), badge(`GPU ${r.gpu ? 'available' : 'not available'}`, r.gpu ? 'ok' : 'muted'), badge(`${r.cpu_count ?? '?'} CPU`, 'muted'))),
      kv('Data directory', fmtGB(r.data_dir_gb))))));

  out.append(card('Running jobs', d.running_jobs?.length ? h('div', { class: 'job-grid' }, d.running_jobs.map((j) => jobCard(j, { onOpen: () => ctx.navigate(`#/renderer?project=${j.project_id}`) })))
    : emptyState({ icon: 'video', title: 'No jobs running', text: 'Start a recap in Recap Studio or let Automation run on schedule.', action: h('a', { class: 'btn primary', href: '#/recap-studio' }, 'Open Recap Studio') }),
    { actions: h('a', { class: 'btn sm ghost', href: '#/renderer' }, 'Render queue') }));

  out.append(h('div', { class: 'grid cols-3' },
    card('Recent projects', d.recent_projects?.length ? h('div', {}, d.recent_projects.map((p) => h('a', { class: 'list-item', href: `#/projects?project=${p.id}`, style: { color: 'inherit', textDecoration: 'none' } },
      h('div', { class: 'grow' }, h('b', {}, p.title), h('span', { class: 'muted sm' }, `${p.date} · ${p.category || '—'}`)), platformBadge(p.platform), statusBadge(p.status)))) : emptyState({ icon: 'folder', title: 'No projects yet' })),
    card('Recent videos', d.recent_videos?.length ? h('div', {}, d.recent_videos.map((v) => h('div', { class: 'list-item' }, h('div', { class: 'grow' }, h('b', {}, v.title), h('span', { class: 'muted sm' }, `${fmtSize(v.size)} · ${fmtDur(v.duration)} · ${fmtRel(v.created)}`)), platformBadge(v.platform),
      h('a', { class: 'btn sm', href: `/api/files/${v.file_id}/download`, 'aria-label': `Download ${v.title}` }, icon('download', 14))))) : emptyState({ icon: 'video', title: 'No finished videos yet' })),
    card('Recent errors', d.recent_errors?.length ? h('div', {}, d.recent_errors.map((e) => h('div', { class: 'list-item' }, h('div', { class: 'grow' }, h('b', { class: 'txt-err' }, e.msg), h('span', { class: 'muted sm' }, `${fmtDateTime(e.ts)} · ${e.stage || '—'} · job #${e.job_id ?? '—'}`)), e.platform ? platformBadge(e.platform) : null)))
      : h('p', { class: 'muted pad' }, 'No recent errors.'))));
  return out;
}

export default async function page(ctx) {
  ctx.root.append(pageHead('Dashboard', 'Live overview of the recap pipeline. Refreshes every 5 seconds while this tab is visible.'));
  const box = h('div', {}, skeleton('cards', 4));
  ctx.root.append(box);
  let sig = '', first = true, alive = true;
  async function load() {
    try {
      const d = await api.get('/api/dashboard');
      if (!alive) return;
      for (const k of Object.keys(hist)) { hist[k].push(d.jobs?.[k] ?? 0); if (hist[k].length > 40) hist[k].shift(); }
      const s = JSON.stringify({ ...d, now: 0, backend: { ...d.backend, uptime_s: 0 } });
      if (s === sig) return;
      sig = s; first = false;
      box.replaceChildren(render(d, ctx, load));
    } catch (e) {
      if (!alive || e.status === 401) return;
      if (first) box.replaceChildren(errorState(e, () => { box.replaceChildren(skeleton('cards', 4)); load(); }));
    }
  }
  await load();
  ctx.poll.add(load, 5000);
  return { destroy() { alive = false; } };
}
