/* TideRip web UI — plain JavaScript, no build step. */
'use strict';

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const BLANK = 'data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==';
const img = (id, size = 320) => (!id ? BLANK : /^https?:/.test(id) ? id : `https://resources.tidal.com/images/${String(id).replaceAll('-', '/')}/${size}x${size}.jpg`);
const isDz = (d) => String(d?.id || '').startsWith('dz:');
const srcBadge = (d) => (isDz(d) ? ' <span class="src" title="Found on Deezer — matched to Tidal when it downloads">Deezer</span>' : '');
document.addEventListener('error', (e) => { const t = e.target; if (t.tagName === 'IMG' && t.src !== BLANK) t.src = BLANK; }, true);
const artistOf = (it) => it?.artist?.name || (it?.artists || []).map((a) => a.name).join(', ');
const yearOf = (it) => (it?.releaseDate || it?.streamStartDate || '').slice(0, 4);
const dur = (s) => { s = +s || 0; const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60; return h ? `${h}:${String(m).padStart(2, '0')}:${String(x).padStart(2, '0')}` : `${m}:${String(x).padStart(2, '0')}`; };
const longDur = (s) => { s = +s || 0; return s >= 3600 ? `${Math.floor(s / 3600)} hr ${Math.floor((s % 3600) / 60)} min` : `${Math.floor(s / 60)} min ${s % 60} sec`; };
const E = (it) => (it?.explicit ? '<span class="e">E</span>' : '');
const LIVE = /\b(live|unplugged|in concert|on stage)\b/i;
const COMP = /\b(greatest hits|best of|the very best|collection|anthology|essentials?|hits)\b/i;

function store(k, v) {  // tiny per-browser memory for filter choices
  try { if (v === undefined) return localStorage.getItem('tr_' + k); localStorage.setItem('tr_' + k, v); } catch { /* private mode */ }
  return null;
}
const decadeOf = (it) => { const y = +yearOf(it); return y ? `${Math.floor(y / 10) * 10}s` : ''; };
const S = {
  st: null, jobs: {}, current: null, queued: new Set(), openJobs: new Set(),
  suggest: { for_you: [], new_hot: [], running: false }, sview: 'For you', sorder: 'Best for me', sfilter: '', shide: false,
  sgenre: store('sgenre') || '', sdecade: store('sdecade') || '',
  gaps: { artists: [], results: {}, running: false, sel: new Set(), filter: '', view: store('gview') || 'missing', dups: null },
  health: null,
  cache: { artist: {}, album: {} }, log: [],
};

// ------------------------------------------------------------------ API
async function api(path, opts = {}) {
  const o = { headers: { 'Content-Type': 'application/json' }, ...opts };
  if (o.body && typeof o.body === 'object' && !(o.body instanceof Blob) && !(o.body instanceof File)) o.body = JSON.stringify(o.body);
  const r = await fetch(path, o);
  let d = null;
  try { d = await r.json(); } catch { /* not json */ }
  if (!r.ok) {
    if (r.status === 401) location.href = '/login';
    const err = new Error(d?.error || (await r.text().catch(() => '')) || r.statusText);
    err.status = r.status; err.data = d;
    throw err;
  }
  return d;
}
function status(t, cls = '') { const el = $('#status'); el.textContent = t; el.className = `small ${cls || 'muted'}`; }
function toast(text, tag = 'done', onclick) {
  const t = document.createElement('div');
  t.className = `toast ${tag}`; t.textContent = text; t.onclick = () => { t.remove(); onclick && onclick(); };
  $('#toasts').appendChild(t); setTimeout(() => t.remove(), 5000);
}
const fail = (e) => { status(e.message || String(e), 'err'); toast(e.message || String(e), 'failed'); };

// ------------------------------------------------------------------ item registry (cards / rows -> data)
let REG = new Map(), regN = 0;
const keep = (type, data) => { const k = `i${++regN}`; REG.set(k, [type, data]); return k; };
const qkey = (type, data) => `${type}:${data?.id}`;
const isQueued = (type, data) => S.queued.has(qkey(type, data));

async function download(items) {
  items = items.filter(Boolean);
  if (!items.length) return status('Select something first.', 'warn');
  if (!S.st?.logged_in) { toast('Sign in to Tidal first', 'skipped'); return startLogin(); }
  try {
    const r = await api('/api/download', { method: 'POST', body: { items } });
    items.forEach(([t, d]) => S.queued.add(qkey(t, d)));
    markQueued();
    if (r.added) toast(`⬇ Added ${r.added} item${r.added > 1 ? 's' : ''} to downloads`, 'done', () => go('#/downloads'));
    else status('Those are already in the queue.', 'warn');
  } catch (e) { fail(e); }
}
function markQueued() {
  $$('[data-k]').forEach((el) => {
    const it = REG.get(el.dataset.k);
    if (!it || !isQueued(...it)) return;
    if (el.classList.contains('card')) { const s = $('.s', el); if (s && !s.classList.contains('q')) { s.classList.add('q'); s.textContent = '✓ Queued · ' + s.textContent; } }
    else el.classList.add('q');
  });
}

// ------------------------------------------------------------------ routing
const go = (h) => { if (location.hash !== h) location.hash = h; else route(); };
function scrollToId(id) { const el = document.getElementById(id); if (el) el.scrollIntoView({ behavior: 'smooth' }); }
window.addEventListener('hashchange', route);

async function route() {
  const h = location.hash || '#/search';
  const [path, qs] = h.slice(1).split('?');
  const params = new URLSearchParams(qs || '');
  const parts = path.split('/').filter(Boolean);
  REG = new Map(); hideMenu();
  const page = parts[0] || 'search';
  $$('#nav a').forEach((a) => a.classList.toggle('on', a.dataset.nav === (['artist', 'album'].includes(page) ? 'search' : page)));
  $('#main').scrollTop = 0;
  try {
    if (page === 'search') return pageSearch(params.get('q') || '');
    if (page === 'artist') return pageArtist(parts[1], params);
    if (page === 'album') return pageAlbum(parts[1], params.get('t'), params);
    if (page === 'foryou') return pageForYou();
    if (page === 'gaps') return pageGaps();
    if (page === 'downloads') return pageDownloads();
    if (page === 'settings') return pageSettings();
    if (page === 'health') return pageHealth();
    return pageSearch('');
  } catch (e) { fail(e); }
}
const main = (html) => { $('#main').innerHTML = html; };
const loading = (t = 'Loading…') => main(`<div class="page"><div class="empty">${esc(t)}</div></div>`);

// ------------------------------------------------------------------ cards & track tables
function card(type, data, title, sub, image, round = false) {
  const k = keep(type, data), q = isQueued(type, data);
  if (isDz(data) && type !== 'artist') sub = `${sub} · Deezer`;
  return `<div class="card ${round ? 'round' : ''}" data-k="${k}"><div class="img"><img loading="lazy" src="${image}" alt=""><button class="dl" data-dl="${k}" title="Download">⬇</button></div>
    <div class="t" title="${esc(title)}">${esc(title)}</div><div class="s${q ? ' q' : ''}">${q ? '✓ Queued · ' : ''}${esc(sub)}</div></div>`;
}
function trackTable(tracks, { thumbs = false, albumArtist = '', highlight = null, numbers = true, owned = null } = {}) {
  const multi = tracks.some((t) => (t.volumeNumber || 1) > 1);
  const rows = tracks.map((t, i) => {
    const k = keep('track', t);
    const na = t.streamReady === false || t.allowStreaming === false;
    const a = artistOf(t);
    const no = numbers ? (multi ? `${t.volumeNumber || 1}-${t.trackNumber}` : (t.trackNumber || i + 1)) : i + 1;
    return `<tr class="r${isQueued('track', t) ? ' q' : ''}${na ? ' na' : ''}${String(t.id) === String(highlight) ? ' sel' : ''}" data-k="${k}">
      <td class="n">${no}</td>
      <td><div class="cell">${thumbs ? `<img class="th" loading="lazy" src="${img(t.album?.cover, 160)}" alt="">` : ''}<div><span class="tt">${esc(t.title)}${t.version ? ` (${esc(t.version)})` : ''}</span>${E(t)}
        ${a && a !== albumArtist ? `<div class="ta">${esc(a)}</div>` : ''}${na ? '<div class="ta">Not available on Tidal in your region</div>' : ''}${owned && owned.has(String(t.id)) ? '<div class="ta have">✓ In your library</div>' : ''}</div></div></td>
      ${thumbs ? `<td class="ta">${esc(t.album?.title || '')}</td>` : ''}
      <td class="x"><button class="rowdl" data-dl="${k}" title="Download this song">⬇</button></td>
      <td class="d">${dur(t.duration)}</td></tr>`;
  }).join('');
  return `<table class="tracks"><thead><tr><th class="n">#</th><th>Title</th>${thumbs ? '<th>Album</th>' : ''}<th class="x"></th><th class="d">⏱</th></tr></thead><tbody>${rows}</tbody></table>`;
}
function selectedItems(scope = document) {
  return $$('.sel[data-k]', scope).map((el) => REG.get(el.dataset.k)).filter(Boolean);
}
function selButton(id, base = 'Download selected') {
  return `<button class="pill sm hidden" id="${id}" data-seldl>${base}</button>`;
}
function updateSel() {
  const n = selectedItems($('#main')).length;
  $$('[data-seldl]').forEach((b) => { b.classList.toggle('hidden', !n); b.textContent = `⬇ Download ${n} selected`; });
}

let lastClicked = null;
$('#main') && 0;
document.addEventListener('click', (e) => {
  if (!e.target.closest('#menu')) hideMenu();
  const dl = e.target.closest('[data-dl]');
  if (dl) { e.stopPropagation(); const it = REG.get(dl.dataset.dl); return download([it]); }
  const seldl = e.target.closest('[data-seldl]');
  if (seldl) { const items = selectedItems($('#main')); download(items); $$('.sel[data-k]').forEach((x) => x.classList.remove('sel')); return updateSel(); }
  const c = e.target.closest('.card[data-k]');
  if (c) {
    if (e.ctrlKey || e.metaKey || e.shiftKey) { c.classList.toggle('sel'); return updateSel(); }
    const [t, d] = REG.get(c.dataset.k) || [];
    return openItem(t, d);
  }
  const r = e.target.closest('tr.r[data-k], .li[data-k]');
  if (r) {
    const all = $$(`${r.tagName === 'TR' ? 'tr.r' : '.li'}[data-k]`, r.parentElement);
    if (e.shiftKey && lastClicked && all.includes(lastClicked)) {
      const [a, b] = [all.indexOf(lastClicked), all.indexOf(r)].sort((x, y) => x - y);
      all.slice(a, b + 1).forEach((x) => x.classList.add('sel'));
    } else if (e.ctrlKey || e.metaKey) r.classList.toggle('sel');
    else { all.forEach((x) => x !== r && x.classList.remove('sel')); r.classList.toggle('sel'); }
    lastClicked = r; updateSel();
    if (r.closest('#gaps-artists')) gapsShowMissing();
  }
});
document.addEventListener('dblclick', (e) => {
  const r = e.target.closest('tr.r[data-k]');
  if (!r) return;
  const [t, d] = REG.get(r.dataset.k) || [];
  if (t === 'track') download([[t, d]]); else openItem(t, d);
});
document.addEventListener('contextmenu', (e) => {
  const el = e.target.closest('[data-k]');
  if (!el || el.closest('#gaps-artists')) return;
  e.preventDefault();
  const items = el.classList.contains('sel') ? selectedItems($('#main')) : [REG.get(el.dataset.k)];
  showMenu(e.clientX, e.clientY, items);
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { $$('.sel[data-k]').forEach((x) => x.classList.remove('sel')); updateSel(); hideMenu(); }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') { e.preventDefault(); $('#q').focus(); $('#q').select(); }
});

function openItem(type, data) {
  if (!data) return;
  const enc = encodeURIComponent;
  if (type === 'artist') go(`#/artist/${data.id}?n=${enc(data.name || '')}`);
  else if (type === 'album') go(`#/album/${data.id}?n=${enc(data.title || '')}&a=${enc(artistOf(data))}`);
  else if (type === 'track' && data.album?.id) go(`#/album/${data.album.id}?t=${data.id}&n=${enc(data.album.title || '')}&a=${enc(artistOf(data))}`);
}
function showMenu(x, y, items) {
  const [t, d] = items[0] || [];
  if (!t) return;
  const m = $('#menu');
  const link = isDz(d) ? `https://www.deezer.com/${t}/${String(d.id).slice(3)}` : `https://tidal.com/browse/${t}/${d.id}`;
  const opts = [[`⬇  Download${items.length > 1 ? ` ${items.length} items` : ''}`, () => download(items)]];
  if (items.length === 1) {
    if (t === 'album') opts.push(['Open album', () => openItem('album', d)]);
    if (t === 'track' && d.album?.id) opts.push(['Go to album', () => openItem('track', d)]);
    if (t !== 'artist' && d.artist?.id) opts.push(['Go to artist', () => go(`#/artist/${d.artist.id}`)]);
    if (t === 'artist') opts.push(['Go to artist', () => openItem('artist', d)]);
    const site = isDz(d) ? 'Deezer' : 'Tidal';
    opts.push(null, [`Open on ${site}.com`, () => window.open(link, '_blank', 'noopener')],
      [`Copy ${site} link`, () => navigator.clipboard?.writeText(link).then(() => status('Link copied.'))]);
  }
  m.innerHTML = opts.map((o, i) => (o ? `<button data-i="${i}">${esc(o[0])}</button>` : '<hr>')).join('');
  $$('button', m).forEach((b) => { b.onclick = () => { hideMenu(); opts[+b.dataset.i][1](); }; });
  m.classList.remove('hidden');
  m.style.left = `${Math.min(x, innerWidth - 220)}px`; m.style.top = `${Math.min(y, innerHeight - m.offsetHeight - 10)}px`;
}
const hideMenu = () => $('#menu').classList.add('hidden');

// ------------------------------------------------------------------ search
let searchTimer = null, searchSeq = 0;
$('#q').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    const q = $('#q').value.trim();
    const h = `#/search?q=${encodeURIComponent(q)}`;
    if (location.hash.startsWith('#/search')) { history.replaceState(null, '', h); route(); } else go(h);
  }, 450);
});
$('#q').addEventListener('keydown', (e) => { if (e.key === 'Enter') { clearTimeout(searchTimer); go(`#/search?q=${encodeURIComponent($('#q').value.trim())}`); } });

async function pageSearch(q) {
  if ($('#q').value.trim() !== q && document.activeElement !== $('#q')) $('#q').value = q;
  if (!q) return main(`<div class="page"><div class="empty"><div class="big">Find something to download</div>
    Search for an artist, album or song above. Click a cover to open it, hover and press ⬇ to download it,
    or Ctrl/Shift-click several and right-click.</div></div>`);
  const seq = ++searchSeq;
  status(`Searching Tidal for “${q}”…`);
  let r;
  const src = S.st.settings.search_source || 'auto';
  try { r = await api(`/api/search?q=${encodeURIComponent(q)}&source=${src}`); } catch (e) { return fail(e); }
  if (seq !== searchSeq) return;
  const { artists, albums, tracks } = r;
  if (!artists.length && !albums.length && !tracks.length) return main(`<div class="page"><div class="empty"><div class="big">No results for “${esc(q)}”</div>Check the spelling or try fewer words.</div></div>`);
  const norm = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  let tk, top;
  if (artists.length && (norm(artists[0].name) === norm(q) || !albums.length)) [tk, top] = ['artist', artists[0]];
  else if (albums.length) [tk, top] = ['album', albums[0]];
  else [tk, top] = ['track', tracks[0]];
  const topImg = tk === 'artist' ? img(top.picture) : tk === 'album' ? img(top.cover) : img(top.album?.cover);
  const k = keep(tk, top);
  const srcBar = `<div class="toolbar" style="margin:6px 0 0"><span class="muted small">Search</span><div class="chips" id="srcchips">${[['auto', 'Auto'], ['tidal', 'Tidal'], ['deezer', 'Deezer']].map(([v, l]) => `<button class="chip${src === v ? ' on' : ''}" data-src="${v}">${l}</button>`).join('')}</div>
    <span class="dim small">${r.source === 'deezer' ? 'Showing results from Deezer' : 'Showing results from Tidal'}</span></div>
    ${r.note ? `<div class="note">ⓘ ${esc(r.note)}</div>` : ''}`;
  main(`<div class="page">${srcBar}
    <div class="top-row">
      <div><h2>Top result</h2><div class="topres" data-k="${k}" onclick="openItem(...REG.get('${k}'))">
        <img class="${tk === 'artist' ? 'round' : ''}" src="${topImg}" alt="">
        <div class="name">${esc(tk === 'artist' ? top.name : top.title)}</div>
        <div class="row">${tk !== 'artist' ? `<span class="muted">${esc(artistOf(top))}</span>` : ''}<span class="tag">${tk === 'track' ? 'Song' : tk[0].toUpperCase() + tk.slice(1)}</span></div>
        <button class="dl" data-dl="${k}" title="Download">⬇</button></div></div>
      <div>${tracks.length ? `<div class="row" style="justify-content:space-between"><h2>Songs</h2>${selButton('sel-songs')}</div>${trackTable(tracks.slice(0, 5), { thumbs: true, numbers: false })}` : ''}</div>
    </div>
    ${artists.length ? `<h2>Artists</h2><div class="grid">${artists.map((a) => card('artist', a, a.name, 'Artist', img(a.picture), true)).join('')}</div>` : ''}
    ${albums.length ? `<h2>Albums</h2><div class="grid">${albums.map((a) => card('album', a, a.title, `${yearOf(a)} • ${artistOf(a)}`, img(a.cover))).join('')}</div>` : ''}
    ${tracks.length > 5 ? `<div class="row" style="justify-content:space-between"><h2>More songs</h2>${selButton('sel-more')}</div>${trackTable(tracks.slice(5), { thumbs: true, numbers: false })}` : ''}
  </div>`);
  $$('#srcchips .chip').forEach((c) => (c.onclick = async () => { await saveSetting('search_source', c.dataset.src); route(); }));
  status(`${artists.length} artists, ${albums.length} albums, ${tracks.length} songs for “${q}”${r.source === 'deezer' ? ' (Deezer)' : ''}.`);
}

// ------------------------------------------------------------------ artist & album pages
// While Tidal is rate-limiting, open the same artist/album from Deezer instead of waiting.
const normName = (s) => String(s || '').toLowerCase().normalize('NFKD').replace(/\(.*?\)|\[.*?\]/g, '').replace(/[^a-z0-9]/g, '');
async function deezerInstead(kind, params) {
  const n = params?.get('n'), a = params?.get('a') || '';
  if (!n) return null;
  const r = await api(`/api/search?q=${encodeURIComponent(kind === 'artist' ? n : `${a} ${n}`)}&source=deezer`);
  const list = kind === 'artist' ? r.artists : r.albums;
  const hit = list.find((x) => normName(kind === 'artist' ? x.name : x.title) === normName(n) && (kind === 'artist' || !a || normName(artistOf(x)).startsWith(normName(a).slice(0, 6))))
    || list.find((x) => normName(kind === 'artist' ? x.name : x.title) === normName(n));
  return hit ? hit.id : null;
}
async function rateLimited(kind, e, params) {
  if (e.status !== 429) return false;
  const dz = await deezerInstead(kind, params).catch(() => null);
  if (!dz) { fail(new Error(`${e.message} Couldn't find this ${kind} on Deezer either — try again in a moment.`)); return true; }
  toast(`Tidal is rate-limiting — showing this ${kind} from Deezer. Anything you queue downloads when Tidal is ready.`, 'skipped');
  history.replaceState(null, '', `#/${kind}/${dz}`);
  route();
  return true;
}

async function pageArtist(id, params) {
  let a = S.cache.artist[id];
  if (!a) { loading(); try { a = S.cache.artist[id] = await api(`/api/artist/${id}`); } catch (e) { if (await rateLimited('artist', e, params)) return; return fail(e); } }
  const seen = new Set();
  const rel = (a.albums || []).filter((x) => !seen.has(x.id) && seen.add(x.id)).sort((x, y) => (y.releaseDate || '').localeCompare(x.releaseDate || ''));
  const nAlb = rel.filter((x) => (x.type || 'ALBUM').toUpperCase() === 'ALBUM').length;
  const k = keep('artist', a);
  let flt = 'All', owned = null;  // owned: Set of release ids already in your library (null = unknown)
  const render = () => {
    const missingOnly = S.missingOnly && owned;
    const byType = rel.filter((x) => { const t = (x.type || 'ALBUM').toUpperCase(); return flt === 'All' || (flt === 'Albums' ? t === 'ALBUM' : t !== 'ALBUM'); });
    const list = missingOnly ? byType.filter((x) => !owned.has(String(x.id))) : byType;
    $('#disco').innerHTML = list.map((x) => {
      const typ = `${yearOf(x)} • ${(x.type || 'Album')[0] + (x.type || 'album').slice(1).toLowerCase()}`;
      let html = card('album', x, x.title, typ, img(x.cover));
      if (owned && owned.has(String(x.id)) && !isQueued('album', x)) html = html.replace('<div class="s">', '<div class="s have">✓ In your library · ');
      return html;
    }).join('') || `<div class="muted">${missingOnly ? `You have all ${byType.length} — nothing missing ✓` : 'Nothing here.'}</div>`;
    $$('#chips .chip[data-f]').forEach((c) => c.classList.toggle('on', c.dataset.f === flt));
    $('#miss').classList.toggle('on', !!S.missingOnly);
    $('#libcount').textContent = owned ? (owned.size || byType.some((x) => owned.has(String(x.id))) ? `${byType.filter((x) => !owned.has(String(x.id))).length} of ${byType.length} not in your library` : "You don't have anything by this artist yet.") : '';
    updateSel();
  };
  const loadOwned = async () => {
    if (!S.st.library.kind) return false;
    if (owned) return true;
    $('#libcount').textContent = 'Checking your library…';
    try {
      const r = await api('/api/owned', { method: 'POST', body: { artist: a.name, albums: rel.map((x) => ({ id: x.id, title: x.title, artist: x.artist, artists: x.artists })) } });
      if (!r.available) return false;
      owned = new Set(r.owned);
      return true;
    } catch (e) { $('#libcount').textContent = e.message; return false; }
  };
  main(`<div class="hero" style="--tint:#4a4a4a"><img class="round" src="${img(a.picture, 480)}" alt="">
      <div><div class="kind">Artist${srcBadge(a)}</div><div class="title${(a.name || '').length > 24 ? ' long' : ''}">${esc(a.name)}</div>
      <div class="meta">${nAlb} albums • ${rel.length - nAlb} EPs &amp; singles</div></div></div>
    <div class="actions"><button class="pill primary" ${rel.length ? '' : 'disabled'} onclick="confirm('Download all ${rel.length} releases by ' + ${JSON.stringify(JSON.stringify(a.name))} + '?') && download([REG.get('${k}')])">⬇ Download everything</button>
      ${selButton('sel-alb')}<span class="dim small">Tip: Ctrl/Shift-click covers to pick several</span></div>
    <div class="page"><div id="top-wrap"><div class="row" style="margin:18px 0 8px"><h2 style="margin:0">Popular</h2><span class="grow"></span><span id="top-act"></span></div>
      <div id="popular"><div class="muted small">Finding their most popular songs…</div></div></div>
      <div class="row" style="margin:18px 0 14px"><h2 style="margin:0">Discography</h2>
      <div class="chips" id="chips">${['All', 'Albums', 'EPs & Singles'].map((c) => `<button class="chip" data-f="${esc(c)}">${esc(c)}</button>`).join('')}
        <button class="chip miss" id="miss" title="Show only releases that aren't in your library (remasters and deluxe editions count as owned)"><svg viewBox="0 0 24 24" width="13" height="13" style="vertical-align:-2px;margin-right:5px"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2.6"/><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor"/></svg>Not in my library</button></div>
      <span class="small muted" id="libcount"></span></div>
      <div class="grid" id="disco"></div>
      <div id="similar-wrap"><h2>Similar artists</h2><div class="grid" id="similar"><div class="muted small">Finding similar artists…</div></div></div></div>`);
  $$('#chips .chip[data-f]').forEach((c) => (c.onclick = () => { flt = c.dataset.f; render(); }));
  $('#miss').onclick = async () => {
    if (!S.st.library.kind) { status('Connect your library first (Settings → Your library).', 'warn'); return go('#/settings'); }
    S.missingOnly = !S.missingOnly;
    if (S.missingOnly && !(await loadOwned())) S.missingOnly = false;
    render();
  };
  render();
  if (S.st.library.kind && !isDz(a)) loadOwned().then((okk) => okk && render());
  loadTop(a);
  loadSimilar(a);
}

async function loadTop(a) {
  const el = $('#popular');
  if (!el) return;
  let r;
  try { r = await api(`/api/artist/${a.id}/top?n=${encodeURIComponent(a.name || '')}`); } catch { $('#top-wrap')?.remove(); return; }
  if (!$('#popular')) return;
  const tracks = r.tracks || [];
  if (!tracks.length) { $('#top-wrap').remove(); return; }
  const owned = new Set(r.owned || []);
  let more = false;
  const draw = () => {
    const shown = more ? tracks : tracks.slice(0, 5);
    el.innerHTML = trackTable(shown, { thumbs: true, albumArtist: a.name, numbers: false, owned })
      + (tracks.length > 5 ? `<button class="ghost small b" id="top-more" style="margin-top:6px">${more ? 'Show less' : 'See more'}</button>` : '');
    if ($('#top-more')) $('#top-more').onclick = () => { more = !more; draw(); };
    markQueued();
  };
  const notOwned = tracks.filter((t) => !owned.has(String(t.id)));
  $('#top-act').innerHTML = `${r.source === 'deezer' ? '<span class="src" title="From Deezer — matched to Tidal when they download">Deezer</span> ' : ''}<button class="pill sm" id="top-dl">⬇ Download top ${tracks.length}${owned.size ? ` (${notOwned.length} not in your library)` : ''}</button>`;
  $('#top-dl').onclick = () => download((owned.size ? notOwned : tracks).map((t) => ['track', t]));
  draw();
}

async function loadSimilar(a) {
  const el = $('#similar');
  if (!el) return;
  try {
    const r = await api(`/api/artist/${encodeURIComponent(a.id)}/similar?n=${encodeURIComponent(a.name || '')}`);
    if (!$('#similar')) return;  // navigated away
    if (!r.artists.length) { $('#similar-wrap').classList.add('hidden'); return; }
    $('#similar').innerHTML = r.artists.slice(0, 12).map((x) => {
      let html = card('artist', x, x.name, x.in_library ? '✓ In your library' : 'Artist', img(x.picture), true);
      if (x.in_library) html = html.replace('<div class="s">', '<div class="s have">');
      return html;
    }).join('');
  } catch { $('#similar-wrap')?.classList.add('hidden'); }
}

async function pageAlbum(id, highlight, params) {
  let a = S.cache.album[id];
  if (!a) { loading(); try { a = S.cache.album[id] = await api(`/api/album/${id}`); } catch (e) { if (await rateLimited('album', e, params)) return; return fail(e); } }
  const tracks = a.tracks || [];
  const bad = tracks.filter((t) => t.streamReady === false || t.allowStreaming === false).length;
  const k = keep('album', a);
  const typ = (a.type || 'ALBUM').toUpperCase() === 'EP' ? 'EP' : (a.type || 'Album')[0] + (a.type || 'album').slice(1).toLowerCase();
  main(`<div class="hero" style="--tint:#3d3d3d"><img src="${img(a.cover, 640)}" alt="">
      <div><div class="kind">${esc(typ)}${srcBadge(a)}</div><div class="title${(a.title || '').length > 26 ? ' long' : ''}">${esc(a.title)}</div>
      <div class="meta"><a href="#/artist/${a.artist?.id || ''}?n=${encodeURIComponent(a.artist?.name || '')}">${esc(artistOf(a))}</a> • ${yearOf(a)} • ${a.numberOfTracks || tracks.length} songs, ${longDur(a.duration)}${bad ? ` • <span class="warn">${bad} unavailable in your region</span>` : ''}</div></div></div>
    <div class="actions"><button class="pill primary" onclick="download([REG.get('${k}')])">⬇ Download album</button>${selButton('sel-trk')}
      <span class="dim small">Double-click a song (or hover ⬇) to download just that one</span>
      <span class="grow"></span>${isDz(a) ? `<span class="dim small">Found on Deezer — matched to Tidal by barcode when it downloads</span>`
        : `<a class="pill sm" href="https://tidal.com/browse/album/${a.id}" target="_blank" rel="noopener">Open on Tidal.com</a>`}</div>
    <div class="page">${trackTable(tracks, { albumArtist: artistOf(a), highlight })}</div>`);
  if (highlight) setTimeout(() => $('tr.sel')?.scrollIntoView({ block: 'center' }), 50);
  updateSel();
}

// ------------------------------------------------------------------ For you
async function pageForYou() {
  const st = S.st.settings, lib = S.st.library;
  main(`<div class="page"><h1>Albums you might like</h1>
    <div class="sub">${st.use_plays !== false && lib.kind === 'plex' ? 'Based on the songs and artists you play most on Plex, and what\'s popular' : 'Based on the artists in your library and what\'s popular'}${lib.kind && lib.kind !== 'plex' ? ' — connect your Plex server to use what you actually listen to' : ''}. Your library is only read, never changed.</div>
    <div class="box"><div class="row"><b>Library:</b> <span>${esc(lib.text)}</span><a class="pill sm" href="#/settings" onclick="setTimeout(()=>scrollToId('library'),50)">Change</a>
      <span class="grow"></span><button class="pill primary" id="sbtn" onclick="runSuggest()">✦ Find suggestions</button></div>
      <div class="row" style="margin-top:12px"><span class="small muted">Most popular</span>
        <input type="range" id="sbal" min="0" max="100" step="5" value="${st.balance ?? 50}" style="width:240px;accent-color:var(--accent)">
        <span class="small muted">Closest to what I listen to</span><span class="dim small" id="sbalv"></span></div>
      <details style="margin-top:10px"><summary class="muted small" style="cursor:pointer">Options</summary><div class="form" id="sopts">
        <label>Starting artists</label><div class="row"><input type="number" data-s="seeds" min="5" max="200" value="${st.seeds ?? 30}"> your top artists, checking up to <input type="number" data-s="similar" min="10" max="300" value="${st.similar ?? 60}"> similar artists</div>
        <label>Include</label><div><label class="check"><input type="checkbox" data-s="inc_eps" ${st.inc_eps ? 'checked' : ''}> EPs &amp; singles</label>
          <label class="check"><input type="checkbox" data-s="inc_own" ${st.inc_own ? 'checked' : ''}> Missing albums by artists I already have</label>
          <label class="check"><input type="checkbox" data-s="use_plays" ${st.use_plays !== false ? 'checked' : ''}> Use what I actually play — my most-played songs and artists (Plex server only)</label></div>
        <label>New &amp; Hot</label><div class="row">Released in the last <input type="number" data-s="new_days" min="7" max="730" value="${st.new_days ?? 90}"> days
          <label class="check"><input type="checkbox" data-s="new_singles" ${st.new_singles !== false ? 'checked' : ''}> include new singles &amp; EPs</label></div></div></details>
      <div class="progress"><div id="sprog"></div></div><div id="sstat" class="small muted"></div></div>
    <div class="toolbar"><div class="chips" id="sview">${['For you', 'New & Hot'].map((c) => `<button class="chip">${c}</button>`).join('')}</div>
      <span class="dim">|</span><div class="chips" id="sorder">${['Best for me', 'Most popular'].map((c) => `<button class="chip">${c}</button>`).join('')}</div>
      <input id="sfilter" placeholder="Filter…" value="${esc(S.sfilter)}" style="width:200px">
      <label class="check"><input type="checkbox" id="shide" ${S.shide ? 'checked' : ''}> Hide ones I've queued</label>
      <span class="grow"></span>${selButton('sel-sugg')}</div>
    <div id="sfacets"></div>
    <div id="slist"></div></div>`);
  $$('#sopts [data-s]').forEach((el) => (el.onchange = () => saveSetting(el.dataset.s, el.type === 'checkbox' ? el.checked : +el.value)));
  const balTxt = (v) => (v <= 20 ? 'mostly popular' : v >= 80 ? 'mostly my listening' : 'a mix of both');
  $('#sbalv').textContent = `(${balTxt(+(st.balance ?? 50))} — applies next time you find suggestions)`;
  $('#sbal').oninput = (e) => ($('#sbalv').textContent = `(${balTxt(+e.target.value)} — applies next time you find suggestions)`);
  $('#sbal').onchange = (e) => saveSetting('balance', +e.target.value);
  $$('#sview .chip').forEach((c) => (c.onclick = () => { S.sview = c.textContent; renderSuggest(); }));
  $$('#sorder .chip').forEach((c) => (c.onclick = () => { S.sorder = c.textContent; renderSuggest(); }));
  $('#sfilter').oninput = (e) => { S.sfilter = e.target.value; renderSuggest(); };
  $('#shide').onchange = (e) => { S.shide = e.target.checked; renderSuggest(); };
  if (S.suggest.running) { $('#sbtn').disabled = true; $('#sbtn').textContent = 'Working…'; }
  else if (S.suggest.at > 1) $('#sstat').textContent = `Last updated ${ago(S.suggest.at)}${S.st.settings.auto_discover !== false ? ' — refreshes itself every few days' : ''}.`;
  renderSuggest();
  // always re-checked against your library right now (albums you've added since drop out)
  try {
    const fresh = await api('/api/suggest');
    S.suggest = { ...fresh, running: fresh.running || S.suggest.running };
    renderSuggest();
  } catch { /* keep what we have */ }
}
function renderSuggest() {
  const el = $('#slist');
  if (!el) return;
  $$('#sview .chip').forEach((c) => { c.classList.toggle('on', c.textContent === S.sview); const n = (c.textContent === 'For you' ? S.suggest.for_you : S.suggest.new_hot).length; c.dataset.n = n; });
  $$('#sorder .chip').forEach((c) => c.classList.toggle('on', c.textContent === S.sorder));
  const hot = S.sview === 'New & Hot';
  let data = (hot ? S.suggest.new_hot : S.suggest.for_you).map((s, i) => ({ ...s, rank: i + 1 }));
  renderFacets(data, hot);
  if (!data.length) { el.innerHTML = `<div class="empty">${S.suggest.running ? 'Looking for music you might like… this usually takes 1–3 minutes.' : 'No suggestions yet — click ✦ Find suggestions.'}</div>`; return; }
  if (S.sgenre) data = data.filter((s) => (s.genre || 'Other') === S.sgenre);
  if (S.sdecade && !hot) data = data.filter((s) => decadeOf(s.album) === S.sdecade);
  if (!data.length) { el.innerHTML = '<div class="empty">Nothing matches those filters. <a href="javascript:void 0" onclick="S.sgenre=S.sdecade=\'\';store(\'sgenre\',\'\');store(\'sdecade\',\'\');renderSuggest()" style="text-decoration:underline">Show everything</a></div>'; return; }
  if (S.sorder === 'Most popular') data.sort((a, b) => b.popularity - a.popularity);
  const f = S.sfilter.trim().toLowerCase();
  if (f) data = data.filter((s) => `${s.album.title} ${artistOf(s.album)} ${s.because.join(' ')}`.toLowerCase().includes(f));
  if (S.shide) data = data.filter((s) => !isQueued('album', s.album));
  const recent = new Date(Date.now() - 14 * 864e5).toISOString().slice(0, 10);
  el.innerHTML = `<table class="tracks"><thead><tr><th class="n">#</th><th>Album</th><th>${hot ? 'Released' : 'Year'}</th><th>Type</th><th>Match</th><th>Popularity</th><th>Why</th><th class="x"></th></tr></thead><tbody>${
    data.slice(0, 400).map((s) => {
      const a = s.album, k = keep('album', a), d = (a.releaseDate || '').slice(0, 10);
      return `<tr class="r${isQueued('album', a) ? ' q' : ''}" data-k="${k}"><td class="n">${s.rank}</td>
        <td><div class="cell"><img class="th" loading="lazy" src="${img(a.cover, 160)}" alt=""><div><span class="tt">${hot && d >= recent ? '🆕 ' : ''}${esc(a.title)}</span>${E(a)}<div class="ta">${esc(artistOf(a))}</div></div></div></td>
        <td class="ta">${hot ? d : yearOf(a)}</td><td class="ta">${esc((a.type || 'Album').toLowerCase())}${s.genre ? `<div class="dim tiny">${esc(s.genre)}</div>` : ''}</td><td class="ta">${s.match}%</td><td class="ta">${s.popularity}</td>
        <td class="ta">${esc(whyText(s.because))}</td>
        <td class="x"><button class="rowdl" data-dl="${k}" title="Download">⬇</button></td></tr>`;
    }).join('')}</tbody></table>`;
  updateSel();
}
function renderFacets(data, hot) {
  const el = $('#sfacets');
  if (!el) return;
  if (!data.length) { el.innerHTML = ''; return; }
  const count = (f) => data.reduce((m, s) => { const k = f(s); if (k) m[k] = (m[k] || 0) + 1; return m; }, {});
  const genres = Object.entries(count((s) => s.genre || (s.genre === undefined ? '' : 'Other'))).sort((a, b) => (a[0] === 'Other') - (b[0] === 'Other') || b[1] - a[1]);
  const decades = hot ? [] : Object.entries(count((s) => decadeOf(s.album))).sort((a, b) => b[0].localeCompare(a[0]));
  if (S.sgenre && !genres.some(([g]) => g === S.sgenre)) S.sgenre = '';
  if (S.sdecade && !decades.some(([d]) => d === S.sdecade)) S.sdecade = '';
  const chip = (kind, val, label, n, on) => `<button class="chip${on ? ' on' : ''}" data-f="${kind}" data-v="${esc(val)}">${esc(label)}${n ? ` <span class="dim">${n}</span>` : ''}</button>`;
  const waiting = !genres.length && data.some((s) => s.genre === undefined);
  el.innerHTML = `<div class="facets">
    <div class="chips"><span class="cap">Genre</span>${genres.length ? chip('g', '', 'All', 0, !S.sgenre) + genres.map(([g, n]) => chip('g', g, g, n, S.sgenre === g)).join('') : `<span class="dim small">${waiting ? 'Looking up genres…' : 'No genre info yet'}</span>`}</div>
    ${decades.length > 1 ? `<div class="chips"><span class="cap">Decade</span>${chip('d', '', 'Any time', 0, !S.sdecade)}${decades.map(([d, n]) => chip('d', d, d, n, S.sdecade === d)).join('')}</div>` : ''}</div>`;
  $$('[data-f]', el).forEach((b) => (b.onclick = () => {
    if (b.dataset.f === 'g') { S.sgenre = b.dataset.v; store('sgenre', S.sgenre); } else { S.sdecade = b.dataset.v; store('sdecade', S.sdecade); }
    renderSuggest();
  }));
}
function whyText(because) {
  const songs = because.filter((b) => b.startsWith('♪ ')).map((b) => `“${b.slice(2)}”`);
  const arts = because.filter((b) => !b.startsWith('♪ '));
  const parts = [];
  if (songs.length) parts.push(`you play ${songs.slice(0, 2).join(', ')}${songs.length > 2 ? '…' : ''}`);
  if (arts.length) parts.push(arts.slice(0, 2).join(', ') + (arts.length > 2 ? '…' : ''));
  return parts.join(' · ');
}
async function runSuggest() {
  try {
    await api('/api/suggest', { method: 'POST' });
    S.suggest.running = true;
    if ($('#sbtn')) { $('#sbtn').disabled = true; $('#sbtn').textContent = 'Working…'; }
    renderSuggest();
  } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ Fill the gaps
const gapOpts = () => ({ eps: !!S.st.settings.gaps_eps, live: S.st.settings.gaps_live !== false, comp: S.st.settings.gaps_comp !== false });
function gapVisible(res) {
  const o = gapOpts();
  return (res?.missing || []).filter((r) => {
    const t = r.title || '', typ = (r.type || 'ALBUM').toUpperCase();
    if (!o.eps && (typ === 'EP' || typ === 'SINGLE')) return false;
    if (o.live && LIVE.test(t)) return false;
    if (o.comp && (COMP.test(t) || typ === 'COMPILATION')) return false;
    return true;
  });
}
async function pageGaps() {
  const st = S.st.settings;
  main(`<div class="page"><h1>Fill the gaps</h1><div class="sub">Albums by artists you already have that aren't in your library yet, albums you only have part of, and albums you have twice. Your library is only read, never changed.</div>
    <div class="box"><div class="row"><b>Library:</b> <span>${esc(S.st.library.text)}</span><a class="pill sm" href="#/settings" onclick="setTimeout(()=>scrollToId('library'),50)">Change</a></div>
      <div class="row" style="margin-top:12px"><button class="pill primary sm" id="gtop">⌕ Check all my artists</button>
        <button class="pill sm" id="gsel">Check selected artists</button><button class="pill sm hidden" id="gstop">■ Stop</button>
        <span class="grow"></span>
        <label class="check"><input type="checkbox" data-g="gaps_eps" ${st.gaps_eps ? 'checked' : ''}> EPs &amp; singles</label>
        <label class="check"><input type="checkbox" data-g="gaps_live" ${st.gaps_live !== false ? 'checked' : ''}> Hide live albums</label>
        <label class="check"><input type="checkbox" data-g="gaps_comp" ${st.gaps_comp !== false ? 'checked' : ''}> Hide hits / compilations</label></div>
      <div class="row" style="margin-top:8px"><label class="check small"><input type="checkbox" id="gauto" ${st.auto_discover !== false ? 'checked' : ''}> Keep this up to date automatically — re-checks once a day in the background, so results are ready when you open this page</label></div>
      <div class="progress"><div id="gprog"></div></div><div class="row"><span id="gstat" class="small muted"></span><span class="grow"></span><span id="gwhen" class="tiny dim"></span></div></div>
    <div class="toolbar"><div class="chips" id="gtabs">${[['missing', 'Missing albums'], ['partial', 'Incomplete albums'], ['dups', 'Duplicates']].map(([v, t]) => `<button class="chip" data-v="${v}">${t}</button>`).join('')}</div><span class="grow"></span><input id="gfilter" placeholder="Filter artists / albums…" style="width:220px" value="${esc(S.gaps.filter)}"></div>
    <div id="gview-partial" class="hidden"></div><div id="gview-dups" class="hidden"></div>
    <div class="split" id="gview-missing"><div><div class="row" style="justify-content:space-between;margin-bottom:8px"><b>Your artists</b></div>
        <div class="list" id="gaps-artists"></div></div>
      <div><div class="row" style="justify-content:space-between;margin-bottom:8px"><b id="gright">Missing albums</b>
        <div class="row">${selButton('sel-gaps')}<button class="pill sm" id="gall">⬇ Download everything missing</button></div></div>
        <div class="list" id="gaps-missing"><div class="empty" style="padding:30px">Pick one or more artists on the left.</div></div></div></div></div>`);
  $('#gtop').onclick = () => gapsScan({ top: 0 });
  $('#gauto').onchange = (e) => saveSetting('auto_discover', e.target.checked);
  $('#gsel').onclick = () => { const a = [...S.gaps.sel]; if (!a.length) return status('Select artists on the left first (Ctrl/Shift-click).', 'warn'); gapsScan({ artists: a }); };
  $('#gstop').onclick = () => api('/api/gaps/stop', { method: 'POST' });
  $('#gall').onclick = gapsDownloadAll;
  $('#gfilter').oninput = (e) => { S.gaps.filter = e.target.value; gapsRenderArtists(); if (S.gaps.view !== 'missing') gapsView(); };
  $$('[data-g]').forEach((el) => (el.onchange = async () => { await saveSetting(el.dataset.g, el.checked); gapsRenderArtists(); gapsShowMissing(); }));
  $$('#gtabs .chip').forEach((c) => (c.onclick = () => { S.gaps.view = c.dataset.v; store('gview', c.dataset.v); gapsView(); }));
  gapsButtons(); gapsView();
  if (S.gaps.running) $('#gstat').textContent = S.gaps.lastText || (S.gaps.bg ? 'Checking your artists in the background…' : 'Checking your artists…');
  if (!S.gaps.artists.length && S.st.library.kind) {
    if (!S.gaps.running) $('#gstat').textContent = 'Reading your library…';
    try {
      const r = await api('/api/gaps/load', { method: 'POST' }); S.gaps.artists = r.artists;
      const n = Object.keys(S.gaps.results).length;
      if (!S.gaps.running) $('#gstat').textContent = n ? `Your library: ${r.artists.length} artists — ${n} checked.` : `Your library: ${r.artists.length} artists. Press “Check all my artists” — it takes a few minutes the first time, and seconds after that.`;
    }
    catch (e) { $('#gstat').innerHTML = `<span class="err">${esc(e.message)}</span>`; }
  } else if (!S.st.library.kind) $('#gstat').innerHTML = 'Connect your library in <a href="#/settings" style="text-decoration:underline">Settings</a> first.';
  gapsRenderArtists(); gapsShowMissing();
}
function gapsView() {
  const v = S.gaps.view;
  $$('#gtabs .chip').forEach((c) => c.classList.toggle('on', c.dataset.v === v));
  ['missing', 'partial', 'dups'].forEach((x) => $(`#gview-${x}`)?.classList.toggle('hidden', x !== v));
  if (v === 'partial') gapsRenderPartial();
  if (v === 'dups') gapsRenderDups();
}
const allPartials = () => Object.values(S.gaps.results).filter((r) => r.status === 'ok').flatMap((r) => r.partial || []);
function gapsRenderPartial() {
  const el = $('#gview-partial');
  if (!el) return;
  const f = S.gaps.filter.trim().toLowerCase();
  const rows = allPartials().filter((p) => !f || `${p.lib_artist} ${p.title}`.toLowerCase().includes(f));
  const checked = Object.keys(S.gaps.results).length;
  if (!rows.length) {
    el.innerHTML = `<div class="empty">${checked ? `None of the ${checked} artists checked so far have incomplete albums ✓<br><span class="small">Check more artists with the button above.</span>`
      : 'Press “Check my top … artists” above. Each of your albums is compared with the closest edition on Tidal (or Deezer), and the ones where you\'re missing songs show up here.'}</div>`;
    return;
  }
  const songs = rows.reduce((n, p) => n + (p.total - p.have), 0);
  el.innerHTML = `<div class="row" style="justify-content:space-between;margin-bottom:10px"><span class="muted small">${rows.length} album${rows.length > 1 ? 's' : ''} you only partly have — ${songs} songs missing. Only the missing songs download, into the album's existing folder when TideRip can find it.</span>
      <button class="pill sm" id="gpall">⬇ Get all ${songs} missing songs</button></div>
    <table class="tracks"><thead><tr><th>Album</th><th>You have</th><th>Year</th><th class="x"></th></tr></thead><tbody>${rows.map((p) => {
    const k = keep('partial', p), a = p.album || {}, q = isQueued('album', a), pct = Math.round(100 * p.have / p.total);
    return `<tr class="r${q ? ' q' : ''}"><td><div class="cell"><img class="th" loading="lazy" src="${img(a.cover, 160)}" alt=""><div><span class="tt">${esc(p.title)}</span>${srcBadge(a)}<div class="ta">${esc(p.lib_artist)}</div></div></div></td>
      <td><div class="small">${p.have} of ${p.total} songs</div><div class="mini" style="width:140px;margin-top:4px"><div style="width:${pct}%"></div></div></td>
      <td class="ta">${esc(p.year || yearOf(a))}</td>
      <td style="text-align:right;white-space:nowrap">${q ? '<span class="small ok">✓ Queued</span>' : `<button class="pill sm" data-cp="${k}">⬇ Get ${p.total - p.have} missing</button>`}
        <button class="ghost small" title="Open on ${isDz(a) ? 'Deezer data' : 'Tidal'}" data-open="${keep('album', a)}">›</button></td></tr>`;
  }).join('')}</tbody></table>`;
  $$('[data-cp]', el).forEach((b) => (b.onclick = () => completeAlbum(REG.get(b.dataset.cp)[1], b)));
  $$('[data-open]', el).forEach((b) => (b.onclick = () => openItem(...REG.get(b.dataset.open))));
  $('#gpall').onclick = async () => {
    const todo = rows.filter((p) => !isQueued('album', p.album));
    if (!todo.length) return status('They are all queued already.', 'warn');
    if (!confirm(`Download the ${todo.reduce((n, p) => n + p.total - p.have, 0)} missing songs from ${todo.length} albums?`)) return;
    for (const p of todo) await completeAlbum(p, null, true);
    toast(`⬇ Queued the missing songs from ${todo.length} albums`, 'done', () => go('#/downloads'));
    gapsRenderPartial();
  };
}
async function completeAlbum(p, btn, quiet = false) {
  if (!S.st?.logged_in) { toast('Sign in to Tidal first', 'skipped'); return startLogin(); }
  if (btn) { btn.disabled = true; btn.textContent = 'Checking your copy…'; }
  try {
    const r = await api('/api/complete', { method: 'POST', body: { artist: p.lib_artist, title: p.title, key: p.key, album: p.album } });
    S.queued.add(qkey('album', p.album));
    if (!quiet) toast(r.added ? `⬇ Getting the songs missing from “${p.title}”${r.into ? ' — into its existing folder' : ''}` : 'That album is already in the queue.', r.added ? 'done' : 'skipped', () => go('#/downloads'));
  } catch (e) { fail(e); }
  if (!quiet) gapsRenderPartial();
}
async function gapsRenderDups(fresh = false) {
  const el = $('#gview-dups');
  if (!el) return;
  if (!S.st.library.kind) { el.innerHTML = '<div class="empty">Connect your library in Settings first.</div>'; return; }
  if (!S.gaps.dups || fresh) {
    el.innerHTML = '<div class="empty">Looking through your library for albums you have more than once…</div>';
    try { S.gaps.dups = await api(`/api/duplicates${fresh ? '?fresh=1' : ''}`); } catch (e) { el.innerHTML = `<div class="empty err">${esc(e.message)}</div>`; return; }
    if (S.gaps.view !== 'dups') return;
  }
  const d = S.gaps.dups, f = S.gaps.filter.trim().toLowerCase();
  const groups = d.groups.filter((g) => !f || `${g.artist} ${g.title}`.toLowerCase().includes(f));
  const head = `<div class="row" style="justify-content:space-between;margin-bottom:10px"><span class="muted small">${d.groups.length
    ? `${d.groups.length} album${d.groups.length > 1 ? 's are' : ' is'} in your library more than once (${d.extra} extra cop${d.extra > 1 ? 'ies' : 'y'}), out of ${d.albums.toLocaleString()} albums. This is only a report — TideRip never deletes anything; tidy them up in ${d.kind === 'plex' ? 'Plex or ' : ''}your file manager.`
    : `No duplicates in your ${d.albums.toLocaleString()} albums ✓`}</span><button class="pill sm" id="gdre">↻ Re-read library</button></div>`;
  el.innerHTML = head + groups.map((g) => `<div class="box dup"><div class="row"><b>${esc(g.title)}</b><span class="muted">— ${esc(g.artist)}</span>
      <span class="badge ${g.exact ? 'miss' : ''}">${g.exact ? 'identical copies' : 'different editions'}</span></div>
    <table class="tracks" style="margin-top:6px"><thead><tr><th>Filed as</th><th>Songs</th><th>Year</th><th>Format</th><th>Where</th></tr></thead><tbody>${g.copies.map((c) => `<tr>
      <td class="ta">${esc(c.artist)} — ${esc(c.title)}</td><td class="ta">${c.tracks || '?'}</td><td class="ta">${esc(c.year || '')}</td><td class="ta">${esc(c.fmt || '')}</td>
      <td class="ta mono small" style="word-break:break-all">${c.link ? `<a href="${esc(c.link)}" target="_blank" rel="noopener" style="text-decoration:underline">Open in Plex ↗</a> ` : ''}${esc(c.path || '')}</td></tr>`).join('')}</tbody></table></div>`).join('');
  $('#gdre').onclick = () => gapsRenderDups(true);
}
const ago = (t) => { const m = (Date.now() / 1000 - t) / 60; return m < 2 ? 'just now' : m < 90 ? `${Math.round(m)} min ago` : m < 48 * 60 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`; };
function gapsButtons() {
  if (!$('#gtop')) return;
  const fg = S.gaps.running && !S.gaps.bg;
  $('#gtop').disabled = fg; $('#gsel').disabled = fg;
  $('#gstop').classList.toggle('hidden', !S.gaps.running);
  $('#gtop').textContent = S.gaps.artists.length ? `⌕ Check all ${S.gaps.artists.length.toLocaleString()} artists` : '⌕ Check all my artists';
  $('#gwhen').textContent = S.gaps.at ? `Last full check ${ago(S.gaps.at)}` : '';
  const total = Object.values(S.gaps.results).reduce((n, r) => n + (r.status === 'ok' ? gapVisible(r).length : 0), 0);
  $('#gall').textContent = `⬇ Download everything missing${total ? ` (${total})` : ''}`;
}
function gapsRenderArtists() {
  const el = $('#gaps-artists');
  if (!el) return;
  const f = S.gaps.filter.trim().toLowerCase();
  const rows = S.gaps.artists.filter((a) => !f || a.artist.toLowerCase().includes(f));
  if (!rows.length) { el.innerHTML = `<div class="empty" style="padding:30px">${S.gaps.artists.length ? 'No match.' : 'Your artists will appear here.'}</div>`; return; }
  el.innerHTML = rows.map((a) => {
    const r = S.gaps.results[a.artist];
    let b = '<span class="badge">not checked</span>';
    if (r) b = r.status !== 'ok' ? `<span class="badge">${r.status.includes('not found') ? 'not found' : 'error'}</span>`
      : (gapVisible(r).length || (r.partial || []).length
        ? [gapVisible(r).length ? `<span class="badge miss">${gapVisible(r).length} missing</span>` : '', (r.partial || []).length ? `<span class="badge part" title="Albums you only partly have">${r.partial.length} partial</span>` : ''].join('')
        : '<span class="badge ok">✓ complete</span>');
    const k = keep('gapartist', a.artist);
    return `<div class="li${S.gaps.sel.has(a.artist) ? ' sel' : ''}" data-k="${k}" data-artist="${esc(a.artist)}"><span class="nm">${esc(a.artist)}</span><span class="dim small">${a.owned}</span>${b}</div>`;
  }).join('');
}
function gapsShowMissing() {
  const el = $('#gaps-missing');
  if (!el) return;
  S.gaps.sel = new Set($$('#gaps-artists .li.sel').map((x) => x.dataset.artist));
  const all = !S.gaps.sel.size;
  const f = S.gaps.filter.trim().toLowerCase();
  const names = all ? S.gaps.artists.map((a) => a.artist).filter((n) => S.gaps.results[n] && (!f || n.toLowerCase().includes(f))) : [...S.gaps.sel];
  let rows = names.flatMap((n) => gapVisible(S.gaps.results[n]).map((r) => ({ ...r, _artist: n })));
  if (all) rows = rows.sort((a, b) => (b.popularity || 0) - (a.popularity || 0));
  const shown = rows.slice(0, 500);
  $('#gright').textContent = `${all ? 'Everything missing from your library' : `Missing from your library — ${names.length === 1 ? names[0] : `${names.length} artists`}`}${rows.length ? ` (${rows.length.toLocaleString()}${rows.length > shown.length ? ', most popular 500 shown' : ''})` : ''}`;
  if (!rows.length) { el.innerHTML = `<div class="empty" style="padding:30px">${all ? (Object.keys(S.gaps.results).length ? 'Nothing missing so far ✓' : 'Nothing checked yet — press “Check all my artists”.') : names.some((n) => !S.gaps.results[n]) ? 'Not checked yet — press “Check selected artists”.' : 'Nothing missing — you have them all ✓'}</div>`; return; }
  rows = shown;
  el.innerHTML = `<table class="tracks"><thead><tr><th>Album</th><th>Year</th><th>Type</th><th>Songs</th><th>Pop.</th><th class="x"></th></tr></thead><tbody>${rows.map((r) => {
    const k = keep('album', r);
    return `<tr class="r${isQueued('album', r) ? ' q' : ''}" data-k="${k}"><td><div class="cell"><img class="th" loading="lazy" src="${img(r.cover, 160)}" alt=""><div><span class="tt">${esc(r.title)}</span>${E(r)}${srcBadge(r)}<div class="ta">${esc(artistOf(r) || r._artist)}</div></div></div></td>
      <td class="ta">${yearOf(r)}</td><td class="ta">${esc((r.type || 'album').toLowerCase())}</td><td class="ta">${r.numberOfTracks || ''}</td><td class="ta">${r.popularity ?? ''}</td>
      <td class="x"><button class="rowdl" data-dl="${k}" title="Download">⬇</button></td></tr>`;
  }).join('')}</tbody></table>`;
  updateSel();
}
async function gapsScan(body) {
  const o = gapOpts();
  try {
    const r = await api('/api/gaps/scan', { method: 'POST', body: { ...body, eps: o.eps, hide_live: o.live, hide_comp: o.comp } });
    S.gaps.running = true; S.gaps.bg = false; gapsButtons();
    $('#gstat').textContent = `Checking ${r.count.toLocaleString()} artists… (Tidal and Deezer share the work; artists checked in the last few days are instant)`;
  } catch (e) { fail(e); }
}
let gapsTimer = null;
function gapsRefreshSoon() {  // results stream in fast: redraw at most a few times a second
  if (gapsTimer) return;
  gapsTimer = setTimeout(() => {
    gapsTimer = null;
    if (!$('#gaps-artists')) return;
    gapsRenderArtists(); gapsShowMissing(); gapsButtons();
    if (S.gaps.view === 'partial') gapsRenderPartial();
  }, 400);
}
function gapsDownloadAll() {
  const albums = Object.values(S.gaps.results).filter((r) => r.status === 'ok').flatMap(gapVisible).filter((a) => !isQueued('album', a));
  if (!albums.length) return status('Nothing missing to download (or it is all queued already).', 'warn');
  const songs = albums.reduce((n, a) => n + (+a.numberOfTracks || 0), 0);
  if (confirm(`Download ${albums.length} missing albums (${songs} songs)?\n\nThis can be a lot of music.`)) download(albums.map((a) => ['album', a]));
}

// ------------------------------------------------------------------ Downloads
function jobHTML(j) {
  const open = S.openJobs.has(j.id) || (j.status === 'Downloading…' && !S.openJobs.has('closed:' + j.id));
  let lastAlbum = null;
  const tracks = j.tracks.map((t) => {
    const head = j.type === 'artist' && t.album_title && t.album !== lastAlbum ? `<div class="album-h">💿 ${esc(t.album_title)}</div>` : '';
    lastAlbum = t.album;
    return `${head}<div class="trk"><span class="no">${esc(t.no)}</span><span class="nm" title="${esc(t.title)}">${esc(t.title)}</span>
      <div class="mini"><div style="width:${Math.round((t.frac || 0) * 100)}%"></div></div><span class="sp tiny muted">${t.speed ? (t.speed / 1e6).toFixed(1) + ' MB/s' : ''}</span>
      <span class="small t-${t.tag}">${esc(t.text)}</span></div>`;
  }).join('');
  const sub = j.status === 'Downloading…' && j.total ? `Downloading… ${j.good}/${j.total} songs done` : j.text;
  return `<div class="job${open ? ' open' : ''}" id="job-${j.id}"><div class="jh" onclick="toggleJob('${j.id}')">
      <span class="caret">${j.tracks.length ? '▶' : ''}</span><img class="${j.round ? 'round' : ''}" src="${img(j.cover, 160)}" alt="">
      <div style="min-width:0"><div class="lbl">${esc(j.label)}</div><div class="st t-${j.tag}">${esc(sub)}</div></div>
      <div class="jp"><div class="mini"><div style="width:${Math.round(j.frac * 100)}%"></div></div><div class="tiny muted" style="margin-top:4px">${Math.round(j.frac * 100)}%${j.speed ? ` • ${(j.speed / 1e6).toFixed(1)} MB/s` : ''}</div></div>
      <div style="text-align:right">${j.status === 'Queued' ? `<button class="ghost" onclick="event.stopPropagation(); removeJob('${j.id}')">✕ Remove</button>` : `<span class="tiny muted">${esc(j.type)}</span>`}</div></div>
    <div class="tl">${tracks}</div></div>`;
}
function toggleJob(id) {
  const el = $(`#job-${id}`);
  if (!el) return;
  const open = !el.classList.contains('open');
  el.classList.toggle('open', open);
  if (open) { S.openJobs.add(id); S.openJobs.delete('closed:' + id); } else { S.openJobs.delete(id); S.openJobs.add('closed:' + id); }
}
function pageDownloads() {
  const jobs = Object.values(S.jobs).sort((a, b) => a.added - b.added);
  main(`<div class="page"><h1>Downloads</h1><div class="sub">Each item downloads in its own background process, with automatic retries. Click an item to see every song.</div>
    <div class="toolbar"><button class="pill sm" id="pausebtn" onclick="togglePause()"></button><button class="pill sm" onclick="stopCurrent()">■ Stop current download</button><button class="pill sm" onclick="clearFinished()">Clear finished</button>
      <span id="paused-note" class="small warn"></span></div>
    <div id="jobs">${jobs.map(jobHTML).join('') || '<div class="empty">Nothing queued yet. Find something on the Search, For you or Fill the gaps pages and press ⬇.</div>'}</div>
    <details style="margin-top:20px"><summary class="muted small" style="cursor:pointer">Details (log)</summary><div id="log">${S.log.map((l) => esc(l.line)).join('\n')}</div></details></div>`);  pauseUI();
}
function renderJob(j) {
  const el = $(`#job-${j.id}`);
  if (el) el.outerHTML = jobHTML(j);
  else if ($('#jobs')) { if (!$('#jobs .job')) $('#jobs').innerHTML = ''; $('#jobs').insertAdjacentHTML('beforeend', jobHTML(j)); }
}
function pauseUI() {
  const p = !!S.st?.paused;
  const b = $('#pausebtn');
  if (b) { b.textContent = p ? '▶ Resume downloads' : '❚❚ Pause all downloads'; b.classList.toggle('primary', p); }
  if ($('#paused-note')) $('#paused-note').textContent = p ? 'Paused — nothing will download until you resume (this is remembered if the container restarts).' : '';
  const nb = $('#now-pause');
  if (nb) { nb.textContent = p ? '▶' : '❚❚'; nb.title = p ? 'Resume downloads' : 'Pause all downloads (the current one goes back to the front of the queue)'; nb.classList.toggle('on', p); }
}
async function togglePause() {
  const want = !S.st.paused;
  try {
    await api('/api/queue/pause', { method: 'POST', body: { paused: want } });
    S.st.paused = want; pauseUI(); updateNow();
    toast(want ? '❚❚ Downloads paused — finished songs are kept' : '▶ Downloads resumed', want ? 'skipped' : 'done');
  } catch (e) { fail(e); }
}
async function removeJob(id) { try { await api('/api/jobs/remove', { method: 'POST', body: { ids: [id] } }); } catch (e) { fail(e); } }
async function clearFinished() { try { await api('/api/jobs/clear', { method: 'POST' }); } catch (e) { fail(e); } }
async function stopCurrent() {
  const j = S.jobs[S.current];
  if (!j) return status('Nothing is downloading right now.');
  if (confirm(`Stop downloading “${j.label}”?\nSongs that already finished are kept.`)) api('/api/jobs/stop', { method: 'POST' }).catch(fail);
}
function updateNow() {
  const j = S.jobs[S.current];
  const waiting = Object.values(S.jobs).filter((x) => x.status === 'Queued').length;
  const active = Object.values(S.jobs).filter((x) => ['Queued', 'Downloading…'].includes(x.status)).length;
  $('#nav-count').textContent = active || '';
  pauseUI();
  if (!j) {
    $('#now-title').textContent = S.st?.paused && waiting ? 'Downloads paused' : 'Nothing downloading';
    $('#now-sub').textContent = waiting ? `${waiting} waiting in the queue${S.st?.paused ? ' — press ▶ to resume' : ''}` : 'Pick an album and press ⬇';
    $('#now-state').textContent = ''; $('#now-left').textContent = ''; $('#now-right').textContent = '';
    $('#now-bar').style.width = '0'; $('#now-img').src = BLANK; return;
  }
  const act = j.tracks.filter((t) => ['downloading', 'saving'].includes(t.state) || String(t.state).startsWith('retry'));
  $('#now-title').textContent = j.label;
  $('#now-sub').textContent = act.length ? act[0].title + (act.length > 1 ? `  (+${act.length - 1} more)` : '') : (j.total ? 'Finishing up…' : 'Getting ready…');
  $('#now-state').textContent = j.speed ? `Downloading • ${(j.speed / 1e6).toFixed(1)} MB/s` : 'Downloading';
  $('#now-left').textContent = j.total ? `${j.good}/${j.total} songs` : '';
  $('#now-right').textContent = `${Math.round(j.frac * 100)}%${waiting ? ` • ${waiting} queued` : ''}`;
  $('#now-bar').style.width = `${Math.round(j.frac * 100)}%`;
  const src = img(j.cover, 160);
  if ($('#now-img').getAttribute('src') !== src) $('#now-img').src = src;
  $('#now-img').style.borderRadius = j.round ? '50%' : '4px';
}

// ------------------------------------------------------------------ Health
const HICON = { ok: '✓', warn: '!', bad: '✕', off: '–' };
async function pageHealth() {
  main(`<div class="page"><h1>Health</h1><div class="sub">Everything TideRip depends on, checked right now.</div>
    <div class="toolbar"><button class="pill primary sm" id="hre">↻ Check again</button><span id="hat" class="small muted"></span></div>
    <div id="hlist"><div class="empty">Checking Tidal, the VPN, Deezer, your library and the disks…</div></div></div>`);
  $('#hre').onclick = () => loadHealth(true);
  if (S.health) renderHealth();
  await loadHealth(true);
}
async function loadHealth(deep) {
  if ($('#hre')) { $('#hre').disabled = true; $('#hre').textContent = 'Checking…'; }
  try { S.health = await api(`/api/health?deep=${deep ? 1 : 0}`); } catch (e) { if ($('#hlist')) $('#hlist').innerHTML = `<div class="empty err">${esc(e.message)}</div>`; }
  if ($('#hre')) { $('#hre').disabled = false; $('#hre').textContent = '↻ Check again'; }
  healthDot(); renderHealth();
}
function healthDot() {
  const w = S.health?.worst ?? 1, el = $('#nav-health');
  if (el) { el.className = `hdot h-${['off', 'ok', 'warn', 'bad'][w]}`; el.title = ['', 'All good', 'Something needs a look', 'Something is broken'][w]; }
}
function renderHealth() {
  const el = $('#hlist');
  if (!el || !S.health) return;
  const h = S.health;
  $('#hat').textContent = `Checked ${new Date(h.at * 1000).toLocaleTimeString()} · TideRip ${h.version}`;
  el.innerHTML = `<div class="hgrid">${h.checks.map((c) => `<div class="hcard h-${c.state}"><div class="hic">${HICON[c.state]}</div>
      <div><div class="b">${esc(c.name)}</div><div class="small">${esc(c.text)}</div>${c.hint ? `<div class="tiny muted" style="margin-top:4px">${esc(c.hint)}</div>` : ''}</div></div>`).join('')}</div>
    <h2 style="margin-top:26px">Recent problems</h2>${h.errors.length
    ? `<div id="log" style="max-height:340px">${h.errors.map((e) => `${new Date(e.t * 1000).toLocaleString()}  ${esc(e.line)}`).join('\n')}</div>`
    : '<div class="muted small">No errors or warnings since TideRip started ✓</div>'}`;
}

// ------------------------------------------------------------------ Settings
async function saveSetting(k, v) {
  try { await api('/api/settings', { method: 'POST', body: { [k]: v } }); S.st.settings[k] = v; sidebar(); } catch (e) { fail(e); }
}
function pageSettings() {
  const st = S.st, s = st.settings, n = st.naming;
  main(`<div class="page"><h1>Settings</h1><div class="sub">TideRip ${esc(st.version)} <span id="upd"></span></div>
    <div class="box"><h3>Tidal account</h3>
      ${st.logged_in ? '<div class="ok">● Signed in to Tidal</div><div class="row" style="margin-top:10px"><button class="pill sm" onclick="logout()">Sign out</button></div>'
        : '<div class="muted">A paid Tidal subscription is required.</div><div class="row" style="margin-top:10px"><button class="pill primary sm" onclick="startLogin()">Log in to Tidal</button></div>'}
      <div id="login-box"></div></div>
    <div class="box"><h3>Downloads</h3><div class="form">
      <label>Save music to</label><div class="row"><input id="folder" value="${esc(s.folder || st.music_dir)}" style="flex:1"><button class="pill sm" onclick="saveSetting('folder', $('#folder').value).then(()=>toast('Saved'))">Save</button></div>
      <label></label><div class="dim small">A path inside the container. <code>${esc(st.music_dir)}</code> is the music share you mapped in Unraid.</div>
      <label>Audio quality</label><select id="quality">${st.qualities.map((q) => `<option value="${q.value}" ${+s.quality === q.value ? 'selected' : ''}>${esc(q.label)}</option>`).join('')}</select>
      <label>Options</label><div>
        <label class="check"><input type="checkbox" data-s="skip_history" ${s.skip_history !== false ? 'checked' : ''}> Skip songs I've already downloaded</label>
        <label class="check"><input type="checkbox" data-s="find_alternates" ${s.find_alternates !== false ? 'checked' : ''}> If a song isn't available, download another version of it</label>
        <label class="check"><input type="checkbox" data-s="source_subdirs" ${s.source_subdirs ? 'checked' : ''}> Put downloads in a “Tidal” sub-folder</label></div></div></div>
    <div class="box" id="naming"><h3>File &amp; folder names</h3><div class="muted small">Use / in the folder pattern for sub-folders. Click a tag to insert it.</div><div class="form">
      <label>Preset</label><select id="npreset"><option value="">Custom</option>${n.presets.map((p, i) => `<option value="${i}">${esc(p.name)}</option>`).join('')}</select>
      <label>Folder pattern</label><div><input id="nfolder" value="${esc(n.folder)}" style="width:100%"><div style="margin-top:6px">${n.folder_keys.map((k) => `<button class="tagbtn" data-ins="nfolder" data-tag="{${k}}">${k}</button>`).join('')}</div></div>
      <label>File name pattern</label><div><input id="ntrack" value="${esc(n.track)}" style="width:100%"><div style="margin-top:6px">${n.track_keys.map((k) => `<button class="tagbtn" data-ins="ntrack" data-tag="${k === 'tracknumber' ? '{tracknumber:02}' : `{${k}}`}">${k}</button>`).join('')}</div></div>
      <label>Options</label><div><label class="check"><input type="checkbox" id="nmain" ${s.main_artist_only !== false ? 'checked' : ''}> Main artist only — e.g. “Childish Gambino”, not “Ni'jah, Childish Gambino, KIRBY” (folder names and the album-artist tag)</label>
        <label class="check"><input type="checkbox" id="ndisc" ${n.disc ? 'checked' : ''}> Multi-disc albums in “Disc 1”, “Disc 2” folders</label>
        <label class="check"><input type="checkbox" id="nsingles" ${n.singles ? 'checked' : ''}> Give single songs their own album folder</label>
        <label class="check"><input type="checkbox" id="nascii" ${n.ascii ? 'checked' : ''}> Plain English letters only</label></div>
      <label>Preview</label><div class="mono" id="nprev"></div>
      <label></label><div><button class="pill primary sm" id="nsave">Save naming</button></div></div></div>
    <div class="box" id="library"><h3>Your library</h3><div class="muted small">Used by For you and Fill the gaps. Currently: <b>${esc(st.library.text)}</b></div>
      <h4 style="margin:18px 0 0">Plex server <span class="dim small">(read-only — TideRip never changes anything on Plex)</span></h4><div class="form">
        <label>Server address</label><input id="purl" value="${esc(s.plex_url || 'http://' + location.hostname + ':32400')}">
        <label>Plex token</label><div class="row"><input id="ptoken" type="password" placeholder="${st.plex_token_set ? '(saved — leave empty to keep)' : 'X-Plex-Token'}" style="flex:1"><button class="pill sm" id="ptest">Test connection</button></div>
        <label></label><div class="dim small">Find it in Plex Web: any album → ⋯ → Get Info → View XML → the <code>X-Plex-Token=…</code> part of the address.</div>
        <label>Music library</label><div class="row"><select id="psec" disabled><option>Test the connection first</option></select><button class="pill primary sm" id="psave" disabled>Use this library</button></div>
        <label></label><div id="pmsg" class="small"></div></div>
      <h4 style="margin:22px 0 8px">…or a Plex library export (.csv)</h4>
      <div class="drop" id="drop">⤓ Drop the export here, or click to choose it<input type="file" id="file" accept=".csv,.tsv,.txt" hidden></div>
      <h4 style="margin:22px 0 0">…or a music folder</h4><div class="form"><label>Folder in the container</label><div class="row"><input id="lfolder" value="${esc(s.library_kind === 'folder' ? s.library_path : st.music_dir)}" style="flex:1"><button class="pill sm" id="lsave">Use this folder</button></div></div></div>
    <div class="box"><h3>Connection &amp; VPN</h3><div class="muted small">Shows the public address Tidal sees. If you run TideRip behind the Mullvad (gluetun) container, this should say “through Mullvad”.</div>
      <div class="row" style="margin-top:10px"><button class="pill sm" id="netbtn">Check VPN</button><span id="netres" class="small"></span></div></div>
    <div class="box"><h3>Updates</h3><div class="muted small">TideRip runs as a Docker container. When a new version is published, Unraid shows “update ready” on the Docker tab — click it and choose <b>apply update</b>. Your settings and sign-in are kept.</div></div></div>`);
  $('#quality').onchange = (e) => saveSetting('quality', +e.target.value);
  $$('.box [data-s]').forEach((el) => (el.onchange = () => saveSetting(el.dataset.s, el.checked)));
  // naming
  let pt = null;
  const prev = () => { clearTimeout(pt); pt = setTimeout(async () => {
    const r = await api('/api/naming/preview', { method: 'POST', body: { folder: $('#nfolder').value, track: $('#ntrack').value } });
    $('#nprev').textContent = r.error ? `✗ ${r.error}` : r.path; $('#nprev').className = `mono ${r.error ? 'err' : 'ok'}`; $('#nsave').disabled = !!r.error;
    const i = n.presets.findIndex((p) => p.folder === $('#nfolder').value && p.track === $('#ntrack').value); $('#npreset').value = i >= 0 ? i : '';
  }, 200); };
  $('#npreset').onchange = (e) => { const p = n.presets[e.target.value]; if (p) { $('#nfolder').value = p.folder; $('#ntrack').value = p.track; prev(); } };
  ['#nfolder', '#ntrack'].forEach((s2) => ($(s2).oninput = prev));
  $$('[data-ins]').forEach((b) => (b.onclick = () => { const inp = $('#' + b.dataset.ins); const p = inp.selectionStart ?? inp.value.length; inp.value = inp.value.slice(0, p) + b.dataset.tag + inp.value.slice(p); inp.focus(); prev(); }));
  $('#nsave').onclick = async () => {
    try { await api('/api/naming', { method: 'POST', body: { folder: $('#nfolder').value, track: $('#ntrack').value, disc: $('#ndisc').checked, singles: $('#nsingles').checked, ascii: $('#nascii').checked } });
      await saveSetting('main_artist_only', $('#nmain').checked);
      Object.assign(S.st.naming, { folder: $('#nfolder').value, track: $('#ntrack').value }); toast('File naming saved'); } catch (e) { fail(e); }
  };
  prev();
  // plex
  let plexInfo = null;
  $('#ptest').onclick = async () => {
    $('#pmsg').textContent = 'Connecting…'; $('#pmsg').className = 'small muted';
    try {
      plexInfo = await api('/api/plex/test', { method: 'POST', body: { url: $('#purl').value, token: $('#ptoken').value } });
      $('#psec').innerHTML = plexInfo.sections.map((x) => `<option value="${esc(x.key)}">${esc(x.title)}</option>`).join('') || '<option>No music libraries</option>';
      $('#psec').disabled = !plexInfo.sections.length; $('#psave').disabled = !plexInfo.sections.length;
      $('#pmsg').textContent = `✓ Connected to “${plexInfo.name}” — ${plexInfo.sections.length} music librar${plexInfo.sections.length === 1 ? 'y' : 'ies'}`; $('#pmsg').className = 'small ok';
    } catch (e) { $('#pmsg').textContent = '✗ ' + e.message; $('#pmsg').className = 'small err'; }
  };
  $('#psave').onclick = async () => {
    const sel = $('#psec');
    try { const r = await api('/api/plex/save', { method: 'POST', body: { url: $('#purl').value, token: $('#ptoken').value, section: sel.value, section_title: sel.options[sel.selectedIndex].text, name: plexInfo?.name || 'Plex' } });
      S.st.library = r.library; S.st.settings.library_kind = 'plex'; S.gaps.artists = []; sidebar(); toast('✓ Using your Plex library'); pageSettings(); } catch (e) { fail(e); }
  };
  if (st.plex_token_set && s.plex_url) $('#ptest').click();
  // export upload
  const drop = $('#drop');
  drop.onclick = () => $('#file').click();
  $('#file').onchange = (e) => e.target.files[0] && uploadLibrary(e.target.files[0]);
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add('over'); };
  drop.ondragleave = () => drop.classList.remove('over');
  drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove('over'); e.dataTransfer.files[0] && uploadLibrary(e.dataTransfer.files[0]); };
  $('#lsave').onclick = async () => {
    try { const r = await api('/api/library/folder', { method: 'POST', body: { path: $('#lfolder').value } }); S.st.library = r.library; S.gaps.artists = []; sidebar(); toast('✓ Using that music folder'); pageSettings(); } catch (e) { fail(e); }
  };
  $('#netbtn').onclick = async () => {
    $('#netres').textContent = 'Checking…'; $('#netres').className = 'small muted';
    try {
      const r = await api('/api/netcheck');
      $('#netres').innerHTML = r.mullvad ? `<span class="ok">✓ Traffic goes through Mullvad</span> — ${esc(r.ip)} (${esc(r.city || '')}, ${esc(r.country || '')}${r.server ? `, ${esc(r.server)}` : ''})`
        : `<span class="warn">⚠ Not using Mullvad</span> — Tidal sees ${esc(r.ip)} (${esc(r.country || '')})`;
    } catch (e) { $('#netres').innerHTML = `<span class="err">✗ ${esc(e.message)}</span>`; }
  };
  checkUpdate();
}
async function uploadLibrary(file) {
  $('#drop').textContent = `Uploading ${file.name}…`;
  try {
    const r = await fetch('/api/library/upload', { method: 'POST', body: file, headers: { 'X-Filename': file.name } });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Upload failed');
    S.st.library = d.library; S.gaps.artists = []; sidebar();
    toast(`✓ Library loaded: ${d.artists} artists, ${d.albums} albums`); pageSettings();
  } catch (e) { fail(e); $('#drop').textContent = '⤓ Drop the export here, or click to choose it'; }
}
async function checkUpdate() {
  const v = S.st.version;
  if (!v || v === 'dev') return;
  try {
    const r = await fetch('https://api.github.com/repos/trev9575/TideRip/commits/main');
    if (!r.ok) return;
    const c = await r.json();
    const latest = (c.sha || '').slice(0, 7);
    $('#upd').innerHTML = latest && !v.startsWith(latest) && !latest.startsWith(v.slice(0, 7))
      ? `• <span class="warn">a newer version is on GitHub (${esc(latest)}) — update from Unraid's Docker tab</span>` : '• <span class="ok">up to date</span>';
  } catch { /* offline or private repo */ }
}

// ------------------------------------------------------------------ Tidal sign-in
async function startLogin() {
  if (!location.hash.startsWith('#/settings')) go('#/settings');
  setTimeout(async () => {
    const box = $('#login-box');
    if (box) box.innerHTML = '<div class="muted" style="margin-top:12px">Getting a sign-in link from Tidal…</div>';
    try { await api('/api/login/start', { method: 'POST' }); } catch (e) { fail(e); }
  }, 60);
}
async function logout() { if (!confirm('Sign out of Tidal?')) return; await api('/api/logout', { method: 'POST' }).catch(fail); await loadState(); pageSettings(); }

// ------------------------------------------------------------------ sidebar, banner
function sidebar() {
  const st = S.st;
  $('#side-lib').textContent = st.library.text;
  $('#side-lib').className = `small ${st.library.kind ? '' : 'muted'}`;
  $('#side-folder').textContent = st.settings.folder || st.music_dir;
  $('#side-quality').innerHTML = st.qualities.map((q) => `<option value="${q.value}" ${+st.settings.quality === q.value ? 'selected' : ''}>${esc(q.label)}</option>`).join('');
  $('#acct').innerHTML = st.logged_in ? '<span class="ok">● Signed in to Tidal</span>' : '<span class="warn">Not signed in</span>';
  $('#login-btn').classList.toggle('hidden', st.logged_in);
  const b = $('#banner');
  b.classList.toggle('hidden', st.logged_in);
  if (!st.logged_in) b.innerHTML = `<b>Welcome to TideRip!</b> <span class="muted">Sign in to Tidal (paid subscription required), then search for something to download.</span>
    <button class="pill primary sm" style="margin-left:12px" onclick="startLogin()">Log in to Tidal</button>`;
}
$('#side-quality').onchange = (e) => saveSetting('quality', +e.target.value);

// ------------------------------------------------------------------ live events
function onEvent(ev) {
  const d = ev.data;
  switch (ev.type) {
    case 'job': {
      S.jobs[d.id] = d;
      const k = `${d.type}:${d.item_id}`;
      if (['Queued', 'Downloading…'].includes(d.status) || d.status.startsWith('Done') || d.status.startsWith('Skipped')) S.queued.add(k); else S.queued.delete(k);
      if (location.hash.startsWith('#/downloads')) renderJob(d);
      updateNow(); break;
    }
    case 'current': S.current = d; updateNow(); break;
    case 'paused': if (S.st) S.st.paused = d; updateNow(); break;
    case 'jobs_removed': d.forEach((id) => { delete S.jobs[id]; $(`#job-${id}`)?.remove(); }); updateNow(); break;
    case 'toast': toast(d.text, d.tag, () => go('#/downloads')); break;
    case 'log': S.log.push(d); if (S.log.length > 600) S.log.shift(); { const l = $('#log'); if (l) { l.textContent += '\n' + d.line; l.scrollTop = l.scrollHeight; } } break;
    case 'login': {
      const box = $('#login-box');
      if (d.stage === 'link') {
        if (box) box.innerHTML = `<div style="margin-top:12px">Open this page, sign in to Tidal and approve TideRip. This updates by itself when you're done (up to 10 minutes).</div>
          <div class="row" style="margin-top:10px"><a class="pill primary sm" href="${esc(d.link)}" target="_blank" rel="noopener">Open Tidal sign-in page</a><span class="mono">${esc(d.link)}</span></div>`;
        window.open(d.link, '_blank', 'noopener');
      } else if (d.stage === 'done') { toast('✓ Signed in to Tidal'); loadState().then(() => location.hash.startsWith('#/settings') && pageSettings()); }
      else if (box) box.innerHTML = `<div class="err" style="margin-top:12px">Sign-in didn't work: ${esc(d.error)}</div>`;
      break;
    }
    case 'suggest_progress': if ($('#sprog')) { $('#sprog').style.width = `${d.pct}%`; $('#sstat').textContent = (d.background ? 'Refreshing in the background: ' : '') + d.text; } if (!d.background) status(d.text); break;
    case 'suggest_done': if (d.quiet) { S.suggest = { ...d, running: false }; if ($('#sbtn')) { $('#sbtn').disabled = false; $('#sbtn').textContent = '✦ Find suggestions again'; } renderSuggest(); break; }
      S.suggest = { ...d, running: false }; toast(`✦ ${d.for_you.length} suggestions and ${d.new_hot.length} new releases ready`, 'done', () => go('#/foryou'));
      if ($('#sbtn')) { $('#sbtn').disabled = false; $('#sbtn').textContent = '✦ Find suggestions again'; } renderSuggest(); break;
    case 'suggest_failed': S.suggest.running = false; fail(new Error(d.error)); if ($('#sbtn')) { $('#sbtn').disabled = false; $('#sbtn').textContent = '✦ Find suggestions'; } renderSuggest(); break;
    case 'gap': S.gaps.results[d.artist] = d; gapsRefreshSoon(); break;
    case 'gaps_started': S.gaps.running = true; S.gaps.bg = d.background; gapsButtons(); break;
    case 'gaps_progress': {
      const t = (d.background ? 'In the background: ' : '') + d.text;
      S.gaps.lastText = t;
      if ($('#gprog')) { $('#gprog').style.width = `${d.pct}%`; $('#gstat').textContent = t; }
      break;
    }
    case 'gaps_done': {
      S.gaps.running = false; S.gaps.bg = false; S.gaps.lastText = ''; if (d.at) S.gaps.at = d.at;
      gapsRefreshSoon(); gapsButtons();
      if (d.background) break;
      const total = Object.values(S.gaps.results).reduce((n, r) => n + (r.status === 'ok' ? gapVisible(r).length : 0), 0);
      const part = allPartials().length;
      if (total || part) toast(`◐ ${total} albums missing${part ? `, ${part} incomplete` : ''}`, 'done', () => go('#/gaps'));
      break;
    }
    default: break;
  }
}
function connectEvents() {
  const es = new EventSource('/api/events');
  let dropped = false;
  es.onmessage = (e) => { try { onEvent(JSON.parse(e.data)); } catch (err) { console.error(err); } };
  es.onerror = () => { dropped = true; status('Reconnecting to the server…', 'warn'); };
  es.onopen = () => { if (dropped) { dropped = false; status('Reconnected.'); loadState(); } };
}

async function loadState() {
  const st = await api('/api/state');
  S.st = st;
  S.jobs = Object.fromEntries(st.jobs.map((j) => [j.id, j]));
  S.current = st.current;
  S.queued = new Set(st.queued.map(([t, i]) => `${t}:${i}`));
  S.suggest = { ...st.suggest };
  S.gaps.results = st.gaps.results || {};
  S.gaps.running = st.gaps.running; S.gaps.bg = st.gaps.background; S.gaps.at = st.gaps.at;
  if (st.gaps.artists?.length) S.gaps.artists = st.gaps.artists.sort((a, b) => b.owned - a.owned || a.artist.localeCompare(b.artist));
  S.log = st.log || [];
  sidebar(); updateNow();
}

(async function start() {
  try { await loadState(); } catch (e) { main(`<div class="page"><div class="empty"><div class="big">Can't reach TideRip</div>${esc(e.message)}</div></div>`); return; }
  connectEvents();
  route();
  const bg = () => api('/api/health?deep=0').then((h) => { S.health = h; healthDot(); }).catch(() => {});
  setTimeout(bg, 4000); setInterval(bg, 10 * 60 * 1000);
})();
