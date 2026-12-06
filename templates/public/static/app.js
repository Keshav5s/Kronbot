(() => {
  const $ = (s) => document.querySelector(s);
  const MAX_MB = Number(document.body.dataset.maxMb || 4);

  // ---- anonymous per-browser session (keeps each person's documents separate)
  let sid = null;
  try { sid = localStorage.getItem('kronbot-session'); } catch (e) {}
  if (!sid) {
    const rand = crypto.randomUUID ? crypto.randomUUID() : Date.now() + '-' + Math.random().toString(16).slice(2) + '-0000000000';
    sid = rand.replace(/[^A-Za-z0-9-]/g, '');
    try { localStorage.setItem('kronbot-session', sid); } catch (e) {}
  }

  let docs = [];
  const selected = new Set();
  let busy = false;

  // ---- helpers
  async function api(path, opts = {}) {
    const res = await fetch(path, { ...opts, headers: { 'X-Session': sid, ...(opts.headers || {}) } });
    let data = null;
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) {
      if (res.status === 413) throw new Error(`File is too large. Max ${MAX_MB} MB.`);
      const d = data && data.detail;
      throw new Error(typeof d === 'string' ? d : `Request failed (${res.status})`);
    }
    return data;
  }

  let toastTimer;
  function toast(msg) {
    const t = $('#toast');
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove('show'), 4200);
  }

  const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  function inline(s) {
    s = esc(s);
    s = s.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
         .replace(/(^|[^*])\*(?!\s)(.+?)\*(?!\*)/g, '$1<em>$2</em>')
         .replace(/`([^`]+)`/g, '<code>$1</code>');
    return s.replace(/\[(\d{1,2})\]/g, (m, n) => `<button class="cite" type="button" data-n="${n}" aria-label="Show source ${n}">${n}</button>`);
  }

  function renderMarkdown(text) {
    let html = '', list = null, para = [];
    const flushPara = () => { if (para.length) { html += `<p>${inline(para.join(' '))}</p>`; para = []; } };
    const flushList = () => {
      if (list) { html += `<${list.tag}>${list.items.map((i) => `<li>${inline(i)}</li>`).join('')}</${list.tag}>`; list = null; }
    };
    for (const raw of text.split('\n')) {
      const line = raw.trimEnd();
      let m;
      if (!line.trim()) { flushPara(); flushList(); continue; }
      if ((m = line.match(/^\s*[-*\u2022]\s+(.*)/))) {
        flushPara();
        if (!list || list.tag !== 'ul') { flushList(); list = { tag: 'ul', items: [] }; }
        list.items.push(m[1]); continue;
      }
      if ((m = line.match(/^\s*\d+[.)]\s+(.*)/))) {
        flushPara();
        if (!list || list.tag !== 'ol') { flushList(); list = { tag: 'ol', items: [] }; }
        list.items.push(m[1]); continue;
      }
      if ((m = line.match(/^#{1,4}\s+(.*)/))) { flushPara(); flushList(); html += `<h4>${inline(m[1])}</h4>`; continue; }
      flushList();
      para.push(line.trim());
    }
    flushPara(); flushList();
    return html;
  }

  // ---- thread
  const thread = $('#thread');
  const scrollDown = () => { thread.scrollTop = thread.scrollHeight; };

  function addUser(text) {
    $('#empty')?.remove();
    const el = document.createElement('div');
    el.className = 'msg user';
    const b = document.createElement('div');
    b.className = 'bubble';
    b.textContent = text;
    el.appendChild(b);
    thread.appendChild(el);
    scrollDown();
  }

  function addBot(text, sources = [], isError = false) {
    $('#empty')?.remove();
    const el = document.createElement('div');
    el.className = 'msg bot' + (isError ? ' error' : '');
    const body = document.createElement('div');
    body.className = 'body';
    if (isError) body.textContent = text; else body.innerHTML = renderMarkdown(text);
    el.appendChild(body);
    el._sources = sources;
    thread.appendChild(el);
    scrollDown();
    return el;
  }

  function addPending() {
    const el = document.createElement('div');
    el.className = 'msg bot';
    el.innerHTML = '<div class="pending-dots"><i></i><i></i><i></i><span>Reading your sources</span></div>';
    thread.appendChild(el);
    scrollDown();
    return el;
  }

  thread.addEventListener('click', (e) => {
    const chip = e.target.closest('.cite');
    if (!chip) return;
    const msg = chip.closest('.msg');
    const src = (msg._sources || []).find((s) => String(s.n) === chip.dataset.n);
    if (!src) return;
    $('#p-title').textContent = src.doc + (src.page ? `, page ${src.page}` : '');
    $('#p-body').textContent = src.text;
    $('#passage').showModal();
  });
  $('#p-close').addEventListener('click', () => $('#passage').close());
  $('#passage').addEventListener('click', (e) => { if (e.target.id === 'passage') e.target.close(); });

  // ---- documents
  function renderDocs() {
    const ul = $('#doclist');
    ul.innerHTML = '';
    for (const d of docs) {
      const li = document.createElement('li');
      const label = document.createElement('label');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = selected.has(d.id);
      cb.addEventListener('change', () => { cb.checked ? selected.add(d.id) : selected.delete(d.id); });
      const name = document.createElement('span');
      name.className = 'dname';
      name.textContent = d.name;
      name.title = d.name;
      label.append(cb, name);
      const meta = document.createElement('span');
      meta.className = 'dmeta';
      meta.textContent = `${d.chunks} passages`;
      const del = document.createElement('button');
      del.className = 'del';
      del.type = 'button';
      del.textContent = 'Remove';
      del.setAttribute('aria-label', `Remove ${d.name}`);
      del.addEventListener('click', () => removeDoc(d));
      li.append(label, meta, del);
      ul.appendChild(li);
    }
    $('#count').textContent = docs.length;
    $('#dochint').style.display = docs.length ? '' : 'none';
    $('#q').placeholder = docs.length ? 'Ask about your sources, or untick all to ask anything' : 'Ask anything, or add a document';
  }

  async function loadDocs() {
    try {
      docs = await api('/api/documents');
      docs.forEach((d) => selected.add(d.id));
      renderDocs();
    } catch (e) { toast(e.message); }
  }

  async function removeDoc(d) {
    try {
      await api(`/api/documents/${d.id}`, { method: 'DELETE' });
      docs = docs.filter((x) => x.id !== d.id);
      selected.delete(d.id);
      renderDocs();
    } catch (e) { toast(e.message); }
  }

  async function upload(files) {
    for (const f of files) {
      const li = document.createElement('li');
      li.className = 'pending';
      li.textContent = `Reading ${f.name}...`;
      $('#doclist').appendChild(li);
      try {
        if (f.size > MAX_MB * 1024 * 1024) throw new Error(`File is too large. Max ${MAX_MB} MB.`);
        const fd = new FormData();
        fd.append('file', f);
        const d = await api('/api/upload', { method: 'POST', body: fd });
        docs.push({ id: d.id, name: d.name, chunks: d.chunks });
        selected.add(d.id);
      } catch (e) {
        toast(`${f.name}: ${e.message}`);
      } finally {
        li.remove();
        renderDocs();
      }
    }
  }

  const fileInput = $('#file');
  fileInput.addEventListener('change', () => { upload([...fileInput.files]); fileInput.value = ''; });
  const drop = $('#drop');
  ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add('over'); }));
  ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove('over'); }));
  drop.addEventListener('drop', (e) => upload([...e.dataTransfer.files]));

  // ---- chat
  const q = $('#q');
  const send = $('#send');

  function setBusy(v) { busy = v; send.disabled = v; q.disabled = v; if (!v) q.focus(); }

  async function ask(question) {
    const ids = docs.map((d) => d.id).filter((id) => selected.has(id));

    addUser(question);
    q.value = ''; autosize();
    const pending = addPending();
    setBusy(true);
    try {
      const data = await api('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question, doc_ids: ids }),
      });
      pending.remove();
      addBot(data.answer, data.sources);
    } catch (e) {
      pending.remove();
      addBot(e.message, [], true);
    } finally {
      setBusy(false);
    }
  }

  $('#composer').addEventListener('submit', (e) => {
    e.preventDefault();
    const text = q.value.trim();
    if (text && !busy) ask(text);
  });
  q.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); $('#composer').requestSubmit(); }
  });
  function autosize() { q.style.height = 'auto'; q.style.height = Math.min(q.scrollHeight, 160) + 'px'; }
  q.addEventListener('input', autosize);

  async function loadHistory() {
    try {
      const msgs = await api('/api/history');
      for (const m of msgs) m.role === 'user' ? addUser(m.content) : addBot(m.content, m.sources);
    } catch (e) { toast(e.message); }
  }

  $('#clear').addEventListener('click', async () => {
    if (!confirm('Clear the whole conversation? Your sources stay.')) return;
    try {
      await api('/api/history', { method: 'DELETE' });
      thread.innerHTML = '';
      const empty = document.createElement('div');
      empty.className = 'empty'; empty.id = 'empty';
      empty.innerHTML = '<h1>Ask your documents</h1><p>Ask anything, or add a PDF, Word file or text file to get answers only from your sources, with links to the passage used.</p>';
      thread.appendChild(empty);
    } catch (e) { toast(e.message); }
  });

  // ---- mobile drawer
  $('#open-sources').addEventListener('click', () => $('#sources').classList.add('open'));
  $('#close-sources').addEventListener('click', () => $('#sources').classList.remove('open'));

  // ---- boot
  loadDocs().then(loadHistory);
})();
