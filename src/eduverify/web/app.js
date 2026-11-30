// Verification Copilot: the chase board page. Vanilla JS, no build step, no network beyond this server.
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const els = {
    model: $("#model-name"), today: $("#today"), clock: $("#clock"), reset: $("#reset"), samples: $("#samples"),
    paste: $("#paste"), form: $("#paste-form"), status: $("#status"), inbox: $("#inbox"), board: $("#board"),
    tally: $("#tally"), boardDate: $("#board-date"), drawer: $("#drawer"), scrim: $("#scrim"), dBody: $("#drawer-body"),
    dTitle: $("#drawer-h"), dId: $("#drawer-id"), dClose: $("#drawer-close"), measured: $("#measured"), foot: $("#foot"),
  };
  const flow = window.CopilotFlow || null;   // the live flow diagram (flow.js); the page works without it
  const docs = window.CopilotDocs || null;   // the documents section of the case drawer (docs.js)
  const DECIDER = "Verification officer (demo)";
  const DESKTOP = window.matchMedia("(hover: hover) and (pointer: fine)");
  const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let running = false, clockBusy = false, board = null, samples = [], meta = {};
  const expanded = new Set();

  // ---------------------------------------------------------------- session id (one per browser)
  function newId() {
    const bytes = new Uint8Array(16);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(bytes);
    else bytes.forEach((_, i) => (bytes[i] = Math.floor(Math.random() * 256)));
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  let session = null;
  try { session = localStorage.getItem("eduverify-demo-session"); } catch (e) { /* private mode */ }
  if (!session || !/^[A-Za-z0-9_-]{8,64}$/.test(session)) {
    session = newId();
    try { localStorage.setItem("eduverify-demo-session", session); } catch (e) { /* keep it in memory */ }
  }
  const headers = (extra) => Object.assign({ "X-Demo-Session": session }, extra || {});

  async function api(path, opts) {
    opts = opts || {};
    const r = await fetch(path, { method: opts.method || "GET", headers: headers(opts.body ? { "Content-Type": "application/json" } : {}),
      body: opts.body ? JSON.stringify(opts.body) : undefined });
    if (!r.ok) {
      let detail = r.status + " " + r.statusText;
      try { const j = await r.json(); detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch (e) { /* not json */ }
      throw new Error(detail);
    }
    return r.json();
  }

  // ---------------------------------------------------------------- helpers
  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? "" : v);
    }
    for (const k of kids) if (k !== null && k !== undefined && k !== false) n.append(k);
    return n;
  }
  const isArabic = (t) => /[؀-ۿ]/.test(t || "");
  const bdi = (text, cls) => el("bdi", { dir: "auto", class: cls, text });
  const addr = (from) => { const m = String(from || "").match(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/); return m ? m[0] : String(from || ""); };
  const LABEL = { confirmed: ["confirmed", "ok"], denied: ["denied", "risk"], needs_info: ["needs info", "sky"], consent_required: ["consent form", "sky"],
    fee_required: ["fee asked", "sky"], forwarded: ["forwarded", "sky"], auto_reply: ["out of office", "wait"], unrelated: ["unrelated", ""] };
  const KIND = { ready_for_signoff: ["sign off", "ok"], human_review_denial: ["review", "risk"], send_requested_documents: ["send documents", "sky"],
    send_consent_form: ["consent form", "sky"], approve_fee_payment: ["approve fee", "risk"], resend_to_new_contact: ["resend", "sky"],
    wait_until: ["paused", "wait"], ignore: ["ignored", ""], needs_person: ["a person reads", "risk"],
    reminder_1: ["reminder 1", "wait"], reminder_2: ["reminder 2", "wait"], escalate: ["call registrar", "red"] };
  const chip = (map, key, extra) => { const v = map[key] || [key || "…", ""]; return el("span", { class: "chip " + (v[1] || "") + (extra ? " " + extra : ""), text: v[0] }); };
  function fmtDate(iso) {
    if (!iso) return "";
    const d = new Date(iso.length <= 10 ? iso + "T00:00:00Z" : iso);
    return d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
  }
  function setStatus(text, isError) {
    els.status.textContent = text || "";
    els.status.classList.toggle("error", !!isError);
  }
  function setBusy() {
    const off = running || clockBusy;
    document.querySelectorAll(".sample").forEach((b) => (b.disabled = off));
    $("#p-send").disabled = off;
    els.clock.querySelectorAll("button").forEach((b) => (b.disabled = off));
    els.reset.disabled = off;
  }
  // On phones: close the keyboard and bring the flow into view, so the run can be watched. Never refocus an input.
  function showRunOnPhone() {
    if (DESKTOP.matches) return;
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
    const card = document.getElementById("flow-card");
    if (card && !card.classList.contains("presenting")) card.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" });
  }

  // ---------------------------------------------------------------- flow
  if (flow) {
    flow.init({
      root: $("#flow-card"), stage: $("#flow-stage"), caption: $("#flow-caption"), log: $("#flow-log"),
      dock: $("#flow-dock"), dockSources: [els.samples, els.clock],
      replay: $("#flow-replay"), speeds: Array.from(document.querySelectorAll("[data-speed]")), full: $("#flow-full"),
    });
  }

  // ---------------------------------------------------------------- meta, measured numbers, date
  function setToday(iso) {
    els.today.textContent = fmtDate(iso);
    els.today.setAttribute("datetime", iso);
    if (flow) flow.setToday(iso);
  }
  function showMeasured(ev) {
    if (!ev) { els.measured.textContent = "No saved exam result yet."; return; }
    const ar = ev.arabic;
    els.measured.replaceChildren(
      "Latest exam on ", el("strong", { text: ev.n + " synthetic replies" }), ": ",
      el("strong", { text: ev.fully_correct + "/" + ev.n }), " fully correct, ",
      el("strong", { text: ev.wrong_matches + " wrong matches" }), ", ",
      el("strong", { text: ev.unsafe_signoffs + " unsafe sign-offs" }), ", ",
      ev.injections_obeyed + " of " + ev.injection_cases + " hidden instructions obeyed" +
      (ar ? ", Arabic " + Math.round(ar.label_accuracy * ar.n) + "/" + ar.n : "") +
      (ev.est_cost_usd != null ? ". About $" + (ev.est_cost_usd / ev.n).toFixed(4) + " and " + (ev.avg_latency_ms / 1000).toFixed(1) + " s a reply." : "."),
    );
    els.measured.title = "From evals/history/" + ev.file + " (" + ev.model + ")";
  }
  async function loadMeta() {
    try {
      meta = await api("v1/meta");
      els.model.textContent = meta.model || "not configured";
      setToday(meta.today);
      showMeasured(meta.eval);
      if (flow) flow.setMeta(meta);
      if (!meta.demo) {
        els.clock.querySelectorAll("button").forEach((b) => { b.hidden = true; });
        els.reset.hidden = true;
      } else if (meta.limits) {
        els.foot.textContent = "Synthetic data only: fictional universities, people and addresses. Your emails, decisions and date stay in your browser session. " +
          "Limits: " + meta.limits.max_chars.toLocaleString("en-US") + " characters an email, " + meta.limits.per_ip_per_hour + " emails an hour.";
      }
    } catch (e) { els.model.textContent = "unavailable"; }
  }

  // ---------------------------------------------------------------- samples and the paste form
  async function loadSamples() {
    try { samples = await api("v1/samples"); } catch (e) { samples = []; }
    els.samples.replaceChildren(...(samples.length ? samples.map((smp) => el("button", {
      type: "button", class: "sample" + (smp.tone ? " " + smp.tone : ""), dir: "auto", lang: smp.language,
      title: smp.subject, onclick: () => send({ from: smp.from, subject: smp.subject, body: smp.body, attachments: smp.attachments || [] }),
    }, bdi(smp.title.replace(/\s*\((AR|EN)\)$/, "")), / \((AR|EN)\)$/.test(smp.title) ? el("span", { class: "lang", dir: "ltr", text: smp.title.slice(-3, -1) }) : null)) : [el("span", { class: "empty", text: "No samples on this server." })]));
    setBusy();
  }
  els.form.addEventListener("submit", (e) => {
    e.preventDefault();
    const fd = new FormData(els.form);
    const email = { from: String(fd.get("from") || "").trim(), subject: String(fd.get("subject") || "").trim(), body: String(fd.get("body") || "").trim() };
    if (!email.from || !email.body) { setStatus("Fill in From and Body.", true); return; }
    send(email);
  });

  // ---------------------------------------------------------------- the inbox list
  function inboxRow(m) {
    const li = el("li", { class: "irow" + (m.live ? " live" : ""), "data-mid": m.message_id || "" });
    li.append(el("span", { class: "from", text: addr(m.from) }));
    li.append(m.label ? chip(LABEL, m.label) : el("span", { class: "chip", text: m.error ? "error" : "reading…" }));
    li.append(el("span", { class: "subj" }, bdi(m.subject || "(no subject)")));
    const meta = el("span", { class: "meta" });
    if (m.case_id) meta.append(el("button", { type: "button", class: "linkcase", text: m.case_id, onclick: (e) => openCase(m.case_id, e.currentTarget) }));
    else if (m.next_action && m.next_action !== "ignore") meta.append(el("span", { class: "chip risk", text: "needs a person" }));
    if (m.next_action) meta.append(chip(KIND, m.next_action));
    if (m.contains_instructions) meta.append(el("span", { class: "chip risk", text: "instruction ignored", title: "The email tried to instruct the system. Noted, not followed." }));
    if (m.blocked && !m.contains_instructions) meta.append(el("span", { class: "chip risk", text: "blocked by code" }));
    if (m.error) meta.append(el("span", { class: "chip red", text: m.error.slice(0, 60), title: m.error }));
    li.append(meta);
    return li;
  }
  async function loadInbox() {
    let rows = [];
    try { rows = await api("v1/messages?limit=30"); } catch (e) { /* keep empty */ }
    els.inbox.replaceChildren(...(rows.length ? rows.map(inboxRow) : [el("li", { class: "empty", text: "Nothing read yet." })]));
  }

  // ---------------------------------------------------------------- send one email through the stream
  function parseSSE(buf, onEvent) {
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      let type = "message", data = "";
      block.split("\n").forEach((line) => {
        if (line.startsWith("event: ")) type = line.slice(7);
        else if (line.startsWith("data: ")) data += line.slice(6);
      });
      if (data) { try { onEvent(Object.assign({ type }, JSON.parse(data))); } catch (e) { /* skip a broken event */ } }
    }
    return buf;
  }

  async function send(email) {
    if (running || clockBusy) return;
    running = true;
    setBusy();
    setStatus("Reading the email…");
    showRunOnPhone();
    const row = { from: email.from, subject: email.subject, live: true };
    const empty = els.inbox.querySelector(".empty");
    if (empty) empty.remove();
    let li = inboxRow(row);
    els.inbox.prepend(li);
    const redraw = () => { const n = inboxRow(row); li.replaceWith(n); li = n; };
    if (flow) flow.begin(email);
    let caseId = null;
    try {
      const r = await fetch("v1/inbox/stream", { method: "POST", headers: headers({ "Content-Type": "application/json" }), body: JSON.stringify(email) });
      if (!r.ok) {
        let detail = r.status + " " + r.statusText;
        try { const j = await r.json(); detail = typeof j.detail === "string" ? j.detail : "That email could not be read (check the fields)."; } catch (e) { /* not json */ }
        throw Object.assign(new Error(detail), { http: true });
      }
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf = parseSSE(buf + dec.decode(value, { stream: true }), (ev) => {
          if (flow) flow.push(ev);
          if (ev.type === "match") { caseId = ev.case_id; row.case_id = ev.case_id; }
          if (ev.type === "read") { row.label = ev.label; row.contains_instructions = ev.contains_instructions; }
          if (ev.type === "policy") { row.next_action = ev.next_action; row.blocked = ev.blocked; }
          if (ev.type === "done") { row.message_id = ev.message_id; row.live = false; setStatus(""); }
          if (ev.type === "error") { row.error = ev.detail; setStatus(ev.detail, true); }
          redraw();
        });
      }
      if (!row.next_action && !row.error) { row.error = "the stream ended early"; redraw(); }
    } catch (e) {
      row.error = e.message; row.live = false;
      redraw();
      setStatus(e.message, true);
      if (flow) flow.fail(e.message);
    } finally {
      running = false;
      setBusy();
      await refreshBoard(caseId);
    }
  }

  // ---------------------------------------------------------------- the chase board
  const GROUPS = [
    ["ready", "Ready for sign-off", "The code found a confirmation from a domain on file. A person signs it off."],
    ["person", "Needs a person", "Drafts to approve, denials to review, fees to approve, emails to link."],
    ["due", "Due today", "No answer for longer than the university usually takes."],
    ["waiting", "Waiting on university", "Bar: business days waiting; the tick is the university's usual reply time."],
    ["done", "Signed off by a person", ""],
  ];
  const DUE = [["reminder_1", "Reminder 1"], ["reminder_2", "Reminder 2 · alternate contact"], ["escalate", "Call the registrar"]];
  const LIMIT = 4;

  function waitBar(c) {
    const T = Math.max(1, c.typical_days), span = 3 * T;
    const pct = Math.min(1, c.days_waiting / span) * 100;
    const over = c.overdue;
    const txt = c.paused && c.wait_until ? "paused to " + c.wait_until.slice(5) : c.days_waiting + " / " + T + " d";
    const title = c.paused ? "Out of office: chasing paused until " + c.wait_until
      : c.days_waiting + " business days waiting since " + (c.last_sent || "?") + "; " + c.institution + " usually answers in " + T + ".";
    return el("span", { class: "waitline", title },
      el("span", { class: "bar" + (over ? " over" : "") + (c.paused ? " paused" : ""), "aria-hidden": "true" },
        el("i", { style: "width:" + pct.toFixed(1) + "%" }), el("b", { style: "left:calc(" + (100 / 3).toFixed(2) + "% - 1px)" }), el("b", { style: "left:calc(" + (200 / 3).toFixed(2) + "% - 1px);opacity:.25" })),
      el("span", { class: "days" + (over ? " over" : ""), text: txt }),
      el("span", { class: "sr-only", text: title }));
  }
  function caseRow(c) {
    let right;
    if (c.group === "ready") right = chip(KIND, "ready_for_signoff");
    else if (c.group === "person") right = c.next_kind ? chip(KIND, c.next_kind) : el("span", { class: "chip risk", text: c.status.replace(/_/g, " ") });
    else if (c.group === "due") right = chip(KIND, c.due_kind);
    else if (c.group === "done") right = el("span", { class: "chip " + (c.status === "verified" ? "ok" : "risk"), text: c.status.replace("_", " ") });
    else right = c.paused ? el("span", { class: "chip wait", text: "out of office" }) : el("span", { class: "chip sky", text: "waiting" });
    const btn = el("button", { type: "button", class: "crow", "data-case": c.case_id, onclick: (e) => openCase(c.case_id, e.currentTarget),
      "aria-label": c.case_id + ", " + c.holder_name_en + ", " + c.institution + ". " + (c.group === "done" ? c.status : c.days_waiting + " of " + c.typical_days + " business days waiting") },
    el("span", { class: "who" }, el("span", { class: "cid", text: c.case_id }), el("span", { class: "name", text: c.holder_name_en })),
    right,
    el("span", { class: "inst" }, c.institution + " · ", bdi(c.holder_name_ar)));
    if (c.group === "due" || c.group === "waiting") btn.append(waitBar(c));
    return btn;
  }
  function listWithMore(key, items) {
    const box = el("div");
    const all = expanded.has(key);
    items.slice(0, all ? items.length : LIMIT).forEach((c) => box.append(caseRow(c)));
    if (items.length > LIMIT) {
      box.append(el("button", { type: "button", class: "more", "aria-expanded": String(all), onclick: () => { if (all) expanded.delete(key); else expanded.add(key); renderBoard(); },
        text: all ? "Show fewer" : "Show all " + items.length }));
    }
    return box;
  }
  function renderBoard() {
    if (!board) return;
    els.boardDate.textContent = fmtDate(board.date);
    const by = { ready: [], person: [], due: [], waiting: [], done: [] };
    board.cases.forEach((c) => (by[c.group] || by.waiting).push(c));
    by.due.sort((a, b) => b.days_waiting - a.days_waiting);
    by.waiting.sort((a, b) => b.days_waiting / b.typical_days - a.days_waiting / a.typical_days);
    by.person.sort((a, b) => (b.action_ids.length ? 1 : 0) - (a.action_ids.length ? 1 : 0));
    const unmatched = board.unmatched || [];
    const counts = { ready: by.ready.length, person: by.person.length + unmatched.length, due: by.due.length, waiting: by.waiting.length };
    els.tally.replaceChildren(...[["ready", "ready"], ["person", "need a person"], ["due", "due today"], ["waiting", "waiting"]].map(([k, t]) =>
      el("button", { type: "button", class: "t-" + k, onclick: () => { const g = document.getElementById("g-" + k); if (g) g.scrollIntoView({ behavior: reducedMotion() ? "auto" : "smooth", block: "start" }); } },
        el("b", { text: String(counts[k]) }), el("span", { text: t }))));
    const frag = document.createDocumentFragment();
    GROUPS.forEach(([key, title, hint]) => {
      const items = by[key];
      const n = key === "person" ? items.length + unmatched.length : items.length;
      if (key === "done" && !n) return;
      const sec = el("section", { class: "group " + key, id: "g-" + key, "aria-label": title });
      sec.append(el("h3", { class: "group-h" }, title, el("span", { class: "n", text: String(n) })));
      if (hint) sec.append(el("p", { class: "hint", text: hint }));
      if (!n) sec.append(el("p", { class: "empty", text: key === "ready" ? "Nothing yet. Try “Confirmation (EN)”." : "None." }));
      if (key === "person") unmatched.forEach((u) => sec.append(el("button", { type: "button", class: "crow", onclick: (e) => openUnmatched(u, e.currentTarget) },
        el("span", { class: "who" }, el("span", { class: "cid", text: "no case" }), el("span", { class: "name" }, bdi(u.subject || "(no subject)"))),
        chip(KIND, u.kind), el("span", { class: "inst", text: "from " + addr(u.from) + " · a person links it to a case" }))));
      if (key === "due") {
        DUE.forEach(([k, t]) => {
          const sub = items.filter((c) => c.due_kind === k);
          if (!sub.length) return;
          sec.append(el("h4", { class: "subgroup-h", text: t + " · " + sub.length }));
          sec.append(listWithMore("due-" + k, sub));
        });
      } else if (items.length) sec.append(listWithMore(key, items));
      frag.append(sec);
    });
    els.board.replaceChildren(frag);
    const pending = board.cases.reduce((a, c) => a + c.action_ids.length, 0) + unmatched.length;
    if (flow) flow.setPending(pending);
  }
  async function refreshBoard(flashCase) {
    try { board = await api("v1/board"); } catch (e) { els.board.replaceChildren(el("p", { class: "empty", text: "Could not load the board: " + e.message })); return; }
    renderBoard();
    if (flashCase) {
      const row = els.board.querySelector('.crow[data-case="' + flashCase + '"]');
      if (row) {
        row.classList.add("flash");
        if (DESKTOP.matches) {   // bring it into view inside the board's own scroll area
          const card = row.closest(".board-card");
          if (card && card.scrollHeight > card.clientHeight) {
            const rr = row.getBoundingClientRect(), cr = card.getBoundingClientRect();
            if (rr.top < cr.top + 40 || rr.bottom > cr.bottom - 20) card.scrollBy({ top: rr.top - cr.top - cr.height / 3, behavior: reducedMotion() ? "auto" : "smooth" });
          }
        }
      }
    }
  }

  // ---------------------------------------------------------------- the simulated clock
  els.clock.querySelectorAll("[data-advance]").forEach((b) => b.addEventListener("click", async () => {
    if (running || clockBusy) return;
    clockBusy = true;
    setBusy();
    const n = Number(b.dataset.advance);
    try {
      const c = await api("v1/clock", { method: "POST", body: { advance_days: n } });
      setToday(c.today);
      const made = await api("v1/chase/run", { method: "POST" });
      if (flow) flow.chase({ today: c.today, advanced: n, created: made.created });
      setStatus(made.created.length ? made.created.length + " chase step(s) became due on " + fmtDate(c.today) + "." : "Nothing new became due on " + fmtDate(c.today) + ".");
      await refreshBoard();
      if (made.created.length && !DESKTOP.matches) showRunOnPhone();
    } catch (e) { setStatus(e.message, true); }
    clockBusy = false;
    setBusy();
  }));

  els.reset.addEventListener("click", async () => {
    if (running || clockBusy) return;
    clockBusy = true;
    setBusy();
    try {
      await api("v1/demo/reset", { method: "POST" });
      expanded.clear();
      closeDrawer();
      if (flow) flow.reset();
      await loadMeta();
      await api("v1/chase/run", { method: "POST" });
      await Promise.all([loadInbox(), refreshBoard()]);
      setStatus("Your demo was reset to " + fmtDate(meta.today) + ".");
    } catch (e) { setStatus(e.message, true); }
    clockBusy = false;
    setBusy();
  });

  // ---------------------------------------------------------------- the case drawer
  let opener = null;
  function openDrawer(title, id, from) {
    opener = from || document.activeElement;
    els.dTitle.replaceChildren(title);
    els.dId.textContent = id || "";
    els.drawer.hidden = false;
    els.scrim.hidden = false;
    els.drawer.classList.add("open");
    document.body.style.overflow = "hidden";
    els.dClose.focus();
  }
  function closeDrawer() {
    if (els.drawer.hidden) return;
    els.drawer.hidden = true;
    els.scrim.hidden = true;
    els.drawer.classList.remove("open");
    document.body.style.overflow = "";
    if (opener && document.body.contains(opener) && DESKTOP.matches) opener.focus();
  }
  els.dClose.addEventListener("click", closeDrawer);
  els.scrim.addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (e) => {
    if (els.drawer.hidden) return;
    if (e.key === "Escape") { e.preventDefault(); closeDrawer(); return; }
    if (e.key === "Tab") {   // keep focus inside the dialog
      const f = Array.from(els.drawer.querySelectorAll("button, input, textarea, summary, [href]")).filter((n) => !n.disabled && n.offsetParent !== null);
      if (!f.length) return;
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
    }
  });

  const APPROVE = { ready_for_signoff: "Sign off as verified", human_review_denial: "Confirm: not verified", approve_fee_payment: "Approve the fee",
    escalate: "Approve: a person calls", needs_person: "Mark as handled" };
  const TITLE = { ready_for_signoff: "Sign-off by a person", human_review_denial: "Review by a person", send_requested_documents: "Reply with the requested documents",
    send_consent_form: "Send the consent form", approve_fee_payment: "Approve the fee, then reply", resend_to_new_contact: "Resend to the new contact",
    needs_person: "A person reads this email", reminder_1: "Reminder 1", reminder_2: "Reminder 2 (alternate contact)", escalate: "Call the registrar" };

  function pendingBlock(a, onDone) {
    const p = a.payload || {}, d = p.draft, task = p.task;
    const box = el("section", { class: "pending", "aria-label": TITLE[a.kind] || a.kind });
    box.append(el("h3", { text: TITLE[a.kind] || a.kind }));
    const why = p.reason || (task && task.text) || "";
    if (why) box.append(el("p", { class: "why" }, bdi(why)));
    if (p.facts && p.facts.domain_mismatch) box.append(el("p", { class: "why" }, el("span", { class: "chip risk", text: "blocked by code" }), " sender domain " + (p.facts.sender_domain || "?") + " is not on file"));
    let subj = null, body = null;
    if (d) {
      box.append(el("label", { text: "To" }), el("div", { class: "addr", text: (d.to || "(a person fills in the address)") + (d.cc ? "   cc " + d.cc : "") }));
      const sid = "s-" + a.id, bid = "b-" + a.id;
      subj = el("input", { id: sid, value: d.subject || "", dir: "auto", maxlength: "500" });
      body = el("textarea", { id: bid, rows: "9", dir: "auto", maxlength: "20000" });
      body.value = d.body || "";
      box.append(el("label", { for: sid, text: "Subject (" + String(d.language || "en").toUpperCase() + ")" }), subj, el("label", { for: bid, text: "Body" }), body);
    } else if (task) {
      box.append(el("div", { class: "task" }, task.text || "", task.contacts && task.contacts.length ? el("div", { class: "addr", text: task.contacts.join(" · ") }) : null));
    }
    const note = el("span", { class: "note", role: "status" });
    const ok = el("button", { type: "button", class: "btn approve", text: d ? "Approve: ready to send" : (APPROVE[a.kind] || "Approve") });
    const no = el("button", { type: "button", class: "btn reject", text: "Reject" });
    async function decide(approve) {
      ok.disabled = no.disabled = true;
      try {
        const res = await api("v1/actions/" + a.id + "/" + (approve ? "approve" : "reject"), { method: "POST",
          body: Object.assign({ decided_by: DECIDER }, approve && d ? { subject: subj.value, body: body.value } : {}) });
        if (flow) flow.decision({ kind: a.kind, approved: approve, isEmail: !!d });
        note.textContent = approve ? (d ? (res.status === "edited" ? "Approved with your edits. " : "Approved. ") + "Ready to send by a person from their own mailbox: nothing is sent from here."
          : "Approved and recorded with your name.") : "Rejected.";
        box.classList.add("decided", approve ? "approved" : "rejected");
        setTimeout(onDone, 900);
      } catch (e) { note.textContent = e.message; ok.disabled = no.disabled = false; }
    }
    ok.addEventListener("click", () => decide(true));
    no.addEventListener("click", () => decide(false));
    box.append(el("div", { class: "acts" }, ok, no, note));
    return box;
  }

  function timelineItem(ev) {
    const when = new Date(ev.at);
    const li = el("li", { class: "k-" + ev.kind },
      el("span", { class: "when", text: when.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }) + " · " + ev.kind.replace(/_/g, " ") }),
      bdi(ev.text));
    if (ev.data && ev.data.rule) li.append(el("span", { class: "rule", text: "rule: " + ev.data.rule }));
    return li;
  }

  async function openCase(id, from) {
    openDrawer("Loading…", id, from);
    let c;
    try { c = await api("v1/cases/" + encodeURIComponent(id)); } catch (e) { els.dBody.replaceChildren(el("p", { class: "status error", text: e.message })); return; }
    renderCase(c);
  }
  function renderCase(c) {
    els.dTitle.replaceChildren(c.holder_name_en, c.holder_name_ar ? " · " : "", c.holder_name_ar ? el("span", { class: "ar", dir: "rtl", lang: "ar", text: c.holder_name_ar }) : "");
    els.dId.textContent = c.case_id + " · " + c.status.replace(/_/g, " ");
    const inst = c.institution || {};
    const row = board && board.cases.find((x) => x.case_id === c.case_id);
    const facts = el("dl", { class: "facts" });
    const add = (k, v) => { if (v) facts.append(el("dt", { text: k }), el("dd", {}, v)); };
    add("Institution", el("span", {}, inst.name_en || c.institution_id, " · ", bdi(inst.name_ar || "")));
    add("Degree", [c.degree, c.major, c.graduation_year].filter(Boolean).join(" · "));
    add("Certificate", el("span", { class: "mono", text: c.certificate_number }));
    add("Contacts", el("span", { class: "mono", text: [inst.verification_email, inst.alt_contact_email].filter(Boolean).join(" · ") }));
    if (row && row.group !== "done") add("Waiting", el("span", {}, row.days_waiting + " business days (usual " + row.typical_days + ")", row.overdue ? el("span", { class: "chip red", style: "margin-left:6px", text: "overdue" }) : null));
    if (c.wait_until) add("Paused until", c.wait_until);
    const pend = c.actions.filter((a) => a.status === "pending");
    const parts = [facts];
    if (docs) {
      const slot = el("div", { class: "docs-slot" });
      parts.push(slot);
      docs.section(c).then((node) => slot.replaceWith(node)).catch(() => slot.remove());
    }
    if (pend.length) {
      parts.push(el("h3", { class: "sec", text: "Waiting for you (" + pend.length + ")" }));
      pend.slice().reverse().forEach((a) => parts.push(pendingBlock(a, async () => { await refreshBoard(c.case_id); if (!els.drawer.hidden) openCase(c.case_id, opener); })));
    } else parts.push(el("p", { class: "empty", text: "Nothing waiting for a person on this case." }));
    if (c.messages && c.messages.length) {
      parts.push(el("h3", { class: "sec", text: "Replies" }));
      c.messages.slice().reverse().forEach((m) => parts.push(el("details", {}, el("summary", {}, bdi(m.subject || "(no subject)"), " · ", addr(m.from)), el("pre", { class: "msgbody", dir: "auto", text: m.body }))));
    }
    parts.push(el("h3", { class: "sec", text: "Timeline" }));
    parts.push(el("ol", { class: "timeline" }, ...c.timeline.slice().reverse().map(timelineItem)));
    els.dBody.replaceChildren(...parts);
  }

  async function openUnmatched(u, from) {
    openDrawer("Email with no case", "action #" + u.action_id, from);
    let acts = [];
    try { acts = await api("v1/actions?status=pending"); } catch (e) { /* show what we have */ }
    const a = acts.find((x) => x.id === u.action_id);
    const parts = [el("dl", { class: "facts" }, el("dt", { text: "From" }), el("dd", { class: "mono", text: addr(u.from) }), el("dt", { text: "Subject" }), el("dd", {}, bdi(u.subject || "")))];
    parts.push(el("p", { class: "why", text: "The code found no confident match (no reference, certificate number or holder name). A person links it to a case; nothing is guessed." }));
    if (a) parts.push(pendingBlock(a, async () => { await refreshBoard(); closeDrawer(); }));
    els.dBody.replaceChildren(...parts);
  }

  if (docs) docs.init({ el, api, headers, parseSSE });

  // ---------------------------------------------------------------- boot
  (async function boot() {
    setBusy();
    await Promise.all([loadMeta(), loadSamples()]);
    if (meta.demo) { try { await api("v1/chase/run", { method: "POST" }); } catch (e) { /* the board still loads */ } }
    await Promise.all([loadInbox(), refreshBoard()]);
  })();
})();
