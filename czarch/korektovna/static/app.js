const state = {
  disputes: [],
  disputeSource: "",
  queue: [],
  queueIdx: 0,
  volumes: [],
  filters: {
    tier: "T1",
    project: "",
    archive: "",
    record_type: "",
    volume_uid: "",
    only_preview: false,
  },
};

const T2_REASON_LABELS = {
  multi_source_diverse: "T2: Shoda různých modelů",
  multi_source_same_model: "T2: Shoda stejného modelu",
  triangulated_majority: "T2: Triangulace většiny osob",
  human_verified: "Ověřeno badatelem",
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function api(url, opts) {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

let toastTimer = null;
function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 4200);
}

function privacyBadge(e) {
  if (e.is_forced_private) {
    return `<span class="pill pill-priv">🔒 Soukromé (ručně)</span>`;
  }
  if (Number(e.is_public_eligible) === 0) {
    return `<span class="pill pill-priv">🔒 Neveřejné (${esc(e.privacy_reason || "lhůta")})</span>`;
  }
  if (e.data_license === "CC-BY-4.0") {
    const attr = (e.attributions || []).join(" | ");
    return `<span class="pill pill-pub" title="${esc(attr || "matriky-index, CC BY 4.0")}">🌐 CC BY 4.0 (matriky-index)</span>`;
  }
  return `<span class="pill pill-pub">🌐 Veřejné (CC0)</span>`;
}

function previewBlock(readingId, caption) {
  const src = `/api/preview?reading_id=${encodeURIComponent(readingId)}`;
  return `
    <div class="preview-wrap">
      <img class="preview-img" src="${src}" alt="výřez" onclick="openZoom('${esc(src)}', '${esc(caption)}')" />
      <div>
        <button type="button" class="btn btn-sm" onclick="openZoom('${esc(src)}', '${esc(caption)}')">🔍 Lupa / Plné rozlišení</button>
      </div>
    </div>
  `;
}

function setupTabs() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    });
  });
}

async function loadStats() {
  const s = await api("/api/stats");
  document.getElementById("dispute-badge").textContent = s.disputes_open;
  document.getElementById("queue-badge").textContent = s.tiers.T1 || 0;
  const syncBtn = document.getElementById("btn-sync-all");
  if (syncBtn && s.sync_available === false) {
    syncBtn.title = "Spusťte server s parametrem --config nebo z kořene czarch";
  }
  const cards = [
    ["Svazků celkem", s.volumes_total],
    ["Navigačních bodů (T0)", s.tiers.T0],
    ["Zápisů v paměti", s.entries_total],
    ["Konsenzus / Ověřeno (T2–T4)", (s.tiers.T2 || 0) + (s.tiers.T3 || 0) + (s.tiers.T4 || 0)],
    ["Sporných čtení", s.disputes_open],
    ["Odfiltrovaných soukromých", s.entries_private_filtered],
    ["Odhad ušetřených dotazů", s.estimated_saved_archive_queries],
  ];
  document.getElementById("stats-grid").innerHTML = cards
    .map(([lbl, val]) => `<div class="stat-card"><div class="stat-val">${esc(val)}</div><div class="stat-lbl">${esc(lbl)}</div></div>`)
    .join("");
}

async function loadFilters() {
  const f = await api("/api/filters");
  const fillSelect = (id, allLabel, items, getVal, getLabel) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = `<option value="">${esc(allLabel)}</option>` + items.map((it) =>
      `<option value="${esc(getVal(it))}">${esc(getLabel(it))}</option>`
    ).join("");
    if ([...sel.options].some((o) => o.value === prev)) sel.value = prev;
  };
  fillSelect("f-project", "Všechny projekty", f.projects || [], (x) => x, (x) => x);
  fillSelect("f-archive", "Všechny archivy", f.archives || [], (x) => x, (x) => x);
  fillSelect("f-rtype", "Všechny druhy", f.record_types || [], (x) => x, (x) => x);
  fillSelect("f-volume", "Všechny svazky", f.volumes || [], (v) => v.volume_uid, (v) => `${v.archive_code}: ${v.label}`);
}

async function loadDisputes() {
  const q = state.disputeSource ? `?source=${encodeURIComponent(state.disputeSource)}` : "";
  const data = await api("/api/disputes" + q);
  state.disputes = data.items || [];
  const root = document.getElementById("disputes-list");
  if (!state.disputes.length) {
    root.innerHTML = `<div class="card">Žádná otevřená sporná čtení. Všechny rozpory jsou vyřešené.</div>`;
    return;
  }
  root.innerHTML = state.disputes.map((e) => {
    const diffs = (e.dispute_details && e.dispute_details.disputes) || [];
    const diffHtml = diffs.map((d) =>
      `<div class="dispute-pill"><strong>${esc(d.field)}:</strong> ${esc(d.project_a)} = <code>${esc(d.value_a)}</code> × ${esc(d.project_b)} = <code>${esc(d.value_b)}</code></div>`
    ).join("");
    const readingsHtml = (e.readings || []).map((r, idx) => `
      <div class="source-box">
        <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <strong>${esc(r.source_project)} (${esc(r.read_method)}${r.model_id ? " · " + esc(r.model_id) : ""})</strong>
          <span class="muted">Q=${Number(r.q_score).toFixed(2)}</span>
        </div>
        <pre>${esc(r.orig_text || r.summary_text || r.cs_text)}</pre>
        ${r.has_preview ? previewBlock(r.reading_id, `${e.title || e.record_type} (${r.source_project})`) : ""}
        <div class="actions-row">
          <button class="btn btn-green" onclick="resolveDispute('${esc(e.entry_uid)}', ${idx}, 'T3')">Schválit tuto variantu (T3)</button>
        </div>
      </div>
    `).join("");

    const privBtnLabel = e.is_forced_private ? "🔓 Vrátit pod pravidla lhůt" : "🔒 Držet soukromě";
    return `
      <div class="card" id="card-${esc(e.entry_uid)}">
        <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;align-items:center;">
          <div>
            <span class="tier tier-DISPUTE">SPOR</span>
            <strong>${esc(e.title || e.record_type)}</strong>
            <span class="muted">· ${esc(e.archival_citation || e.volume_signature)} · čp. ${esc(e.house_number || "–")}</span>
            ${privacyBadge(e)}
          </div>
          <div class="actions-row" style="margin-top:0;">
            <a class="btn btn-sm" href="/api/review-card/${encodeURIComponent(e.entry_uid)}?format=html" target="_blank" rel="noopener">📩 Karta k revizi</a>
            <button class="btn btn-warn btn-sm" onclick="splitDispute('${esc(e.entry_uid)}')" title="Pokud jde o dva různé zápisy omylem spárované k sobě">✂️ Rozdělit (dva různé zápisy)</button>
            <button class="btn btn-sm" onclick="togglePrivacy('${esc(e.entry_uid)}', ${!e.is_forced_private})">${privBtnLabel}</button>
            ${e.permalink ? `<a href="${esc(e.permalink)}" target="_blank" rel="noopener">Otevřít v archivu ↗</a>` : ""}
          </div>
        </div>
        ${diffHtml}
        <div class="diff-grid">${readingsHtml}</div>
        <div>
          <label class="muted">Nebo ručně uprav finální diplomatický přepis:</label>
          <textarea id="edit-${esc(e.entry_uid)}">${esc(e.merged_orig || e.merged_summary || "")}</textarea>
          <div class="actions-row">
            <button class="btn btn-primary" onclick="saveEdited('${esc(e.entry_uid)}', 'T3')">Uložit ruční úpravu (T3)</button>
            <button class="btn btn-gold" onclick="saveEdited('${esc(e.entry_uid)}', 'T4')">Expertní Ground-Truth (T4)</button>
          </div>
        </div>
      </div>
    `;
  }).join("");
}

window.resolveDispute = async function (entryUid, readingIdx, tier) {
  const entry = state.disputes.find((x) => x.entry_uid === entryUid);
  if (!entry || !entry.readings[readingIdx]) return;
  const r = entry.readings[readingIdx];
  await api("/api/verify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      entry_uid: entryUid,
      target_tier: tier,
      reviewer: "korektovna-ui",
      chosen_orig: r.orig_text || r.summary_text || "",
      chosen_cs: r.cs_text || r.summary_text || "",
      chosen_summary: r.summary_text || "",
      note: `Zvolena varianta projektu ${r.source_project}`,
    }),
  });
  showToast(`Spor ${entryUid} schválen na ${tier}.`);
  await refreshAll();
};

window.saveEdited = async function (entryUid, tier) {
  const txt = document.getElementById("edit-" + entryUid)?.value || "";
  await api("/api/verify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      entry_uid: entryUid,
      target_tier: tier,
      reviewer: "korektovna-ui",
      chosen_orig: txt,
      note: "Ruční korektura v Korektovně",
    }),
  });
  showToast(`Ruční úprava uložena jako ${tier}.`);
  await refreshAll();
};

window.splitDispute = async function (entryUid) {
  await api("/api/split", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      entry_uid: entryUid,
      note: "Rozděleno v Korektovně (dva odlišné zápisy na jednom snímku)",
    }),
  });
  showToast("Falešný spor rozdělen na samostatné zápisy.");
  await refreshAll();
};

window.togglePrivacy = async function (entryUid, forcePrivate) {
  await api("/api/privacy", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      entry_uid: entryUid,
      force_private: Boolean(forcePrivate),
      reason: "rucne_soukrome",
    }),
  });
  showToast(forcePrivate ? "Záznam uzamčen jako soukromý." : "Ruční uzávěra soukromí odstraněna.");
  await refreshAll();
};

async function loadQueue() {
  const q = new URLSearchParams({
    tier: state.filters.tier || "T1",
    limit: "100",
  });
  if (state.filters.project) q.set("project", state.filters.project);
  if (state.filters.archive) q.set("archive", state.filters.archive);
  if (state.filters.record_type) q.set("record_type", state.filters.record_type);
  if (state.filters.volume_uid) q.set("volume_uid", state.filters.volume_uid);
  if (state.filters.only_preview) q.set("only_preview", "1");

  const data = await api("/api/review-queue?" + q.toString());
  state.queue = data.items || [];
  if (state.queueIdx >= state.queue.length) state.queueIdx = 0;
  renderQueueCard();
}

function renderQueueCard() {
  const stage = document.getElementById("queue-stage");
  if (!state.queue.length) {
    stage.innerHTML = `<div class="card">Pro zvolené filtry není ve frontě žádný zápis.</div>`;
    return;
  }
  const e = state.queue[state.queueIdx];
  const rWithPreview = (e.readings || []).find((r) => r.has_preview);
  const t2Pill = e.t2_reason ? `<span class="pill pill-reason">${esc(T2_REASON_LABELS[e.t2_reason] || e.t2_reason)}</span>` : "";
  const privBtnLabel = e.is_forced_private ? "🔓 Vrátit pod lhůty" : "🔒 Držet soukromě";
  const projBadge = (e.source_projects || []).map((p) => `<span class="pill">${esc(p)}</span>`).join(" ");

  stage.innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:8px;">
        <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
          <span class="tier tier-${esc(e.final_tier)}">${esc(e.final_tier)} · Q=${Number(e.final_q_score).toFixed(2)}</span>
          ${t2Pill}
          ${privacyBadge(e)}
          ${projBadge}
          <strong>${esc(e.title)}</strong>
          <span class="muted">(${state.queueIdx + 1} / ${state.queue.length})</span>
        </div>
        <div>
          <button class="btn btn-sm" onclick="stepQueue(-1)">← Předchozí (K)</button>
          <button class="btn btn-sm" onclick="stepQueue(1)">Další (J) →</button>
        </div>
      </div>
      <div class="muted">${esc(e.archival_citation || e.volume_signature)} · ${esc(e.settlement)} čp. ${esc(e.house_number || "–")}
        ${e.permalink ? `· <a href="${esc(e.permalink)}" target="_blank" rel="noopener">Archiv ↗</a>` : ""}
      </div>
      ${rWithPreview ? previewBlock(rWithPreview.reading_id, `${e.title || e.record_type} · sn. ${e.scan_index ?? "?"}`) : ""}
      <div style="margin-top:10px;">
        <textarea id="q-orig">${esc(e.merged_orig || e.merged_summary || "")}</textarea>
      </div>
      <div class="actions-row">
        <button class="btn btn-green" onclick="approveQueue('T3')">Potvrdit T3 (A)</button>
        <button class="btn btn-gold" onclick="approveQueue('T4')">Expertní T4 (G)</button>
        <a class="btn btn-sm" href="/api/review-card/${encodeURIComponent(e.entry_uid)}?format=html" target="_blank" rel="noopener">📩 Karta k revizi</a>
        <button class="btn btn-sm" onclick="togglePrivacy('${esc(e.entry_uid)}', ${!e.is_forced_private})">${privBtnLabel}</button>
      </div>
    </div>
  `;
}

window.stepQueue = function (delta) {
  if (!state.queue.length) return;
  state.queueIdx = (state.queueIdx + delta + state.queue.length) % state.queue.length;
  renderQueueCard();
};

window.approveQueue = async function (tier) {
  const e = state.queue[state.queueIdx];
  if (!e) return;
  const orig = document.getElementById("q-orig")?.value || "";
  await api("/api/verify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      entry_uid: e.entry_uid,
      target_tier: tier,
      reviewer: "korektovna-ui",
      chosen_orig: orig,
      chosen_cs: e.merged_cs || "",
      note: "Rychlá korektura",
    }),
  });
  showToast(`Záznam potvrzen na ${tier}.`);
  await refreshAll();
};

async function loadVolumes() {
  const data = await api("/api/volumes");
  state.volumes = data.volumes || [];
  document.getElementById("volumes-list").innerHTML = state.volumes
    .map((v) => `
      <button class="vol-item" onclick="selectVolume('${esc(v.volume_uid)}', this)">
        <strong>${esc(v.archival_citation || v.signature || v.title || v.portal_id)}</strong>
        <small>${esc(v.archive_code)} · ${v.entries_count} zápisů · ${v.landmarks_count} T0 bodů ${v.is_public_eligible ? "" : "· SOUKROMÉ"}</small>
      </button>
    `)
    .join("");
}

window.selectVolume = async function (vuid, btn) {
  document.querySelectorAll(".vol-item").forEach((b) => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  const d = await api("/api/volume/" + encodeURIComponent(vuid));
  const detail = document.getElementById("volume-detail");
  if (!d.found) {
    detail.innerHTML = `<p class="muted">Svazek nenalezen.</p>`;
    return;
  }
  const landmarks = (d.landmarks || []).map((l) =>
    `<li><code>sn. ${esc(l.scan_index ?? "?")}${l.scan_end ? "–" + esc(l.scan_end) : ""}</code> [${esc(l.landmark_type)}] ${esc(l.year_from || "")} ${esc(l.place || "")} ${esc(l.note || "")}</li>`
  ).join("");
  detail.innerHTML = `
    <h2>${esc(d.signature || d.title)}</h2>
    <p class="muted">URI: <code>${esc(d.volume_uid)}</code> ${d.url ? `· <a href="${esc(d.url)}" target="_blank" rel="noopener">Portál archivu ↗</a>` : ""}</p>
    <div class="source-box">
      <strong>Písařský tahák</strong>
      <pre>${esc(d.markdown)}</pre>
    </div>
    <h3 style="margin-top:14px;">Orientační body (T0)</h3>
    <ul>${landmarks || "<li class='muted'>Žádné body T0</li>"}</ul>
  `;
};

function setupSearch() {
  document.getElementById("search-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const q = document.getElementById("search-input").value.trim();
    if (!q) return;
    const data = await api("/api/search?q=" + encodeURIComponent(q));
    const out = document.getElementById("search-results");
    if (!data.results || !data.results.length) {
      out.innerHTML = `<p class="muted">Nenalezeny žádné záznamy.</p>`;
      return;
    }
    out.innerHTML = data.results.map((r) => `
      <div class="source-box" style="margin-bottom:8px;">
        <span class="tier tier-${r.has_dispute ? "DISPUTE" : esc(r.final_tier)}">${r.has_dispute ? "SPOR" : esc(r.final_tier)}</span>
        <strong>${esc(r.title)}</strong>
        <span class="muted">· ${esc(r.archival_citation || r.volume_signature)} · ${esc(r.settlement)} čp. ${esc(r.house_number || "–")}</span>
        <div style="margin-top:4px;">${esc((r.merged_summary || r.merged_cs || r.merged_orig || "").slice(0, 320))}</div>
      </div>
    `).join("");
  });
}

function setupFilters() {
  const bind = (id, key, isCheckbox = false) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("change", () => {
      state.filters[key] = isCheckbox ? el.checked : el.value;
      state.queueIdx = 0;
      loadQueue();
    });
  };
  bind("f-tier", "tier");
  bind("f-project", "project");
  bind("f-archive", "archive");
  bind("f-rtype", "record_type");
  bind("f-volume", "volume_uid");
  bind("f-preview", "only_preview", true);
  const dSrc = document.getElementById("d-source");
  if (dSrc) {
    dSrc.addEventListener("change", () => {
      state.disputeSource = dSrc.value;
      loadDisputes();
    });
  }
}

function setupSyncButton() {
  const btn = document.getElementById("btn-sync-all");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    const oldText = btn.textContent;
    btn.textContent = "⏳ Synchronizuji…";
    try {
      const res = await api("/api/sync-all", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ min_tier: "T1" }),
      });
      const st = res.stats || {};
      showToast(`Synchronizace hotová: ${st.entries_total ?? "?"} zápisů, ${st.disputes_open ?? 0} sporů.`);
      await refreshAll();
    } catch (err) {
      showToast("Chyba synchronizace: " + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  });
}

// Interaktivní Lupa (Zoom + Pan + Vysoký kontrast)
const zoomState = { scale: 1, tx: 0, ty: 0, dragging: false, startX: 0, startY: 0 };

function applyZoomTransform() {
  const img = document.getElementById("zoom-img");
  const pct = document.getElementById("zoom-pct");
  if (!img) return;
  img.style.transform = `translate(${zoomState.tx}px, ${zoomState.ty}px) scale(${zoomState.scale})`;
  if (pct) pct.textContent = `${Math.round(zoomState.scale * 100)} %`;
}

function fitZoomToViewport() {
  const img = document.getElementById("zoom-img");
  const vp = document.getElementById("zoom-viewport");
  if (!img || !vp || !img.naturalWidth || !img.naturalHeight) return;
  const scaleW = (vp.clientWidth - 40) / img.naturalWidth;
  const scaleH = (vp.clientHeight - 40) / img.naturalHeight;
  zoomState.scale = Math.max(0.2, Math.min(2.0, Math.min(scaleW, scaleH)));
  zoomState.tx = 0;
  zoomState.ty = 0;
  applyZoomTransform();
}

window.openZoom = function (src, caption) {
  const modal = document.getElementById("zoom-modal");
  const img = document.getElementById("zoom-img");
  const cap = document.getElementById("zoom-caption");
  if (!modal || !img) return;
  cap.textContent = caption || "Náhled archivního skenu";
  modal.classList.remove("hidden");
  img.onload = () => fitZoomToViewport();
  img.src = src;
  if (img.complete) fitZoomToViewport();
};

function closeZoom() {
  const modal = document.getElementById("zoom-modal");
  if (modal) modal.classList.add("hidden");
}

function setupZoomModal() {
  const modal = document.getElementById("zoom-modal");
  const vp = document.getElementById("zoom-viewport");
  const img = document.getElementById("zoom-img");
  if (!modal || !vp || !img) return;

  document.getElementById("zoom-in")?.addEventListener("click", () => {
    zoomState.scale = Math.min(6, zoomState.scale * 1.25);
    applyZoomTransform();
  });
  document.getElementById("zoom-out")?.addEventListener("click", () => {
    zoomState.scale = Math.max(0.2, zoomState.scale / 1.25);
    applyZoomTransform();
  });
  document.getElementById("zoom-pct")?.addEventListener("click", () => {
    zoomState.scale = 1;
    zoomState.tx = 0;
    zoomState.ty = 0;
    applyZoomTransform();
  });
  document.getElementById("zoom-fit")?.addEventListener("click", fitZoomToViewport);
  document.getElementById("zoom-contrast")?.addEventListener("click", () => {
    img.classList.toggle("high-contrast");
  });
  document.getElementById("zoom-close")?.addEventListener("click", closeZoom);

  vp.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.15 : 1 / 1.15;
    zoomState.scale = Math.max(0.2, Math.min(6, zoomState.scale * factor));
    applyZoomTransform();
  }, { passive: false });

  vp.addEventListener("mousedown", (ev) => {
    if (ev.target === vp) {
      closeZoom();
      return;
    }
    zoomState.dragging = true;
    zoomState.startX = ev.clientX - zoomState.tx;
    zoomState.startY = ev.clientY - zoomState.ty;
    vp.classList.add("dragging");
  });
  window.addEventListener("mousemove", (ev) => {
    if (!zoomState.dragging) return;
    zoomState.tx = ev.clientX - zoomState.startX;
    zoomState.ty = ev.clientY - zoomState.startY;
    applyZoomTransform();
  });
  window.addEventListener("mouseup", () => {
    zoomState.dragging = false;
    vp.classList.remove("dragging");
  });
}

document.addEventListener("keydown", (ev) => {
  const modalOpen = !document.getElementById("zoom-modal")?.classList.contains("hidden");
  if (ev.key === "Escape" && modalOpen) {
    closeZoom();
    return;
  }
  const active = document.getElementById("tab-queue").classList.contains("active");
  if (!active || ["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement.tagName)) return;
  if (ev.key === "j" || ev.key === "J") window.stepQueue(1);
  if (ev.key === "k" || ev.key === "K") window.stepQueue(-1);
  if (ev.key === "a" || ev.key === "A") window.approveQueue("T3");
  if (ev.key === "g" || ev.key === "G") window.approveQueue("T4");
});

async function refreshAll() {
  await Promise.all([loadStats(), loadFilters(), loadDisputes(), loadQueue(), loadVolumes()]);
}

setupTabs();
setupSearch();
setupFilters();
setupSyncButton();
setupZoomModal();
refreshAll();
