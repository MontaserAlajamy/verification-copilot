// Verification Copilot: the "Documents" section of the case drawer (milestone 3). Vanilla JS, no build step.
// The vision model reads the document, code resolves the institution and checks it against the case.
// The answer is "consistent with the case" or "needs a person": never "verified" (only a person verifies).
(function () {
  "use strict";

  const FIELD = {
    holder_name: "Holder name", institution: "Institution", degree: "Degree", major: "Major",
    graduation_year: "Graduation year", certificate_number: "Certificate no.", issue_date: "Issue date", gpa: "GPA",
    enrolment_start_year: "Enrolment start", enrolment_end_year: "Enrolment end",
  };
  const EXTRA = ["issue_date", "gpa", "enrolment_start_year", "enrolment_end_year"];
  const CONF_OF = { holder_name: null, institution: "institution_name_printed" };
  const FLAG = {
    name_mismatch: "Name differs", not_matching_case: "Not this case", impossible_dates: "Impossible dates",
    cert_number_format: "Certificate no. format", unaccredited_institution: "Not accredited",
    institution_unresolved: "Institution unknown", low_confidence_fields: "A person must read",
    instructions_on_document: "Instructions on the document", unreadable_document: "Unreadable",
    certificate_number_differs: "Certificate no. differs", institution_differs: "Institution differs",
    year_differs: "Year differs", name_script_differs: "Name differs in one script",
  };
  const STAGES = [
    ["doc", "Document", "upload"], ["vision", "Vision model", "reads the fields"],
    ["resolve", "Institution resolver", "code"], ["checks", "Checks", "code"], ["person", "Person", "signs off"],
  ];

  let h = null; // helpers from app.js: el, api, headers, parseSSE, isArabic, setBusy
  const isAr = (t) => /[؀-ۿ]/.test(String(t == null ? "" : t));
  const show = (v) => (v === null || v === undefined || v === "" ? "—" : String(v));
  function val(v, cls) {
    const s = show(v);
    return h.el("span", { class: "v" + (cls ? " " + cls : "") + (s === "—" ? " none" : ""), dir: isAr(s) ? "rtl" : "auto", lang: isAr(s) ? "ar" : null, text: s });
  }

  // ---------------------------------------------------------------- the live mini flow
  function flowView() {
    const nodes = {};
    const list = h.el("ol", { class: "dflow", "aria-label": "Document flow" });
    STAGES.forEach(([k, name, sub]) => {
      const fields = k === "vision" ? h.el("ul", { class: "dfields", "aria-live": "polite" }) : null;
      const li = h.el("li", { class: "dnode", "data-k": k }, h.el("span", { class: "dn-name", text: name }), h.el("span", { class: "dn-sub", text: sub }), fields);
      nodes[k] = { li, fields, sub: li.querySelector(".dn-sub") };
      list.append(li);
    });
    function set(k, state, sub) {
      const n = nodes[k];
      n.li.classList.remove("active", "done", "pink", "green");
      if (state) state.split(" ").forEach((s) => n.li.classList.add(s));
      if (sub !== undefined) n.sub.textContent = sub;
    }
    function field(name, value, conf) {
      const label = { holder_name_en: "name", holder_name_ar: "الاسم", institution_name_printed: "institution", certificate_number: "cert no.",
        graduation_year: "year", enrolment_start_year: "start", enrolment_end_year: "end", issue_date: "issued" }[name] || name.replace(/_/g, " ");
      nodes.vision.fields.append(h.el("li", { class: "c-" + (conf || "none") }, h.el("span", { class: "fk", text: label }), " ", val(value)));
    }
    return { root: list, set, field };
  }

  // ---------------------------------------------------------------- the result
  function mark(m) {
    if (m === true) return h.el("span", { class: "m ok", title: "matches the case", "aria-label": "matches", text: "✓" });
    if (m === false) return h.el("span", { class: "m no", title: "differs from the case", "aria-label": "differs", text: "✗" });
    return h.el("span", { class: "m na", title: "not compared", "aria-label": "not compared", text: "–" });
  }
  function confChip(c) {
    return c ? h.el("span", { class: "conf c-" + c, title: "model confidence", text: c }) : "";
  }

  function result(doc, opts) {
    const ck = doc.checks || {}, ex = (doc.extracted && doc.extracted.fields) || ck.extracted || {};
    const conf = ex.confidence || {};
    const wrap = h.el("section", { class: "docres", "aria-label": "What the document says" });
    const ok = doc.decision === "consistent_with_case";
    wrap.append(h.el("p", { class: "decision " + (ok ? "good" : "bad"), role: "status" },
      h.el("strong", { text: ok ? "Consistent with the case" : "Needs a person" }),
      h.el("span", { text: ok ? " · a person signs off; nothing is marked verified by the AI" : " · " + (ck.decision_reason || "") })));

    const img = h.el("img", { src: doc.image_url, alt: "The document as uploaded (synthetic specimen)", loading: "lazy" });
    const fig = h.el("figure", { class: "docimg" }, h.el("button", { type: "button", class: "zoom", "aria-label": "Zoom the document", title: "Click to zoom" }, img),
      h.el("figcaption", { text: (doc.filename || "") + (doc.sample_id ? " · sample" : "") }));
    fig.querySelector(".zoom").addEventListener("click", () => zoom(doc.image_url));

    const tbl = h.el("table", { class: "cmp" }, h.el("thead", {}, h.el("tr", {},
      h.el("th", { scope: "col", text: "Field" }), h.el("th", { scope: "col", text: "On the document" }),
      h.el("th", { scope: "col", text: "In the case record" }), h.el("th", { scope: "col", text: "Match" }))));
    const body = h.el("tbody");
    (ck.comparisons || []).forEach((c) => {
      let docv = c.document;
      const key = c.field in CONF_OF ? CONF_OF[c.field] : c.field;
      let cf = c.confidence || (key && conf[key]);
      if (c.field === "holder_name") {
        docv = [ex.holder_name_en, ex.holder_name_ar].filter(Boolean);
      }
      const cell = h.el("td", { class: "docv" });
      if (Array.isArray(docv)) { if (!docv.length) cell.append(val(null)); docv.forEach((d) => cell.append(val(d))); } else cell.append(val(docv));
      cell.append(confChip(cf));
      const caseCell = h.el("td", {});
      String(c.case == null ? "" : c.case).split(" / ").forEach((p) => caseCell.append(val(p || null)));
      const tr = h.el("tr", { class: c.match === false ? "bad" : c.match === true ? "good" : "" },
        h.el("th", { scope: "row", text: FIELD[c.field] || c.field }), cell, caseCell, h.el("td", { class: "mc" }, mark(c.match)));
      if (c.note) tr.title = c.note;
      body.append(tr);
    });
    EXTRA.forEach((k) => {
      if (ex[k] === null || ex[k] === undefined) return;
      body.append(h.el("tr", {}, h.el("th", { scope: "row", text: FIELD[k] }), h.el("td", { class: "docv" }, val(ex[k]), confChip(conf[k])),
        h.el("td", {}, val(null)), h.el("td", { class: "mc" }, mark(null))));
    });
    tbl.append(body);

    const side = h.el("div", { class: "docside" });
    const ri = ck.resolved_institution;
    side.append(h.el("p", { class: "inst" }, h.el("span", { class: "k", text: "Institution (code): " }),
      ri ? h.el("span", {}, ri.name_en, " · ", h.el("bdi", { dir: "rtl", lang: "ar", text: ri.name_ar || "" }), h.el("span", { class: "chip " + (ri.accredited ? "ok" : "risk"), text: ri.accredited ? "accredited" : "not accredited" }),
        h.el("span", { class: "muted", text: " matched the " + ri.kind + " (" + Number(ri.score).toFixed(2) + ")" }))
        : h.el("span", { class: "muted", text: "not resolved: " + ((ck.resolution && ck.resolution.reason) || "no name read") })));
    const flags = ck.flags || [];
    if (flags.length) {
      side.append(h.el("ul", { class: "flags", "aria-label": "Red flags" }, ...flags.map((f) =>
        h.el("li", {}, h.el("span", { class: "chip risk", text: FLAG[f.type] || f.type.replace(/_/g, " ") }), " ", h.el("bdi", { dir: "auto", text: f.reason })))));
    } else side.append(h.el("p", { class: "noflags", text: "No red flags from the checks." }));
    side.append(tbl);
    const meta = [doc.model, doc.latency_ms ? (doc.latency_ms / 1000).toFixed(1) + " s" : "", doc.tokens ? doc.tokens.in + " + " + doc.tokens.out + " tokens" : ""].filter(Boolean).join(" · ");
    side.append(h.el("p", { class: "dmeta", text: "Read by " + meta + ". Checks by code. Only a person verifies a degree." }));
    wrap.append(h.el("div", { class: "docgrid" }, fig, side));
    if (opts && opts.older) wrap.classList.add("older");
    return wrap;
  }

  // ---------------------------------------------------------------- zoom
  function zoom(src) {
    const img = h.el("img", { src, alt: "The document, full size" });
    const close = h.el("button", { type: "button", class: "ctl zclose", "aria-label": "Close the zoom", text: "Close" });
    const box = h.el("div", { class: "zoombox", role: "dialog", "aria-modal": "true", "aria-label": "Document, full size" }, close, h.el("div", { class: "zscroll" }, img));
    const done = () => { box.remove(); document.removeEventListener("keydown", esc, true); };
    const esc = (e) => { if (e.key === "Escape") { e.stopPropagation(); e.preventDefault(); done(); } };
    close.addEventListener("click", done);
    box.addEventListener("click", (e) => { if (e.target === box) done(); });
    img.addEventListener("click", () => img.classList.toggle("big"));
    document.addEventListener("keydown", esc, true);
    document.body.append(box);
    close.focus();
  }

  // ---------------------------------------------------------------- run one document through the stream
  async function run(caseId, form, area, onDone) {
    const fv = flowView();
    const live = h.el("div", { class: "dlive" }, fv.root);
    const status = h.el("p", { class: "status", role: "status", "aria-live": "polite" });
    area.replaceChildren(live, status);
    fv.set("doc", "active", "uploading…");
    let final = null;
    try {
      const r = await fetch("v1/cases/" + encodeURIComponent(caseId) + "/documents/stream", { method: "POST", headers: h.headers(), body: form });
      if (!r.ok) {
        let d = r.status + " " + r.statusText;
        try { const j = await r.json(); d = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch (e) { /* not json */ }
        throw new Error(d);
      }
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "", failure = null;
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf = h.parseSSE(buf + dec.decode(value, { stream: true }), (ev) => {
          if (ev.type === "upload") fv.set("doc", "done", ev.sample_id ? "sample " + ev.sample_id : Math.round(ev.size / 1024) + " KB");
          else if (ev.type === "extract_start") { fv.set("vision", "active", "reading…"); status.textContent = "The vision model is reading the document…"; }
          else if (ev.type === "field") fv.field(ev.name, ev.value, ev.confidence);
          else if (ev.type === "extract") fv.set("vision", ev.ok ? "done" : "pink", ev.ok ? (ev.latency_ms / 1000).toFixed(1) + " s" : "no valid reading");
          else if (ev.type === "resolve") { const i = ev.institution; fv.set("resolve", i ? "done" + (i.accredited ? "" : " pink") : "pink", i ? i.name_en : "not resolved"); }
          else if (ev.type === "checks") { const n = (ev.flags || []).length; fv.set("checks", n ? "pink" : "done green", n ? n + " flag" + (n > 1 ? "s" : "") : "no flags"); }
          else if (ev.type === "decision") {
            const ok = ev.decision === "consistent_with_case";
            fv.set("person", ok ? "green" : "pink", ok ? "signs off" : "must check");
            final = ev.result;
          } else if (ev.type === "error") failure = ev.detail;
        });
      }
      if (failure) throw new Error(failure);
      if (!final) throw new Error("The stream ended without a result.");
      status.textContent = "";
      area.append(result(final));
      if (onDone) onDone(final);
    } catch (e) {
      status.textContent = e.message;
      status.classList.add("error");
    }
  }

  // ---------------------------------------------------------------- the section
  async function section(c) {
    const box = h.el("section", { class: "docs", "aria-labelledby": "docs-h-" + c.case_id });
    box.append(h.el("h3", { class: "sec", id: "docs-h-" + c.case_id, text: "Documents" }));
    box.append(h.el("p", { class: "dnote", text: "A vision model reads the certificate or transcript; code resolves the institution and checks every field against this case. Only a person verifies a degree." }));
    const ctl = h.el("div", { class: "dctl" });
    const area = h.el("div", { class: "darea" });
    box.append(ctl, area);

    const input = h.el("input", { type: "file", accept: ".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf", class: "sr-only", id: "doc-file-" + c.case_id });
    const up = h.el("label", { class: "btn", for: input.id, tabindex: "0", role: "button", text: "Upload a document" });
    up.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
    const busy = (on) => { ctl.querySelectorAll("button").forEach((b) => (b.disabled = on)); up.classList.toggle("disabled", on); input.disabled = on; };
    const go = async (form) => { busy(true); await run(c.case_id, form, area, () => { const older = box.querySelector(".dprev"); if (older) older.remove(); }); busy(false); };
    input.addEventListener("change", () => {
      const f = input.files && input.files[0];
      if (!f) return;
      if (f.size > 8 * 1024 * 1024) { area.replaceChildren(h.el("p", { class: "status error", text: "The file is larger than 8 MB." })); return; }
      const fd = new FormData(); fd.append("file", f, f.name); input.value = ""; go(fd);
    });

    let samples = [];
    try { samples = await h.api("v1/documents/samples?case_id=" + encodeURIComponent(c.case_id)); } catch (e) { /* upload still works */ }
    const own = samples.filter((s) => s.case_id === c.case_id);
    const pick = own.length ? own.slice(0, 3) : samples.filter((s) => s.case_id !== c.case_id).slice(0, 2);
    const row = h.el("div", { class: "dsamples", role: "group", "aria-label": "Try a sample document" });
    pick.forEach((s) => {
      const b = h.el("button", { type: "button", class: "dsample" + (s.tone ? " " + s.tone : "") },
        h.el("img", { src: s.thumb_url, alt: "", loading: "lazy" }), h.el("span", { class: "ds-t", text: s.title }),
        s.case_id !== c.case_id ? h.el("span", { class: "ds-o", text: "belongs to " + s.case_id }) : null);
      b.addEventListener("click", () => { const fd = new FormData(); fd.append("sample_id", s.doc_id); go(fd); });
      row.append(b);
    });
    ctl.append(h.el("p", { class: "dlabel", text: "Try a sample document" + (own.length ? "" : " (this case has none of its own)") }));
    if (!own.length && pick.length) ctl.append(h.el("p", { class: "dhint", text: "These belong to other cases: a good test, the checks should say “not this case”." }));
    if (pick.length) ctl.append(row); else ctl.append(h.el("p", { class: "dhint", text: "No sample documents on this server." }));
    ctl.append(h.el("div", { class: "dup" }, up, input, h.el("span", { class: "dhint", text: "JPG, PNG or PDF (first page), up to 8 MB. Synthetic documents only." })));

    const docs = (c.documents || []).slice().reverse();
    if (docs.length) {
      area.append(result(docs[0]));
      if (docs.length > 1) {
        const prev = h.el("details", { class: "dprev" }, h.el("summary", { text: "Earlier documents (" + (docs.length - 1) + ")" }));
        docs.slice(1).forEach((d) => prev.append(result(d, { older: true })));
        box.append(prev);
      }
    }
    return box;
  }

  window.CopilotDocs = { init: (helpers) => { h = helpers; }, section };
})();
