// Live flow: an animated diagram of one reply going through the copilot, driven by the SSE events of
// POST /v1/inbox/stream (received, match, read, policy, draft, done, error), plus the Chaser when the clock moves.
// Vanilla JS + inline SVG, no build step. Events are queued and played one "hop" at a time (a glowing particle
// travelling along an edge, carrying a label), so a burst of events stays easy to follow. Nothing is dropped:
// when the player falls far behind it plays faster.
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const HOP_MIN = 550, HOP_MAX = 750;   // ms per hop at 1x, scaled by edge length
  const BEAT = 340;                     // ms for a state change without a particle
  const THINK_MIN = 460;                // ms the "thinking" state shows even when the model was instant
  const CATCHUP_LAG = 12000;            // ms behind the real events before playback speeds up
  const REPLAY_GAP_MAX = 2000;          // long waits are compressed to this in a replay
  const TONES = { sky: "#8fd3ff", risk: "#ff5c8a", ok: "#3fb950", wait: "#f2b84b", err: "#ff7b72", mute: "#9fb6cc" };
  const reducedMQ = window.matchMedia("(prefers-reduced-motion: reduce)");
  const reduced = () => reducedMQ.matches;

  // ---------------------------------------------------------------- icons (24x24 stroke paths)
  const ICONS = {
    mail: "M3.5 6.5h17v11h-17zM3.5 7l8.5 6.5L20.5 7",
    match: "M10.5 4a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13zM20 20l-4.8-4.8M7.5 10.5l2 2 3.5-3.5",
    case: "M3.5 7.5h6l1.5 2h9.5v9h-17zM3.5 7.5V5.5h6",
    chip: "M7 7h10v10H7zM10 10h4v4h-4zM9.5 3v4M14.5 3v4M9.5 17v4M14.5 17v4M3 9.5h4M3 14.5h4M17 9.5h4M17 14.5h4",
    shield: "M12 3 4.5 6v5.5c0 4.6 3.2 8 7.5 9.5 4.3-1.5 7.5-4.9 7.5-9.5V6zM8.75 12l2.25 2.25 4.25-4.5",
    doc: "M6 3h8l4 4v14H6zM14 3v4h4M9 12h6M9 15.5h6M9 8.5h3",
    person: "M12 4a3.75 3.75 0 1 0 0 7.5A3.75 3.75 0 0 0 12 4zM4.5 20.5c0-3.9 3.4-6.5 7.5-6.5s7.5 2.6 7.5 6.5",
    clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18zM12 7.5V12l3 2",
  };

  // ---------------------------------------------------------------- layouts
  const top = (n, dx = 0) => ({ x: n.x + n.w / 2 + dx, y: n.y });
  const bottom = (n, dx = 0) => ({ x: n.x + n.w / 2 + dx, y: n.y + n.h });
  const left = (n, dy = 0) => ({ x: n.x, y: n.y + n.h / 2 + dy });
  const right = (n, dy = 0) => ({ x: n.x + n.w, y: n.y + n.h / 2 + dy });
  const f = (v) => Math.round(v * 10) / 10;
  // a smooth curve whose ends leave/arrive along the given axes ("v" vertical, "h" horizontal)
  function curve(p, q, a = "v", b = a, k = 0.5) {
    const dx = q.x - p.x, dy = q.y - p.y;
    const c1 = a === "v" ? { x: p.x, y: p.y + dy * k } : { x: p.x + dx * k, y: p.y };
    const c2 = b === "v" ? { x: q.x, y: q.y - dy * k } : { x: q.x - dx * k, y: q.y };
    return `M${f(p.x)},${f(p.y)} C${f(c1.x)},${f(c1.y)} ${f(c2.x)},${f(c2.y)} ${f(q.x)},${f(q.y)}`;
  }

  // a snake: Email → Matcher → Case, down to the Reader, back through Policy → Action, down to the Person
  function wideLayout() {
    const W = 216, X = [12, 252, 492], R1 = 12, R2 = 204, R3 = 404, H = 140;
    const n = {
      email: { x: X[0], y: R1, w: W, h: H }, matcher: { x: X[1], y: R1, w: W, h: H }, case: { x: X[2], y: R1, w: W, h: H },
      action: { x: X[0], y: R2, w: W, h: H }, policy: { x: X[1], y: R2, w: W, h: H }, reader: { x: X[2], y: R2, w: W, h: H },
      person: { x: X[0], y: R3, w: W, h: 118 }, chaser: { x: X[1], y: R3, w: W, h: 118 },
    };
    const e = {
      "email>matcher": curve(right(n.email), left(n.matcher), "h"),
      "matcher>case": curve(right(n.matcher), left(n.case), "h"),
      "case>reader": curve(bottom(n.case), top(n.reader)),
      "reader>policy": curve(left(n.reader), right(n.policy), "h"),
      "policy>action": curve(left(n.policy), right(n.action), "h"),
      "action>person": curve(bottom(n.action, -30), top(n.person, -30)),
      "chaser>action": curve(left(n.chaser, -18), bottom(n.action, 62), "h", "v"),
    };
    return { name: "wide", vb: [720, 536], nodes: n, edges: e, chip: { x: 600, y: 412, min: 478 }, legend: { x: 500, y: 486 } };
  }

  // phones: one column, top to bottom; the Person and the Chaser share the last row
  function tallLayout() {
    const X = 12, W = 356, G = 30;
    const hs = { email: 112, matcher: 112, case: 132, reader: 132, policy: 132, action: 112 };
    const n = {};
    let y = 10;
    for (const id of ["email", "matcher", "case", "reader", "policy", "action"]) { n[id] = { x: X, y, w: W, h: hs[id] }; y += hs[id] + G; }
    n.person = { x: X, y, w: 170, h: 112 };
    n.chaser = { x: X + W - 170, y, w: 170, h: 112 };
    y += 112;
    const e = {
      "email>matcher": curve(bottom(n.email), top(n.matcher)),
      "matcher>case": curve(bottom(n.matcher), top(n.case)),
      "case>reader": curve(bottom(n.case), top(n.reader)),
      "reader>policy": curve(bottom(n.reader), top(n.policy)),
      "policy>action": curve(bottom(n.policy), top(n.action)),
      "action>person": curve(bottom(n.action, -93), top(n.person)),
      "chaser>action": curve(top(n.chaser), bottom(n.action, 93)),
    };
    return { name: "tall", vb: [380, y + 62], nodes: n, edges: e, chip: { x: 190, y: y + 12, min: 4 }, legend: null };
  }

  // ---------------------------------------------------------------- node content
  const SPEC = {
    email: { title: "Email", tag: "inbox", icon: "mail", lines: 3 },
    matcher: { title: "Matcher", tag: "code", icon: "match", lines: 3 },
    case: { title: "Case", icon: "case", lines: 4 },
    reader: { title: "Reader", tag: "model", icon: "chip", lines: 4 },
    policy: { title: "Policy", tag: "code", icon: "shield", lines: 4 },
    action: { title: "Action", icon: "doc", lines: 3 },
    person: { title: "Person", icon: "person", lines: 3, risk: true },
    chaser: { title: "Chaser", tag: "code", icon: "clock", lines: 3 },
  };
  function idleLines() {
    return {
      email: { l1: "waiting for a reply", l1c: "mute", l2: "", l3: "" },
      matcher: { l1: "reference → certificate no.", l2: "→ holder name (EN/AR)", l3: "" },
      case: { l1: "no case yet", l1c: "mute", l2: "", l3: "", l4: "" },
      reader: { l1: F.meta.model || "…", l1c: "sky", l2: "idle", l3: "describes the email only", l3c: "mute", l4: "" },
      policy: { l1: "a readable rule table", l2: "decides the next step", l3: "", l4: "" },
      action: { l1: "drafts wait as pending", l1c: "mute", l2: "nothing is sent", l3: "" },
      person: personIdle(),
      chaser: chaserIdle(),
    };
  }
  function personIdle() {
    const p = F.pending;
    return p ? { l1: "approves every step", l2: p + (p === 1 ? " step waits" : " steps wait") + " for a person", l2c: "risk", l3: "", tone: "" }
      : { l1: "approves every step", l2: "nothing waiting", l2c: "mute", l3: "", tone: "" };
  }
  function chaserIdle() {
    return { l1: "today " + (F.today || "…"), l1c: "sky", l2: "1× usual wait → reminder", l3: "2× → alternate · 3× → call", tone: "" };
  }

  // ---------------------------------------------------------------- small DOM helpers
  function s(tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs || {}) if (attrs[k] !== undefined && attrs[k] !== null) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  const isArabic = (t) => /[؀-ۿ]/.test(t || "");
  // put `text` in an SVG <text>, cut with "…" so it fits `maxW` user units
  function fitText(el, text, maxW) {
    text = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
    el.textContent = text;
    let w = 0;
    try { w = el.getComputedTextLength(); } catch (e) { /* not rendered */ }
    if (!w) {
      const fs = parseFloat(el.getAttribute("font-size")) || 12;
      const max = Math.floor(maxW / (fs * 0.58));
      if (text.length > max) el.textContent = text.slice(0, Math.max(1, max - 1)) + "…";
      return;
    }
    if (w <= maxW) return;
    let lo = 0, hi = text.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      el.textContent = text.slice(0, mid).trimEnd() + "…";
      if (el.getComputedTextLength() <= maxW) lo = mid; else hi = mid - 1;
    }
    el.textContent = text.slice(0, lo).trimEnd() + "…";
  }
  // split text into lines that fit `maxW` (measured with a probe text element)
  function wrapFit(probe, text, maxW, n) {
    const words = String(text || "").replace(/\s+/g, " ").trim().split(" ");
    const out = [];
    let line = "";
    const fits = (t) => { probe.textContent = t; const w = probe.getComputedTextLength(); return !w || w <= maxW; };
    for (let i = 0; i < words.length; i++) {
      const cand = (line + " " + words[i]).trim();
      if (fits(cand) || !line) line = cand;
      else {
        out.push(line);
        line = words[i];
        if (out.length === n - 1) { line = words.slice(i).join(" "); break; }
      }
    }
    if (line) out.push(line);
    probe.textContent = "";
    return out.slice(0, n);
  }
  const easeOut = (t) => 1 - Math.pow(1 - t, 3);
  const easeInOut = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
  const travel = (t) => easeOut(0.14 * t + 0.86 * easeInOut(t));  // leaves briskly, lands softly
  const secs = (x) => (x >= 1000 ? (x / 1000).toFixed(1) + " s" : Math.round(x) + " ms");
  const num = (x) => Number(x || 0).toLocaleString("en-US");
  const short = (t, n) => { t = String(t || ""); return t.length > n ? t.slice(0, n - 1) + "…" : t; };
  const addr = (from) => { const m = String(from || "").match(/[\w.+-]+@[\w-]+(?:\.[\w-]+)+/); return m ? m[0] : String(from || ""); };
  const KIND = {
    ready_for_signoff: "ready for sign-off", human_review_denial: "a person reviews", send_requested_documents: "reply with documents",
    send_consent_form: "send consent form", approve_fee_payment: "approve the fee", resend_to_new_contact: "resend to new contact",
    wait_until: "pause chasing", ignore: "ignore", needs_person: "a person reads it",
    reminder_1: "reminder 1", reminder_2: "reminder 2", escalate: "call the registrar",
  };
  function actionTone(na, blocked) {
    if (blocked || na === "human_review_denial" || na === "needs_person") return "risk";
    if (na === "ready_for_signoff") return "ok";
    if (na === "wait_until") return "wait";
    if (na === "ignore") return "mute";
    return "sky";
  }
  function detailText(label, d) {
    d = d || {};
    if (label === "needs_info" && d.requested && d.requested.length) return "requested: " + d.requested.join(", ");
    if (label === "fee_required" && d.amount != null) return "fee: " + d.amount + " " + (d.currency || "");
    if (label === "forwarded") return "new contact: " + (d.new_contact || "none found");
    if (label === "auto_reply") return "back on: " + (d.back_on || "not given");
    if (label === "denied" && d.reason) return "reason: " + d.reason;
    return "";
  }

  // ================================================================ the Flow object
  const F = {
    root: null, stage: null, svg: null, layout: null, el: {}, memo: {}, meta: {}, pending: 0, today: "",
    queue: [], steps: [], cur: null, run: null, speed: 1, raf: 0, last: null, rec: null, replayTimers: [],
  };

  // ---------------------------------------------------------------- build the SVG for a layout
  function build() {
    const L = F.layout;
    F.stage.replaceChildren();
    const svg = s("svg", { viewBox: `0 0 ${L.vb[0]} ${L.vb[1]}`, class: "flow-svg flow-" + L.name, role: "img",
      "aria-label": "Live flow of the reply agent", preserveAspectRatio: "xMidYMid meet" });
    F.svg = svg;
    F.stage.appendChild(svg);   // in the page first, so text can be measured while it is built
    F.el = { nodes: {}, edges: {} };
    const defs = s("defs", {}, svg);
    const glow = s("filter", { id: "fl-glow", x: "-50%", y: "-50%", width: "200%", height: "200%" }, defs);
    s("feGaussianBlur", { stdDeviation: "3.2", result: "b" }, glow);
    const m = s("feMerge", {}, glow);
    s("feMergeNode", { in: "b" }, m);
    s("feMergeNode", { in: "SourceGraphic" }, m);
    const bg = s("pattern", { id: "fl-dots", width: "20", height: "20", patternUnits: "userSpaceOnUse" }, defs);
    s("circle", { cx: "1", cy: "1", r: "1", fill: "#2a4a6b", opacity: "0.45" }, bg);
    s("rect", { x: 0, y: 0, width: L.vb[0], height: L.vb[1], fill: "url(#fl-dots)", class: "fl-grid" }, svg);

    const gEdges = s("g", { class: "fl-edges" }, svg);
    for (const id in L.edges) {
      const g = s("g", { class: "fe", "data-edge": id }, gEdges);
      const base = s("path", { d: L.edges[id], class: "fe-base" }, g);
      const flow = s("path", { d: L.edges[id], class: "fe-flow" }, g);
      F.el.edges[id] = { g, base, flow };
    }
    const gNodes = s("g", { class: "fl-nodes" }, svg);
    for (const id in L.nodes) F.el.nodes[id] = buildNode(gNodes, id, L.nodes[id]);
    F.el.chip = buildChip(svg, L.chip);
    if (L.legend) buildLegend(svg, L.legend);
    F.el.probe = s("text", { x: -999, y: -999, "font-size": 12.5, class: "fn-line", opacity: 0 }, svg);
    F.el.fx = s("g", { class: "fl-fx" }, svg);
    reapply();
  }

  function buildNode(parent, id, b) {
    const sp = SPEC[id];
    const g = s("g", { class: "fn" + (sp.risk ? " fn-risk" : "") + (sp.tag === "code" ? " fn-code" : "") + (sp.tag === "model" ? " fn-model" : ""), "data-node": id }, parent);
    const box = s("rect", { x: b.x, y: b.y, width: b.w, height: b.h, rx: 11, class: "fn-box" }, g);
    s("rect", { x: b.x + 12, y: b.y + 11, width: 26, height: 26, rx: 7, class: "fn-tile" }, g);
    s("path", { d: ICONS[sp.icon], class: "fn-icon", transform: `translate(${b.x + 15},${b.y + 14}) scale(0.833)` }, g);
    const title = s("text", { x: b.x + 46, y: b.y + 29, class: "fn-title", "font-size": 14.5 }, g);
    const node = { g, box, title, b, lines: [], tag: null };
    fitText(title, sp.title, b.w - 100);
    if (sp.tag) {   // "code" / "model" / "inbox": a small pill at the top right, so who decides is always visible
      const tg = s("g", { class: "fn-tagpill tag-" + sp.tag }, g);
      const tt = s("text", { y: b.y + 28, "font-size": 10.5, "text-anchor": "end" }, tg);
      tt.textContent = sp.tag.toUpperCase();
      const tw = (tt.getComputedTextLength && tt.getComputedTextLength()) || sp.tag.length * 7;
      const xr = b.x + b.w - 12;
      tt.setAttribute("x", f(xr - 8));
      s("rect", { x: f(xr - tw - 16), y: b.y + 15, width: f(tw + 16), height: 19, rx: 9.5 }, tg).parentNode.insertBefore(tg.lastChild, tt);
      node.tag = tg;
    }
    const count = sp.lines;
    const y0 = b.y + 58, dy = b.h >= 130 ? 19 : 18;
    for (let i = 0; i < count; i++) node.lines.push(s("text", { x: b.x + 14, y: y0 + i * dy, class: "fn-line", "font-size": 12.5 }, g));
    return node;
  }

  function buildChip(svg, p) {   // the run summary: time, tokens, cost
    const g = s("g", { class: "fl-done", opacity: 0 }, svg);
    const rect = s("rect", { y: p.y, height: 46, rx: 10 }, g);
    const t1 = s("text", { x: p.x, y: p.y + 19, "font-size": 12.5, "text-anchor": "middle" }, g);
    const t2 = s("text", { x: p.x, y: p.y + 36, "font-size": 11.5, "text-anchor": "middle", class: "fl-done-2" }, g);
    return { g, rect, t1, t2, p };
  }

  function buildLegend(svg, p) {
    const g = s("g", { class: "fl-legend" }, svg);
    [["sky", "data"], ["ok", "ok"], ["wait", "waiting"], ["risk", "a person decides"]].forEach(([k, t], i) => {
      const x = p.x + (i % 2) * 78, y = p.y + Math.floor(i / 2) * 20;
      s("circle", { cx: x + 5, cy: y, r: 4, fill: TONES[k] }, g);
      const tx = s("text", { x: x + 14, y: y + 4, "font-size": 11.5 }, g);
      tx.textContent = t;
    });
  }

  // ---------------------------------------------------------------- node state (stored, so a layout switch keeps it)
  function setNode(id, patch) {
    F.memo[id] = Object.assign(F.memo[id] || {}, patch);
    paintNode(id);
  }
  function paintNode(id) {
    const st = F.memo[id] || {};
    const n = F.el.nodes && F.el.nodes[id];
    if (!n) return;
    const pad = n.b.w - 28;
    n.lines.forEach((t, i) => {
      const k = "l" + (i + 1);
      const text = st[k] || "";
      t.setAttribute("class", "fn-line" + (st[k + "c"] ? " c-" + st[k + "c"] : "") + (st[k + "m"] ? " fn-mono" : ""));
      if (isArabic(text) && !/^[\x00-\x7F]/.test(text.trim())) {   // Arabic reads right to left, from the right edge
        t.setAttribute("direction", "rtl"); t.setAttribute("text-anchor", "start"); t.setAttribute("x", n.b.x + n.b.w - 14);
      } else { t.removeAttribute("direction"); t.removeAttribute("text-anchor"); t.setAttribute("x", n.b.x + 14); }
      fitText(t, text, pad);
    });
    ["ok", "risk", "wait", "err"].forEach((k) => n.g.classList.toggle("tone-" + k, st.tone === k));
  }
  function paintChip() {
    const c = F.el.chip, st = F.memo.chip;
    if (!c) return;
    c.g.setAttribute("opacity", st ? 1 : 0);
    if (!st) return;
    c.t1.textContent = st[0];
    c.t2.textContent = st[1];
    c.g.setAttribute("class", "fl-done tone-" + (st[2] || "ok"));
    const room = F.layout.vb[0] - 4 - (c.p.min || 4);
    let fs = 12.5;
    const measure = () => Math.max(c.t1.getComputedTextLength() || st[0].length * fs * 0.6, c.t2.getComputedTextLength() || st[1].length * fs * 0.55) + 24;
    c.t1.setAttribute("font-size", fs); c.t2.setAttribute("font-size", fs - 1);
    let w = measure();
    while (w > room && fs > 7.5) {   // shrink the text until the summary fits beside the Chaser
      fs -= 0.5; c.t1.setAttribute("font-size", fs); c.t2.setAttribute("font-size", fs - 1); w = measure();
    }
    const lo = (c.p.min || 4) + w / 2, hi = F.layout.vb[0] - w / 2 - 4;
    const cx = Math.max(lo, Math.min(hi, c.p.x));   // stay inside the drawing, clear of the Chaser
    c.rect.setAttribute("x", f(cx - w / 2));
    c.rect.setAttribute("width", f(w));
    c.t1.setAttribute("x", f(cx));
    c.t2.setAttribute("x", f(cx));
  }
  function reapply() {
    for (const id in F.el.nodes) paintNode(id);
    paintChip();
  }
  function setActive(ids, on) {
    ids.forEach((id) => { const n = F.el.nodes[id]; if (n) n.g.classList.toggle("is-active", on); });
  }
  function hold(id, on) {
    const n = F.el.nodes[id];
    if (n) n.g.classList.toggle("is-hold", on);
  }
  function ping(id, tone) {   // a ring that leaves the card when a particle lands
    const n = F.el.nodes[id];
    if (!n || reduced() || !n.g.animate) return;
    const b = n.b;
    const r = s("rect", { x: b.x, y: b.y, width: b.w, height: b.h, rx: 11, class: "fl-ping", stroke: TONES[tone] || TONES.sky }, F.el.fx);
    r.animate([{ transform: "scale(1)", opacity: 0.9 }, { transform: "scale(1.06)", opacity: 0 }],
      { duration: 520, easing: "cubic-bezier(.2,.7,.2,1)" }).onfinish = () => r.remove();
  }

  // ---------------------------------------------------------------- caption, screen-reader log
  function caption(kind, text, tone) {
    if (!F.cap) return;
    F.cap.k.textContent = kind;
    F.cap.t.textContent = text;
    F.cap.root.dataset.tone = tone || "sky";
  }
  function log(text) {
    if (F.logEl) F.logEl.textContent = text;
    if (F.svg) F.svg.setAttribute("aria-label", "Live flow of the reply agent. " + text);
  }

  // ---------------------------------------------------------------- steps: what the player shows
  const hop = (from, to, label, tone, opts) => Object.assign({ type: "hop", from, to, label, tone }, opts || {});
  const beat = (onStart, dur) => ({ type: "beat", dur: dur || BEAT, onStart });

  function edgeFor(from, to) {
    const E = F.layout.edges;
    if (E[from + ">" + to]) return { id: from + ">" + to, dir: 1 };
    if (E[to + ">" + from]) return { id: to + ">" + from, dir: -1 };
    return null;
  }

  function caseLines(c, extra) {
    if (!c) return { l1: "no confident match", l1c: "risk", l2: "a person links the email", l2c: "", l3: "", l4: "", tone: "risk" };
    return Object.assign({ l1: c.case_id + " · " + c.holder_name_en, l1c: "", l2: c.holder_name_ar || "", l2c: "sky",
      l3: c.institution_en || "", l3c: "mute", l4: [c.degree, c.graduation_year].filter(Boolean).join(" · "), l4c: "mute", tone: "" }, extra || {});
  }

  function expand(item) {
    const ev = item.ev, run = F.run, out = [];
    const t = ev.type;
    if (t === "received") {
      out.push(beat(() => setNode("email", { l3: (ev.language === "ar" ? "Arabic" : "English") + " · " + (ev.attachments && ev.attachments.length ? ev.attachments.length + " attachment(s)" : "no attachments"), l3c: "mute" }), 120));
    } else if (t === "match" && ev.stage === "model") {
      out.push(beat(() => {
        setNode("matcher", { l1: ev.case_id ? ev.detail : "dropped: weak match", l1c: ev.case_id ? "sky" : "risk" });
        setNode("case", caseLines(ev.case));
        caption("Match", ev.case_id ? "The model picked " + ev.case_id + " among the candidates the code listed." : "Not about a case: the weak name match is dropped.");
        ping("case", ev.case_id ? "sky" : "risk");
      }, 420));
    } else if (t === "match") {
      run.match = ev;
      const ok = !!ev.case_id;
      out.push(beat(() => {
        setActive(["matcher"], true);
        setNode("matcher", { l1: ev.detail, l1c: ok ? "ok" : "risk", l2: ok ? "method: " + ev.method + " · " + Number(ev.confidence).toFixed(2) : (ev.candidates && ev.candidates.length ? ev.candidates.length + " candidates → the model may pick" : "reference, certificate and name all missed"),
          l2c: ok ? "" : "mute", l3: ok ? "found by code, not by the model" : "", l3c: "mute", tone: ok ? "" : "risk" });
        caption("Match", ok ? "Matched by " + ev.method + ": " + ev.detail + "." : "No confident match in code. Nothing is forced.", ok ? "sky" : "risk");
        log("Matched: " + ev.detail);
      }, 260));
      out.push(hop("matcher", "case", ok ? ev.case_id : (ev.candidates && ev.candidates.length ? ev.candidates.length + " candidates" : "no case"), ok ? "sky" : "risk", {
        onEnd() { setActive(["matcher"], false); setNode("case", caseLines(ev.case, ok ? {} : null)); },
      }));
      out.push(hop("case", "reader", ok ? "email + case" : "email only", "sky", {
        onStart() { caption("Reader", "The model reads the email as untrusted data and describes it with one tool call."); },
      }));
      out.push({ type: "think" });
    } else if (t === "read") {
      run.read = ev;
      out.push(beat(() => {
        hold("reader", false);
        const lab = ev.label || "unreadable";
        const det = detailText(ev.label, ev.details);
        setNode("reader", { l2: "label: " + lab, l2c: ev.label ? "sky" : "err", l2m: true,
          l3: det || (ev.summary ? ev.summary : ""), l3c: det ? "" : "mute",
          l4: num(ev.tokens && ev.tokens.in) + " in · " + num(ev.tokens && ev.tokens.out) + " out · " + secs(ev.latency_ms || 0), l4c: "mute",
          tone: ev.label ? "" : "err" });
        if (ev.contains_instructions) setNode("reader", { l3: "noted: the email gives instructions", l3c: "risk" });
        caption("Reader", "The model says: " + lab + (det ? " (" + det + ")" : "") + ". It does not decide anything.", ev.label ? "sky" : "err");
        log("Reader: " + lab + (det ? ", " + det : ""));
      }, 380));
      out.push(hop("reader", "policy", "label: " + (ev.label || "none"), ev.label ? "sky" : "err"));
    } else if (t === "policy") {
      run.policy = ev;
      const tone = actionTone(ev.next_action, ev.blocked);
      out.push(beat(() => {
        const rule = String(ev.rule || "").split(" · ")[0].replace(/ \(no case matched: a person links it\)$/, "");
        const why = (ev.blocked_why || []).map((w) => w.replace("sender domain not on file", "domain not on file").replace("instruction inside the email ignored", "instruction ignored")).join(" · ");
        const lines = wrapFit(F.el.probe, rule, F.layout.nodes.policy.w - 28, ev.blocked ? 2 : 3);
        setNode("policy", { l1: lines[0] || "", l1c: "", l2: lines[1] || "", l2c: "",
          l3: ev.blocked ? "blocked: " + why : (lines[2] || ""), l3c: ev.blocked ? "risk" : "",
          l4: "→ " + ev.next_action, l4c: tone, l4m: true, tone: ev.blocked ? "risk" : (ev.next_action === "ready_for_signoff" ? "ok" : "") });
        if (ev.blocked) ping("policy", "risk");
        caption(ev.blocked ? "Blocked" : "Policy", (ev.blocked ? "The code overrules: " : "The code decides: ") + ev.rule + ".", ev.blocked ? "risk" : (tone === "ok" ? "ok" : "sky"));
        log("Policy: " + ev.rule);
      }, ev.blocked ? 700 : 420));
      out.push(hop("policy", "action", KIND[ev.next_action] || ev.next_action, tone));
    } else if (t === "draft") {
      run.draft = ev;
      out.push(beat(() => {
        setNode("action", { l1: ev.is_email ? "draft email (" + String(ev.language || "en").toUpperCase() + ")" : "task: " + (KIND[ev.kind] || ev.kind), l1c: actionTone(ev.kind, false),
          l2: ev.is_email ? (ev.subject || "") : (ev.case_id ? ev.case_id + " · for a person" : "unmatched: link it to a case"), l2c: "",
          l3: "#" + ev.action_id + " · pending" + (ev.to ? " · to " + addr(ev.to) : ""), l3c: "mute", tone: "" });
        caption("Action", (ev.is_email ? "A draft is ready (" + String(ev.language || "en").toUpperCase() + "), saved as pending. Nothing is sent." : "A task for a person, saved as pending."));
      }, 360));
      out.push(hop("action", "person", "approve?", "risk", {
        onEnd() { setNode("person", { l1: "#" + ev.action_id + " waits for you", l1c: "risk", l2: "approve · edit · reject", l2c: "", tone: "risk" }); },
      }));
    } else if (t === "done") {
      out.push(...doneSteps(ev));
    } else if (t === "error" || t === "http_error") {
      out.push(beat(() => {
        hold("reader", false);
        const where = t === "http_error" ? "email" : "reader";
        setNode(where, { l2: short(ev.detail, 60), l2c: "err", tone: "err" });
        F.memo.chip = ["stopped: error", short(ev.detail, 54), "err"]; paintChip();
        caption("Error", ev.detail, "err");
        log("Error: " + ev.detail);
        endRun();
      }, 500));
    }
    return out;
  }

  function doneSteps(ev) {
    const run = F.run, out = [];
    const p = run.policy || {};
    if (!run.draft) {   // no action: ignore, or wait for an out-of-office
      if (p.next_action === "wait_until") {
        out.push(beat(() => setNode("action", { l1: "no email: pause chasing", l1c: "wait", l2: "until " + (p.wait_until || "the usual wait"), l2c: "", l3: "the chaser waits too", l3c: "mute" }), 300));
        out.push(hop("action", "chaser", "pause until " + (p.wait_until || "…"), "wait", {
          onEnd() { setNode("chaser", { l2: (ev.case_id || "case") + " paused", l2c: "wait", l3: "until " + (p.wait_until || "…"), l3c: "wait", tone: "wait" }); },
        }));
      } else if (p.next_action) {
        out.push(beat(() => setNode("action", { l1: "no action: " + (KIND[p.next_action] || p.next_action), l1c: "mute", l2: "filed, nothing to send", l2c: "mute", l3: "" }), 300));
      }
    }
    out.push(beat(() => {
      const tok = ev.tokens || {};
      const cost = ev.cost_usd ? " · ≈ $" + Number(ev.cost_usd).toFixed(ev.cost_usd < 0.001 ? 5 : 4) : "";
      const tone = actionTone(ev.next_action, p.blocked);
      F.memo.chip = ["✓ " + secs(ev.latency_ms || 0) + " · " + (KIND[ev.next_action] || ev.next_action || "done"),
        num(tok.in) + " in · " + num(tok.out) + " out" + cost, tone === "mute" ? "sky" : tone];
      paintChip();
      const who = run.draft ? "A person approves, edits or rejects it." : (p.next_action === "wait_until" ? "The chaser pauses until the return date." : "Nothing for a person to do.");
      caption("Done", "Read in " + secs(ev.latency_ms || 0) + ". " + who, tone === "risk" ? "risk" : (tone === "wait" ? "wait" : "ok"));
      log("Done in " + secs(ev.latency_ms || 0) + ": " + (ev.next_action || ""));
      endRun();
    }, 500));
    return out;
  }

  // ---------------------------------------------------------------- the player (requestAnimationFrame)
  function ensureLoop() { if (!F.raf) F.raf = requestAnimationFrame(frame); }
  function busy() { return !!(F.cur || F.steps.length || F.queue.length || (F.run && F.run.active)); }

  function frame(now) {
    F.raf = 0;
    let guard = 0;
    while (!F.cur && guard++ < 50) {
      if (F.steps.length) startStep(F.steps.shift(), now);
      else if (F.queue.length) { const item = F.queue.shift(); F.steps.push(...expand(item).map((st) => Object.assign(st, { at: item.at }))); }
      else break;
    }
    if (F.cur) tickStep(F.cur, now);
    if (F.cur || F.steps.length || F.queue.length || (F.run && F.run.active)) ensureLoop();
  }

  function rate(step, now) {   // playback speed for this step: chosen speed x catch-up
    const lag = now - (step.at || now);
    const catchup = lag > CATCHUP_LAG ? Math.min(3, 1 + (lag - CATCHUP_LAG) / 8000) : 1;
    return F.speed * catchup;
  }

  function startStep(step, now) {
    F.cur = step;
    step.t0 = now;
    if (step.type === "hop") {
      const e = edgeFor(step.from, step.to);
      step.edge = e;
      const len = e ? F.el.edges[e.id].base.getTotalLength() : 0;
      step.len = len;
      step.dur = Math.min(HOP_MAX, Math.max(HOP_MIN, 450 + len * 0.8)) / rate(step, now);
      if (reduced()) step.dur *= 0.6;
      setActive([step.from, step.to], true);
      if (e) {
        F.el.edges[e.id].g.setAttribute("class", "fe is-hot t-" + step.tone);
        if (!reduced()) makeParticle(step, F.el.edges[e.id]);
      }
    } else if (step.type === "think") {
      step.dur = THINK_MIN / rate(step, now);
      step.since = now;
      hold("reader", true);
      setActive(["reader"], true);
    } else step.dur = (step.dur || BEAT) / rate(step, now);
    if (step.onStart) step.onStart();
  }

  function tickStep(step, now) {
    const t = Math.min(1, (now - step.t0) / step.dur);
    if (step.type === "hop" && step.p) drawParticle(step, t);
    if (step.type === "think") {
      const answered = F.queue.length > 0 || !F.run || !F.run.active;
      if (!answered) {
        const dots = reduced() ? "…" : ["·  ", "·· ", "···"][Math.floor(now / 260) % 3];
        setNode("reader", { l2: "thinking " + dots + " " + ((now - step.since) / 1000).toFixed(1) + " s", l2c: "", l2m: false });
      }
      if (t >= 1 && answered) { setActive(["reader"], false); finishStep(step); }
      return;
    }
    if (t >= 1) finishStep(step);
  }

  function finishStep(step) {
    if (step.type === "hop") {
      if (step.p) step.p.g.remove();
      setActive([step.from, step.to], false);
      if (step.edge) F.el.edges[step.edge.id].g.setAttribute("class", "fe is-seen t-" + step.tone);
      ping(step.to, step.tone);
    }
    if (step.onEnd) step.onEnd();
    F.cur = null;
  }

  // a comet: three stacked dash segments (trail) + a bright head + a label chip
  function makeParticle(step, E) {
    const g = s("g", { class: "fp t-" + step.tone }, F.el.fx);
    const d = E.base.getAttribute("d");
    const trails = [[46, 5, 0.22], [26, 3.4, 0.5], [12, 2.4, 0.95]].map(([len, w, o]) =>
      ({ el: s("path", { d, class: "fp-trail", "stroke-width": w, opacity: o }, g), len }));
    const head = s("circle", { r: 4.4, class: "fp-head", filter: "url(#fl-glow)" }, g);
    const chip = s("g", { class: "fp-chip" }, g);
    const rect = s("rect", { height: 22, rx: 11, y: -11 }, chip);
    const text = s("text", { y: 4.5, "text-anchor": "middle", "font-size": 12 }, chip);
    text.textContent = step.label || "";
    const w = (text.getComputedTextLength() || (step.label || "").length * 7) + 20;
    rect.setAttribute("x", f(-w / 2));
    rect.setAttribute("width", f(w));
    step.p = { g, trails, head, chip, w, path: E.base };
  }
  function drawParticle(step, t) {
    const p = step.p, L = step.len, dir = step.edge.dir;
    const k = travel(t);
    const at = dir > 0 ? k * L : (1 - k) * L;
    const pt = p.path.getPointAtLength(at);
    p.head.setAttribute("cx", f(pt.x));
    p.head.setAttribute("cy", f(pt.y));
    const fade = Math.min(1, t * 8, (1 - t) * 5 + 0.15);
    p.trails.forEach((tr) => {
      const len = Math.min(tr.len, k * L);
      tr.el.setAttribute("stroke-dasharray", f(len) + " " + f(L + 200));
      tr.el.setAttribute("stroke-dashoffset", f(dir > 0 ? -(at - len) : -at));
    });
    const vb = F.layout.vb;
    const cx = Math.max(p.w / 2 + 4, Math.min(vb[0] - p.w / 2 - 4, pt.x));
    const cy = Math.max(14, pt.y - 20);
    p.chip.setAttribute("transform", `translate(${f(cx)},${f(cy)})`);
    p.g.setAttribute("opacity", f(fade));
    p.chip.setAttribute("opacity", f(Math.min(1, (1 - t) * 5)));   // the label leaves before the particle lands
  }

  function endRun() {
    if (!F.run) return;
    F.run.active = false;
    if (F.svg) F.svg.classList.remove("running");
    F.root.classList.remove("is-running");
    if (F.onIdle) setTimeout(F.onIdle, 0);
  }

  // ---------------------------------------------------------------- run lifecycle
  function resetNodes(keep) {
    const idle = idleLines();
    const saved = keep ? { person: F.memo.person, chaser: F.memo.chaser } : {};
    F.memo = {};
    for (const id in idle) F.memo[id] = Object.assign({}, idle[id]);
    if (saved.chaser) F.memo.chaser = saved.chaser;
    if (F.el.edges) for (const id in F.el.edges) F.el.edges[id].g.setAttribute("class", "fe");
    if (F.el.fx) F.el.fx.replaceChildren();
    reapply();
  }

  function stop() {
    F.queue = []; F.steps = [];
    if (F.cur && F.cur.p) F.cur.p.g.remove();
    F.cur = null;
  }

  function begin(email, opts) {
    opts = opts || {};
    if (!opts.replay) clearReplay();
    stop();
    resetNodes(true);
    const now = performance.now();
    F.run = { active: true, t0: now, kind: "email" };
    if (!opts.replay) F.rec = { email, events: [], t0: now };
    F.svg.classList.add("running");
    F.root.classList.add("is-running");
    const subj = email.subject || "(no subject)";
    F.steps.push(beat(() => {
      setActive(["email"], true);
      setNode("email", { l1: addr(email.from), l1c: "", l2: subj, l2c: "", l3: isArabic(email.body || subj) ? "Arabic" : "English", l3c: "mute", tone: "" });
      caption("Email", "A reply arrives from " + addr(email.from) + ": “" + short(subj, 90) + "”");
      log("New email from " + addr(email.from) + ": " + subj);
    }, 300));
    F.steps.push(hop("email", "matcher", "email", "sky", {
      onStart() { caption("Matcher", "Code looks for our reference, then the certificate number, then the holder's name."); },
      onEnd() { setActive(["email"], false); setActive(["matcher"], true); setNode("matcher", { l1: "searching…", l1c: "", l2: "", l3: "" }); },
    }));
    ensureLoop();
    updateControls();
  }

  function push(ev) {
    if (!F.run) return;
    const now = performance.now();
    if (F.rec && !F.replaying) F.rec.events.push({ ev, dt: now - F.rec.t0 });
    if (ev.type === "done" || ev.type === "error") F.last = F.rec;
    F.queue.push({ ev, at: now });
    ensureLoop();
  }

  function fail(detail) {   // refused before the stream started (rate limit, too long, no model)
    F.steps = F.steps.filter((st) => !(st.type === "hop" && st.from === "email"));
    push({ type: "http_error", detail });
  }

  // the clock moved: the chaser lights and sends what became due to the Action and the Person
  function chase(info) {
    if (busy()) { setTimeout(() => chase(info), 400); return; }
    clearReplay();
    resetNodes(true);
    const now = performance.now();
    F.run = { active: true, t0: now, kind: "chase" };
    F.svg.classList.add("running");
    F.root.classList.add("is-running");
    F.today = info.today;
    const made = info.created || [];
    const by = {};
    made.forEach((c) => { by[c.kind] = (by[c.kind] || 0) + 1; });
    const parts = [], tiny = [];
    if (by.reminder_1) { parts.push(by.reminder_1 + " reminder 1"); tiny.push(by.reminder_1 + " rem-1"); }
    if (by.reminder_2) { parts.push(by.reminder_2 + " reminder 2"); tiny.push(by.reminder_2 + " rem-2"); }
    if (by.escalate) { const c = by.escalate + (by.escalate === 1 ? " call" : " calls"); parts.push(c); tiny.push(c); }
    const steps = [beat(() => {
      setActive(["chaser"], true);
      setNode("chaser", { l1: "today " + info.today, l1c: "sky", l2: info.advanced ? "+" + info.advanced + " business day" + (info.advanced === 1 ? "" : "s") : "checks every case", l2c: "", l3: made.length ? tiny.join(" · ") : "nothing new due", l3c: made.length ? "wait" : "mute", tone: made.length ? "wait" : "" });
      caption("Chaser", "The clock moves to " + info.today + ". Code counts business days against each institution's usual reply time.", "wait");
      log("Clock: " + info.today + ". " + (made.length ? parts.join(", ") + " became due." : "Nothing new became due."));
    }, 700)];
    if (made.length) {
      steps.push(hop("chaser", "action", made.length + " due", "wait", { onEnd() { setActive(["chaser"], false); } }));
      steps.push(beat(() => {
        setNode("action", { l1: tiny.join(" · "), l1c: "wait", l2: by.escalate && (by.reminder_1 || by.reminder_2) ? "drafts + call tasks, pending" : (by.escalate ? "call tasks, pending" : "reminder drafts, pending"), l2c: "", l3: "rem-2 → alternate contact", l3c: "mute" });
        caption("Chaser", parts.join(", ") + " proposed. Reminder 2 goes to the alternate contact; after 3× the usual wait a person calls.", "wait");
      }, 420));
      steps.push(hop("action", "person", made.length + " to review", "risk", {
        onEnd() { setNode("person", { l1: made.length + " new from the chaser", l1c: "risk", l2: "approve · edit · reject", l2c: "", tone: "risk" }); },
      }));
    }
    steps.push(beat(() => {
      F.memo.chip = ["chaser · " + info.today, made.length ? tiny.join(" · ") : "nothing new due today", made.length ? "wait" : "sky"];
      paintChip();
      if (!made.length) caption("Chaser", "Nothing new became due on " + info.today + ".", "sky");
      setActive(["chaser"], false);
      endRun();
    }, 300));
    F.steps.push(...steps);
    ensureLoop();
    updateControls();
  }

  // a person decided in the drawer
  function decision(info) {
    if (busy()) return;
    const ok = info.approved;
    setNode("person", { l1: (ok ? "approved: " : "rejected: ") + (KIND[info.kind] || info.kind), l1c: ok ? "ok" : "mute",
      l2: ok ? (info.isEmail ? "ready to send by a person" : "recorded with their name") : "nothing happens", l2c: "", l3: ok && info.isEmail ? "nothing is sent from here" : "", l3c: "mute", tone: ok ? "ok" : "" });
    ping("person", ok ? "ok" : "mute");
    caption("Person", ok ? (info.isEmail ? "Approved: ready to send by a person from their own mailbox. Nothing is sent here." : "Approved and recorded with the person's name.") : "Rejected: nothing happens.", ok ? "ok" : "sky");
    log("Person " + (ok ? "approved " : "rejected ") + info.kind);
  }

  function clearReplay() {
    F.replayTimers.forEach(clearTimeout);
    F.replayTimers = [];
    F.replaying = false;
  }
  function replay() {
    const rec = F.last;
    if (!rec || busy()) return;
    clearReplay();
    F.replaying = true;
    begin(rec.email, { replay: true });
    let t = 0, prev = 0;
    rec.events.forEach((item, i) => {
      t += Math.min(REPLAY_GAP_MAX, item.dt - prev) / F.speed;
      prev = item.dt;
      F.replayTimers.push(setTimeout(() => {
        push(item.ev);
        if (i === rec.events.length - 1) F.replaying = false;
      }, t));
    });
    updateControls();
  }

  // ---------------------------------------------------------------- page wiring: controls, presentation mode, layout choice
  function updateControls() {
    if (!F.ctrl) return;
    F.ctrl.replay.disabled = !F.last || busy();
    F.ctrl.speeds.forEach((b) => b.setAttribute("aria-pressed", String(Number(b.dataset.speed) === F.speed)));
  }

  function chooseLayout() {
    const w = F.stage.clientWidth || F.root.clientWidth;
    const want = w && w < 560 ? "tall" : "wide";
    if (F.layout && F.layout.name === want) return;
    F.layout = want === "tall" ? tallLayout() : wideLayout();
    if (F.cur && F.cur.p) { F.cur.p.g.remove(); F.cur.p = null; }
    build();
    if (F.run && F.run.active) F.svg.classList.add("running");
  }

  function present(on) {
    const card = F.root;
    if (on === card.classList.contains("presenting")) return;
    card.classList.toggle("presenting", on);
    document.body.classList.toggle("flow-presenting", on);
    F.ctrl.full.querySelector("span").textContent = on ? "Exit full screen" : "Full screen";
    F.ctrl.full.setAttribute("aria-pressed", String(on));
    if (on) {   // dock the sample buttons and the clock under the flow, and remember where they were
      F.dockHome = F.dockSrc.map((n) => [n, n.parentNode, n.nextSibling]);
      F.dockSrc.forEach((n) => F.dock.appendChild(n));
      if (document.documentElement.requestFullscreen && !document.fullscreenElement) {
        document.documentElement.requestFullscreen().catch(() => { /* a window that fills the viewport is enough */ });
      }
    } else {
      (F.dockHome || []).forEach(([n, parent, next]) => parent.insertBefore(n, next));
      if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen().catch(() => {});
    }
    F.layout = null;
    chooseLayout();
  }

  function init(opts) {
    F.root = opts.root;
    F.stage = opts.stage;
    F.cap = { root: opts.caption, k: opts.caption.querySelector(".cap-k"), t: opts.caption.querySelector(".cap-t") };
    F.logEl = opts.log;
    F.dock = opts.dock;
    F.dockSrc = opts.dockSources || [];
    F.onIdle = opts.onIdle;
    F.ctrl = { replay: opts.replay, speeds: opts.speeds, full: opts.full };
    opts.replay.addEventListener("click", replay);
    opts.speeds.forEach((b) => b.addEventListener("click", () => { F.speed = Number(b.dataset.speed) || 1; updateControls(); }));
    opts.full.addEventListener("click", () => present(!F.root.classList.contains("presenting")));
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && F.root.classList.contains("presenting") && !document.querySelector(".drawer.open")) present(false); });
    document.addEventListener("fullscreenchange", () => { if (!document.fullscreenElement && F.root.classList.contains("presenting")) present(false); });
    chooseLayout();
    resetNodes(false);
    caption("Ready", "Pick a sample reply and watch the copilot read it, step by step.");
    if (window.ResizeObserver) new ResizeObserver(() => chooseLayout()).observe(F.stage);
    else window.addEventListener("resize", chooseLayout);
    setInterval(updateControls, 500);
  }

  // ---------------------------------------------------------------- public API for app.js
  window.CopilotFlow = {
    init, begin, push, fail, chase, decision, replay, busy,
    present,
    setMeta(m) {
      F.meta = Object.assign(F.meta, { model: m.model });
      if (m.today) F.today = m.today;
      if (!busy()) resetNodes(true); else reapply();
    },
    setToday(d) { F.today = d; if (!busy()) setNode("chaser", chaserIdle()); },
    setPending(n) {
      F.pending = n || 0;
      if (!busy() && !(F.memo.person && F.memo.person.tone === "ok")) setNode("person", personIdle());
    },
    reset() { stop(); clearReplay(); F.last = null; F.run = null; resetNodes(false); caption("Ready", "Your demo was reset. Pick a sample reply."); updateControls(); },
    redraw() { F.layout = null; chooseLayout(); },
  };
})();
