// Staff page of the mock CRM. Plain fetch calls to the same /api the Copilot uses (the page's session cookie
// stands in for a staff login). All text is set with textContent; dir="auto" lets Arabic run right to left.

const $ = (sel) => document.querySelector(sel);
let current = null; // open case id

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) node.setAttribute(k, v);
  }
  for (const c of children.flat()) node.append(c instanceof Node ? c : document.createTextNode(c ?? ''));
  return node;
}

async function api(path, options = {}) {
  const res = await fetch('/api' + path, options);
  const body = res.headers.get('content-type')?.includes('json') ? await res.json() : null;
  if (!res.ok) throw new Error(body?.title ? `${body.title}${body.detail ? ': ' + body.detail : ''}` : res.statusText);
  return body;
}
const postJson = (path, data) =>
  api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

function toast(text) {
  let t = $('#toast');
  if (!t) document.body.append(t = el('div', { id: 'toast' }));
  t.textContent = text; t.classList.add('show');
  clearTimeout(t.timer); t.timer = setTimeout(() => t.classList.remove('show'), 2600);
}
const when = (iso) => new Date(iso).toLocaleString();

// ---- case list ----
async function loadCases() {
  const q = $('#search').value.trim();
  const cases = await api('/cases' + (q ? '?search=' + encodeURIComponent(q) : ''));
  $('#cases').replaceChildren(...cases.map((c) => el('li', {
      class: c.case_id === current ? 'active' : null, onclick: () => openCase(c.case_id) },
    el('div', { class: 'ref' }, c.case_id),
    el('div', { dir: 'auto' }, `${c.holder_name_en} · ${c.holder_name_ar}`),
    el('div', { class: 'muted', dir: 'auto' }, c.institution_name ?? c.institution_id))));
}

// ---- one case ----
async function openCase(id) {
  current = id;
  const [c, replies, samples] = await Promise.all([
    api('/cases/' + encodeURIComponent(id)),
    api('/samples/replies?caseId=' + encodeURIComponent(id)),
    api('/samples/documents?caseId=' + encodeURIComponent(id)),
  ]);
  document.querySelectorAll('#cases li').forEach((li) => li.classList.toggle('active', li.firstChild.textContent === id));
  const inst = c.institution;
  const fact = (label, value) => el('div', {}, el('span', {}, label), el('b', { dir: 'auto' }, String(value ?? '—')));

  $('#case').replaceChildren(...[
    el('h2', {}, `${c.case_id} · ${c.holder_name_en}`),
    el('div', { class: 'muted', dir: 'auto' }, c.holder_name_ar),
    el('div', { class: 'facts', style: 'margin-top:12px' },
      fact('Institution', inst ? `${inst.name_en} (${inst.name_ar})` : c.institution_id),
      fact('Degree', `${c.degree}, ${c.major}`), fact('Graduation', c.graduation_year),
      fact('Certificate no.', c.certificate_number), fact('Opened', c.opened_at), fact('Status', c.status),
      fact('Registrar', inst?.verification_email), fact('Consent form', inst?.requires_consent_form ? 'required' : 'no')),

    el('h3', {}, `Copilot suggestions (${c.suggestions.length})`),
    c.suggestions.length ? c.suggestions.map(suggestionCard)
      : el('p', { class: 'muted' }, 'None yet. The Copilot posts one after it reads a reply or a document.'),

    el('h3', {}, `Emails (${c.emails.length})`),
    c.emails.map((e) => el('div', { class: 'card ' + e.direction },
      el('div', { class: 'meta' }, `${e.direction === 'in' ? '⇠ received' : '⇢ sent'} · ${when(e.at)} · ${e.direction === 'in' ? e.from : e.to}`),
      el('b', { dir: 'auto' }, e.subject), el('pre', { dir: 'auto' }, e.body))),

    el('h3', {}, `Documents (${c.documents.length})`),
    el('div', { class: 'docs' }, c.documents.map((d) => el('a', { href: d.download_url, target: '_blank' },
      d.mime.startsWith('image/') ? el('img', { src: d.download_url, alt: d.file_name, loading: 'lazy' }) : '📄',
      el('div', {}, d.file_name)))),

    el('h3', {}, `Notes (${c.notes.length})`),
    c.notes.map((n) => el('div', { class: 'card' + (n.kind === 'ai_analysis' ? ' ai' : '') },
      el('div', { class: 'meta' }, `${n.author} · ${n.kind} · ${when(n.created_at)}`), el('pre', { dir: 'auto' }, n.body))),

    el('h3', {}, 'Staff actions'),
    el('div', { class: 'grid2' }, emailForm(c, replies), uploadForm(c, samples)),
  ].flat());
}

function suggestionCard(s) {
  const pending = s.status === 'pending';
  const to = el('input', { value: s.draft.to, dir: 'auto' });
  const subject = el('input', { value: s.draft.subject, dir: 'auto' });
  const body = el('textarea', { dir: 'auto' }); body.value = s.draft.body;
  if (!pending) [to, subject, body].forEach((f) => f.setAttribute('readonly', ''));
  const original = () => to.value === s.draft.to && subject.value === s.draft.subject && body.value === s.draft.body;

  async function decide(decision) {
    const edited = decision === 'approve' && !original();
    const payload = { decision: edited ? 'edit' : decision, decided_by: 'staff.demo',
      draft: { to: to.value, subject: subject.value, body: body.value, language: s.draft.language } };
    try {
      const r = await postJson(`/suggestions/${encodeURIComponent(s.suggestion_id)}/decision`, payload);
      toast(`Suggestion ${r.suggestion.status}; sent to the Copilot`);
      openCase(current);
    } catch (e) { toast(e.message); }
  }

  return el('div', { class: 'card suggestion' },
    el('div', { class: 'meta' }, el('span', { class: 'status ' + s.status }, s.status), ` ${s.kind} · rule: ${s.rule || '—'} · ${s.draft.language}`,
      s.decided_by ? ` · by ${s.decided_by} ${when(s.decided_at)}` : ''),
    el('label', {}, 'To'), to, el('label', {}, 'Subject'), subject, el('label', {}, 'Body'), body,
    pending ? el('div', { class: 'actions' },
      el('button', { class: 'primary', onclick: () => decide('approve') }, 'Approve (edits included)'),
      el('button', { class: 'danger', onclick: () => decide('reject') }, 'Reject')) : '');
}

function emailForm(c, replies) {
  const from = el('input', { placeholder: 'from', value: c.institution?.verification_email ?? '' });
  const subject = el('input', { placeholder: 'subject', dir: 'auto', value: `Re: Degree verification request - ${c.holder_name_en} - Ref ${c.case_id}` });
  const body = el('textarea', { placeholder: 'University reply…', dir: 'auto' });
  return el('form', { onsubmit: async (ev) => {
      ev.preventDefault();
      try {
        await postJson(`/cases/${encodeURIComponent(c.case_id)}/emails`, { from: from.value, subject: subject.value, body: body.value });
        toast('Email recorded; email.received sent to the Copilot');
        openCase(c.case_id);
      } catch (e) { toast(e.message); }
    } },
    el('b', {}, 'Record an inbound email'),
    el('div', { class: 'chips' }, replies.map((r) => el('button', { type: 'button', title: r.subject, onclick: () => {
      from.value = r.from; subject.value = r.subject; body.value = r.body; } }, `${r.id} · ${r.label}`))),
    from, subject, body, el('div', { class: 'actions' }, el('button', { class: 'primary' }, 'Record email')));
}

function uploadForm(c, samples) {
  const file = el('input', { type: 'file', accept: 'image/*,application/pdf' });
  async function upload(blob, name) {
    const form = new FormData(); form.append('file', blob, name);
    try {
      await api(`/cases/${encodeURIComponent(c.case_id)}/documents`, { method: 'POST', body: form });
      toast('Uploaded; document.uploaded sent to the Copilot');
      openCase(c.case_id);
    } catch (e) { toast(e.message); }
  }
  return el('form', { onsubmit: (ev) => { ev.preventDefault(); if (file.files[0]) upload(file.files[0], file.files[0].name); } },
    el('b', {}, 'Upload a document'),
    el('div', { class: 'chips' }, samples.map((d) => el('button', { type: 'button', onclick: async () => {
      const blob = await (await fetch(`/api/samples/documents/${d.doc_id}/content`)).blob();
      upload(blob, `${d.doc_id}.jpg`); } }, `${d.doc_id} · ${d.doc_type}`))),
    file, el('div', { class: 'actions' }, el('button', { class: 'primary' }, 'Upload')));
}

let timer;
$('#search').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(loadCases, 200); });
loadCases().then(() => { const first = document.querySelector('#cases li'); if (first) first.click(); });
