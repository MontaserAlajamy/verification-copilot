// Verification Copilot: the "Knowledge graph" section. Vanilla JS, no build step, no network beyond this server.
// Search an institution by any name (English, Arabic, alias, old name, a typo), see the path that explains the
// match, a radial picture of what it connects to, and the lists the chasers ask for. Nothing here changes data.
(function () {
  "use strict";

  const root = document.getElementById("kg");
  if (!root) return;

  const SVG = "http://www.w3.org/2000/svg";
  const EXAMPLES = [
    ["Oasis University", "an old name"], ["جامعة الواحة", "Arabic"], ["Qaraqoram Bridge Univ.", "a spelling variant"],
    ["Crescent University", "two countries"], ["EHC", "an abbreviation"],
  ];
  // case states -> colour (the same deep-sea palette as the chase board)
  const STATE = {
    awaiting_reply: ["#9a6a12", "Awaiting reply"], waiting_auto_reply: ["#5d6a60", "Out of office"],
    needs_documents: ["#1f3a5f", "Needs documents"], needs_consent: ["#1f3a5f", "Needs consent"],
    fee_pending: ["#5b3a8c", "Fee pending"], forwarded: ["#5b3a8c", "Forwarded"],
    ready_for_signoff: ["#2e6b45", "Ready for sign-off"], review_denial: ["#b3261e", "Review denial"],
    needs_person: ["#7a1f2b", "Needs a person"], verified: ["#2e6b45", "Verified"], not_verified: ["#b3261e", "Not verified"],
  };
  const TYPE_COLOR = { Institution: "#1f3a5f", Name: "#1b2420", Country: "#9a6a12", Contact: "#1d5f5a", CertFormat: "#5d6a60" };
  const TYPE_LABEL = { Name: "Name", Country: "Country", Accreditation: "Accreditation", Contact: "Contact", CertFormat: "Certificate format", Case: "Case" };

  // ---------------------------------------------------------------- tiny helpers
  let session = null;
  try { session = localStorage.getItem("eduverify-demo-session"); } catch (e) { /* private mode */ }
  const headers = () => (session ? { "X-Demo-Session": session } : {});
  async function api(path) {
    const r = await fetch(path, { headers: headers() });
    if (!r.ok) {
      let detail = r.status + " " + r.statusText;
      try { const j = await r.json(); detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch (e) { /* not json */ }
      throw new Error(detail);
    }
    return r.json();
  }
  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? "" : v);
    }
    for (const k of kids.flat()) if (k !== null && k !== undefined && k !== false) n.append(k);
    return n;
  }
  const fill = (node, ...kids) => node.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
  function svg(tag, attrs, ...kids) {
    const n = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "text") n.textContent = v; else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
    }
    for (const k of kids) if (k) n.append(k);
    return n;
  }
  const isAr = (t) => /[؀-ۿ]/.test(t || "");
  const bdi = (text, cls) => el("bdi", { dir: "auto", class: cls, text: String(text == null ? "" : text) });
  const clip = (t, n) => (t.length > n ? t.slice(0, Math.max(1, n - 1)) + "…" : t);
  const stateName = (s) => (STATE[s] ? STATE[s][1] : String(s || "").replace(/_/g, " "));
  const stateColor = (s) => (STATE[s] ? STATE[s][0] : "#5d6a60");

  // ---------------------------------------------------------------- the section's own markup
  const q = el("input", { id: "kg-q", type: "search", name: "q", maxlength: "200", dir: "auto", autocomplete: "off",
    placeholder: "Institution name: English, Arabic, old name, abbreviation…", "aria-label": "Institution name" });
  const form = el("form", { class: "kg-search", role: "search", autocomplete: "off" }, q,
    el("button", { type: "submit", class: "btn primary" }, "Find"));
  const examples = el("div", { class: "kg-examples", role: "group", "aria-label": "Try a name" });
  const status = el("p", { class: "status", role: "status", "aria-live": "polite" });
  const banner = el("div", { class: "kg-banner", "aria-live": "polite" });
  const stage = el("div", { class: "kg-stage" });
  const legend = el("div", { class: "kg-legend" });
  const detail = el("p", { class: "kg-detail", "aria-live": "polite", text: "Select a node to see what it is." });
  const profile = el("div", { class: "kg-profile" });
  const lists = el("div", { class: "kg-lists" });
  const minDays = el("input", { id: "kg-days", type: "number", min: "0", max: "365", value: "5", inputmode: "numeric", "aria-label": "Business days" });
  const waitList = el("ul", { class: "rows kg-rows" });
  const slowList = el("ul", { class: "rows kg-rows" });
  const unaccList = el("ul", { class: "rows kg-rows" });

  root.append(
    el("div", { class: "kg-head" },
      el("h2", { id: "kg-h", class: "kg-title" }, "Knowledge graph"),
      el("p", { class: "kg-sub" }, "Which institution is this name? Every name it has used (English, Arabic, aliases, old names), its country, accreditation, contacts and cases, in one map. The code reads it; a person decides what it means.")),
    el("div", { class: "kg-grid" },
      el("div", { class: "card kg-main" }, form, examples, status, banner, stage, legend, detail, profile),
      lists));

  lists.append(
    el("div", { class: "card kg-list-card" },
      el("h3", { class: "sub-h" }, "Waiting more than ", minDays, " business days"),
      el("p", { class: "kg-note" }, "Counted from the last request, in each institution's own working week."), waitList),
    el("div", { class: "card kg-list-card" },
      el("h3", { class: "sub-h" }, "Slow institutions"),
      el("p", { class: "kg-note" }, "Days observed (replies, plus open waits so far) against the institution's usual answer time."), slowList),
    el("div", { class: "card kg-list-card" },
      el("h3", { class: "sub-h" }, "Not accredited, with open cases"),
      el("p", { class: "kg-note" }, "A person looks at these before anything is sent."), unaccList));

  EXAMPLES.forEach(([text, why]) => {
    examples.append(el("button", { type: "button", class: "sample", onclick: () => { q.value = text; search(text); } },
      bdi(text), el("span", { class: "lang", text: why })));
  });

  // ---------------------------------------------------------------- the radial picture
  let last = null; // { center, nodes, edges, profile } of what is drawn
  let drawnMode = "";

  function layout(data, wide) {
    const centre = data.nodes.find((n) => n.id === data.center);
    const edgeOf = (id) => data.edges.find((e) => (e.src === data.center && e.dst === id) || (e.dst === data.center && e.src === id));
    const items = [];
    const take = (type) => data.nodes.filter((n) => n.type === type && n.id !== data.center);
    take("Name").forEach((n) => { const e = edgeOf(n.id); items.push({ n, e, ring: 1, label: (e && e.props.label) || n.label, group: "Name" }); });
    take("Country").forEach((n) => items.push({ n, e: edgeOf(n.id), ring: 1, label: n.label, group: "Country" }));
    take("Accreditation").forEach((n) => items.push({ n, e: edgeOf(n.id), ring: 1, label: n.label, group: "Accreditation" }));
    take("Contact").forEach((n) => { const e = edgeOf(n.id); items.push({ n, e, ring: 1, label: n.props.address || n.label, group: "Contact" }); });
    take("CertFormat").forEach((n) => items.push({ n, e: edgeOf(n.id), ring: 1, label: n.label, group: "CertFormat" }));
    const cases = take("Case").sort((a, b) => a.id.localeCompare(b.id));
    const cap = wide ? 14 : 10;
    cases.slice(0, cap).forEach((n) => items.push({ n, e: edgeOf(n.id), ring: 2, label: n.props.id || n.label, group: "Case" }));
    return { centre, items, more: Math.max(0, cases.length - cap) };
  }

  function nodeStyle(it) {
    const n = it.n;
    if (it.group === "Case") return { fill: stateColor(n.props.status), stroke: "#ffffff" };
    if (it.group === "Accreditation") return { fill: n.props.status === "accredited" ? "#2e6b45" : "#b3261e", stroke: "#ffffff" };
    if (it.group === "Contact") return { fill: it.e && it.e.type === "FORWARDED_TO" ? "#5b3a8c" : TYPE_COLOR.Contact, stroke: "#ffffff" };
    if (it.group === "Name") return { fill: it.e && it.e.props.kind === "old_name" ? "none" : TYPE_COLOR.Name, stroke: it.e && it.e.props.kind === "old_name" ? "#9a6a12" : "#ffffff", dash: it.e && it.e.props.kind === "old_name" };
    return { fill: TYPE_COLOR[it.group] || "#5d6a60", stroke: "#ffffff" };
  }

  function describe(it) {
    const n = it.n, e = it.e, p = (e && e.props) || {};
    const edge = e ? e.type.replace(/_/g, " ").toLowerCase() : "";
    if (it.group === "Name") {
      const kind = { official_en: "official name", official_ar: "official Arabic name", alias: "alias", abbreviation: "abbreviation", old_name: "old name" }[p.kind] || "name";
      const span = p.valid_until ? ", used until " + p.valid_until : p.valid_from ? ", in use since " + p.valid_from : "";
      return "Name · " + it.label + " · " + kind + span;
    }
    if (it.group === "Case") return "Case " + n.props.id + " · " + n.props.holder_en + " · " + stateName(n.props.status) + (n.props.graduation_year ? " · graduated " + n.props.graduation_year : "");
    if (it.group === "Contact") {
      if (e && e.type === "FORWARDED_TO") return "Contact · " + it.label + " · learned from a reply on case " + (p.case_id || "?") + " · not verified, a person confirms it before any use";
      return "Contact · " + it.label + " · " + (p.role || "verification") + " address";
    }
    if (it.group === "CertFormat") return "Certificate numbers look like " + (n.props.example || n.props.pattern) + " (" + n.props.pattern + ")";
    if (it.group === "Accreditation") return "Accreditation · " + n.label;
    return (TYPE_LABEL[it.group] || it.group) + " · " + it.label + (edge ? " · " + edge : "");
  }

  function draw(data, prof) {
    last = { data, prof };
    const w = stage.clientWidth || root.clientWidth || 360;
    const wide = w >= 640;
    drawnMode = wide ? "wide" : "narrow";
    const W = wide ? 760 : 380, H = wide ? 540 : 400;
    const lay = layout(data, wide);
    const cx = W / 2, cy = H / 2;
    const R1 = wide ? 150 : 92, R2 = wide ? 232 : 150;
    const fs = wide ? 12.5 : 11;
    const root_ = svg("svg", { viewBox: "0 0 " + W + " " + H, class: "kg-svg", role: "img",
      "aria-label": "Neighbourhood of " + lay.centre.label + ": " + lay.items.length + " connected items" });
    const ringItems = [1, 2].map((r) => lay.items.filter((i) => i.ring === r));
    const place = (list, R, off) => list.forEach((it, i) => {
      const a = -Math.PI / 2 + off + (i / Math.max(1, list.length)) * Math.PI * 2;
      it.x = cx + Math.cos(a) * R; it.y = cy + Math.sin(a) * R; it.a = a;
    });
    place(ringItems[0], R1, 0);
    place(ringItems[1], R2, Math.PI / Math.max(2, ringItems[1].length));
    // rings and spokes
    root_.append(svg("circle", { cx, cy, r: R1, class: "kg-ring" }));
    if (ringItems[1].length) root_.append(svg("circle", { cx, cy, r: R2, class: "kg-ring" }));
    lay.items.forEach((it) => {
      // a case hangs from the institution; the spoke runs through the inner ring gap
      root_.append(svg("line", { x1: cx, y1: cy, x2: it.x, y2: it.y, class: "kg-edge" + (it.e && it.e.type === "FORWARDED_TO" ? " learned" : "") },
        svg("title", { text: it.e ? it.e.type : "" })));
    });
    // centre
    const cname = lay.centre.label;
    root_.append(svg("circle", { cx, cy, r: wide ? 46 : 36, fill: TYPE_COLOR.Institution, class: "kg-centre" }));
    const lines = wrap(cname, wide ? 15 : 12, 3);
    lines.forEach((ln, i) => root_.append(svg("text", { x: cx, y: cy + (i - (lines.length - 1) / 2) * (fs + 1) + 4, "text-anchor": "middle", class: "kg-centre-t", "font-size": fs, text: ln })));
    // nodes
    lay.items.forEach((it, idx) => {
      it.idx = idx + 1;
      const st = nodeStyle(it);
      const g = svg("g", { class: "kg-node", tabindex: "0", role: "button", "aria-label": describe(it), "data-id": it.n.id,
        onclick: () => pick(it, g), onkeydown: (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); pick(it, g); } } });
      const r = wide ? 10 : 12;
      g.append(svg("circle", { cx: it.x, cy: it.y, r, fill: st.fill, stroke: st.dash ? st.stroke : st.stroke, "stroke-width": st.dash ? 2 : 2, "stroke-dasharray": st.dash ? "3 2" : null, class: "kg-dot" }));
      if (wide) {
        const right = Math.cos(it.a) >= -0.15;
        const room = Math.floor(((right ? W - it.x : it.x) - 18) / (fs * 0.56));
        const t = svg("text", { x: it.x + (right ? 15 : -15), y: it.y + 4, "text-anchor": right ? "start" : "end", "font-size": fs, class: "kg-label", direction: "ltr", text: clip(it.label, Math.max(8, room)) });
        g.append(t);
      } else {
        g.append(svg("text", { x: it.x, y: it.y + 4, "text-anchor": "middle", "font-size": 10.5, class: "kg-num", text: String(it.idx) }));
      }
      root_.append(g);
    });
    if (lay.more) root_.append(svg("text", { x: W - 8, y: H - 8, "text-anchor": "end", "font-size": 11.5, class: "kg-label", text: "+" + lay.more + " more cases" }));
    stage.replaceChildren(root_);

    // legend: node colours, and (narrow) the numbered list the dots stand for
    const keys = [["Institution", TYPE_COLOR.Institution], ["Name", TYPE_COLOR.Name], ["Old name", "#9a6a12", true], ["Country", TYPE_COLOR.Country], ["Accredited", "#2e6b45"], ["Not accredited", "#b3261e"], ["Contact", TYPE_COLOR.Contact], ["Learned contact", "#5b3a8c"]];
    const seen = [...new Set(lay.items.filter((i) => i.group === "Case").map((i) => i.n.props.status))];
    fill(legend,
      el("ul", { class: "kg-keys", "aria-label": "Legend" },
        ...keys.map(([t, c, d]) => el("li", {}, el("i", { class: "kg-sw" + (d ? " dash" : ""), style: d ? "border-color:" + c : "background:" + c }), t)),
        ...seen.map((s) => el("li", {}, el("i", { class: "kg-sw", style: "background:" + stateColor(s) }), "Case: " + stateName(s)))),
      wide ? null : el("ol", { class: "kg-numbered", "aria-label": "Nodes in the picture" },
        ...lay.items.map((it) => el("li", { value: it.idx }, el("button", { type: "button", class: "kg-numbtn", onclick: () => pick(it, stage.querySelector('[data-id="' + CSS.escape(it.n.id) + '"]')) },
          el("b", { text: TYPE_LABEL[it.group] || it.group }), " ", bdi(it.label))))));
    detail.textContent = "Select a node to see what it is.";
    drawProfile(prof);
  }

  function wrap(text, width, maxLines) {
    const words = text.split(/\s+/), lines = [];
    let cur = "";
    words.forEach((w) => { if ((cur + " " + w).trim().length > width && cur) { lines.push(cur); cur = w; } else cur = (cur + " " + w).trim(); });
    if (cur) lines.push(cur);
    if (lines.length > maxLines) { const keep = lines.slice(0, maxLines); keep[maxLines - 1] = clip(lines.slice(maxLines - 1).join(" "), width); return keep; }
    return lines;
  }

  function pick(it, g) {
    stage.querySelectorAll(".kg-node.on").forEach((x) => x.classList.remove("on"));
    if (g) g.classList.add("on");
    detail.textContent = describe(it);
    detail.setAttribute("dir", isAr(it.label) ? "rtl" : "auto");
  }

  // ---------------------------------------------------------------- the written profile
  function drawProfile(p) {
    const i = p.institution;
    const names = p.names.map((n) => {
      const kind = { official_en: "official", official_ar: "official Arabic", alias: "alias", abbreviation: "abbreviation", old_name: "old name" }[n.kind] || n.kind;
      const span = n.valid_until ? " until " + n.valid_until : n.valid_from ? " since " + n.valid_from : "";
      return el("li", {}, bdi(n.label), " ", el("span", { class: "chip " + (n.kind === "old_name" ? "wait" : "sky"), text: kind + span }));
    });
    const contacts = p.contacts.map((c) => el("li", {}, el("code", { dir: "ltr", text: c.address }), " ",
      el("span", { class: "chip " + (c.learned ? "risk" : "sky"), text: c.learned ? "learned from " + (c.case_id || "a reply") + ", unverified" : c.role })));
    const cases = p.cases.map((c) => el("li", { class: "kg-case" }, el("code", { text: c.case_id }), " ", bdi(c.holder_en), " ",
      el("span", { class: "chip", style: "color:" + stateColor(c.status) + ";border-color:" + stateColor(c.status), text: stateName(c.status) }),
      c.business_days_waiting != null ? el("span", { class: "kg-days", text: c.business_days_waiting + " business days waiting" }) : null));
    const r = p.reply;
    const meter = (r.avg_observed_days != null) ? el("div", { class: "kg-meter", role: "img",
      "aria-label": "Observed " + r.avg_observed_days + " days against a typical " + r.typical_response_days },
      el("span", { class: "kg-bar typ", style: "width:" + Math.min(100, (r.typical_response_days / Math.max(r.typical_response_days, r.avg_observed_days)) * 100) + "%" }),
      el("span", { class: "kg-bar obs" + (r.slow ? " slow" : ""), style: "width:" + Math.min(100, (r.avg_observed_days / Math.max(r.typical_response_days, r.avg_observed_days)) * 100) + "%" })) : null;
    const reply = r.avg_observed_days == null ? "No replies measured and nothing open yet."
      : (r.avg_reply_days != null ? "Replies take " + r.avg_reply_days + " business days on average (" + r.replies_measured + " measured). " : "No reply measured yet. ") +
        (r.open_waiting ? r.open_waiting + " open, waiting " + r.avg_open_wait_days + " on average. " : "") +
        "Typical for this institution: " + r.typical_response_days + ". " + (r.slow ? "Slower than usual (" + r.ratio_to_typical + "×)." : "Within its usual time.");
    profile.replaceChildren(
      el("div", { class: "kg-prof-head" }, el("h3", { class: "kg-inst" }, bdi(i.name_en), i.name_ar ? el("span", { class: "ar kg-inst-ar", dir: "rtl", lang: "ar", text: i.name_ar }) : null),
        el("span", { class: "chip", text: i.country }),
        el("span", { class: "chip " + (i.accredited ? "ok" : "risk"), text: i.accredited ? "Accredited" : "Not accredited" }),
        p.cert_format ? el("span", { class: "chip sky", title: p.cert_format.pattern, text: "certificates like " + p.cert_format.example }) : null),
      el("div", { class: "kg-cols" },
        el("section", {}, el("h4", {}, "Names"), el("ul", { class: "kg-ul" }, ...names)),
        el("section", {}, el("h4", {}, "Contacts"), el("ul", { class: "kg-ul" }, ...contacts),
          el("h4", {}, "Answer time"), el("p", { class: "kg-reply", text: reply }), meter),
        el("section", {}, el("h4", {}, "Cases (" + p.cases.length + ")"), p.cases.length ? el("ul", { class: "kg-ul" }, ...cases) : el("p", { class: "empty", text: "No cases." }))));
  }

  // ---------------------------------------------------------------- flows
  let token = 0;
  async function open(id, resolution) {
    const my = ++token;
    status.className = "status"; status.textContent = "Loading…";
    try {
      const [prof, nb] = await Promise.all([api("v1/kg/institutions/" + encodeURIComponent(id)), api("v1/kg/neighbours/" + encodeURIComponent("inst:" + id) + "?limit=70")]);
      if (my !== token) return;
      status.textContent = "";
      showBanner(resolution, prof);
      draw(nb, prof);
    } catch (e) { if (my === token) fail(e); }
  }

  function fail(e) { status.className = "status error"; status.textContent = "Could not load: " + e.message; }

  function showBanner(res, prof) {
    if (!res) { banner.replaceChildren(); banner.className = "kg-banner"; return; }
    banner.className = "kg-banner " + res.status;
    const words = { resolved: "Resolved", ambiguous: "Ambiguous: a person decides", unresolved: "Not sure: a person decides" }[res.status];
    const path = res.path && res.path.length ? el("ol", { class: "kg-path", "aria-label": "Path that explains the match" },
      ...res.path.map((s) => el("li", {}, bdi(s.from.label, "kg-pn"), el("span", { class: "kg-arrow" }, " ", el("small", { text: s.reverse ? s.note || s.edge : s.edge.replace(/_/g, " ") }), " →"), " ", bdi(s.to.label, "kg-pn")))) : null;
    fill(banner,
      el("p", { class: "kg-verdict" }, el("strong", { text: words }), res.status === "resolved" ? el("span", { class: "chip ok", text: "confidence " + Math.round(res.confidence * 100) + "%" }) : null,
        res.kind === "old_name" && res.valid_until ? el("span", { class: "chip wait", text: "former name, until " + res.valid_until }) : null),
      path, res.status !== "resolved" ? el("p", { class: "kg-why", text: res.explanation }) : null);
    if (res.status !== "resolved" && res.candidates && res.candidates.length) {
      banner.append(el("div", { class: "kg-cands", role: "group", "aria-label": "Closest institutions" }, ...res.candidates.map((c) =>
        el("button", { type: "button", class: "sample", onclick: () => open(c.institution_id, null) }, bdi(c.name), el("span", { class: "lang", text: c.country + " · " + Math.round(c.score * 100) + "%" })))));
    }
  }

  async function search(text) {
    text = (text || "").trim();
    if (!text) return;
    const my = ++token;
    status.className = "status"; status.textContent = "Looking…";
    try {
      const res = await api("v1/kg/search?q=" + encodeURIComponent(text));
      if (my !== token) return;
      if (res.institution_id) { token = my - 1; await open(res.institution_id, res); return; }
      status.textContent = "";
      showBanner(res, null);
      stage.replaceChildren(); legend.replaceChildren(); profile.replaceChildren();
      detail.textContent = "No single institution to draw: pick one of the closest above, or refine the name.";
      last = null;
    } catch (e) { if (my === token) fail(e); }
  }

  form.addEventListener("submit", (ev) => { ev.preventDefault(); search(q.value); });

  // ---------------------------------------------------------------- the lists
  function row(main, sub, chip, onclick) {
    const b = el("button", { type: "button", class: "kg-rowbtn", onclick }, el("span", { class: "kg-rowmain" }, main), sub ? el("span", { class: "kg-rowsub" }, sub) : null, chip);
    return el("li", { class: "irow kg-row" }, b);
  }
  const go = (id) => () => { q.value = ""; open(id, null); root.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); };

  async function loadWaiting() {
    const n = Math.max(0, Math.min(365, parseInt(minDays.value, 10) || 0));
    try {
      const d = await api("v1/kg/waiting?min_days=" + n);
      waitList.replaceChildren(...(d.cases.length ? d.cases.slice(0, 12).map((c) =>
        row([el("code", { text: c.case_id }), " ", bdi(c.holder_en)], [bdi(c.institution), " · " + c.country],
          el("span", { class: "chip wait", text: c.business_days_waiting + " d" }), go(c.institution_id))) : [el("li", { class: "empty", text: "None: nothing has waited that long." })]));
      if (d.count > 12) waitList.append(el("li", { class: "empty", text: "+" + (d.count - 12) + " more" }));
    } catch (e) { waitList.replaceChildren(el("li", { class: "empty", text: "Could not load: " + e.message })); }
  }
  async function loadSlow() {
    try {
      const d = await api("v1/kg/slow");
      slowList.replaceChildren(...(d.institutions.length ? d.institutions.slice(0, 8).map((s) =>
        row(bdi(s.name), s.country + " · typical " + s.typical_response_days + " d, observed " + s.avg_observed_days + " d",
          el("span", { class: "chip risk", text: s.ratio_to_typical + "×" }), go(s.institution_id))) : [el("li", { class: "empty", text: "None is slower than usual." })]));
    } catch (e) { slowList.replaceChildren(el("li", { class: "empty", text: "Could not load: " + e.message })); }
  }
  async function loadUnaccredited() {
    try {
      const d = await api("v1/kg/unaccredited-open");
      unaccList.replaceChildren(...(d.institutions.length ? d.institutions.map((u) =>
        row(bdi(u.name), u.country + " · " + u.open_cases.map((c) => c.case_id).join(", "),
          el("span", { class: "chip red", text: u.open_cases.length + " open" }), go(u.institution_id))) : [el("li", { class: "empty", text: "None." })]));
    } catch (e) { unaccList.replaceChildren(el("li", { class: "empty", text: "Could not load: " + e.message })); }
  }
  let dayTimer = null;
  minDays.addEventListener("input", () => { clearTimeout(dayTimer); dayTimer = setTimeout(loadWaiting, 250); });

  // redraw when the screen changes between phone and desktop layout; refresh the lists when the chase board moves
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const mode = (stage.clientWidth || root.clientWidth) >= 640 ? "wide" : "narrow";
      if (last && mode !== drawnMode) draw(last.data, last.prof);
    }, 150);
  });
  document.addEventListener("click", (ev) => {  // the chase board moved the clock or reset the demo: the lists change
    if (ev.target.closest && ev.target.closest("[data-advance], #reset")) setTimeout(() => window.CopilotKG.refresh(), 900);
  });
  window.CopilotKG = { refresh() { loadWaiting(); loadSlow(); loadUnaccredited(); }, open: (id) => open(id, null), search };

  q.value = EXAMPLES[0][0];
  search(EXAMPLES[0][0]);
  loadWaiting(); loadSlow(); loadUnaccredited();
})();
