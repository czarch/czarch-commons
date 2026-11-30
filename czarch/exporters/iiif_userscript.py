"""Export IIIF Presentation v3 AnnotationPage JSON-LD a generátor prohlížečového Userscriptu."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from ..util import safe_write_text, slugify


def export_iiif_annotations(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje W3C / IIIF Presentation v3 `AnnotationPage` JSON-LD soubory po svazcích."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    rows = db.conn.execute(
        """SELECT c.*, v.archive_code, v.signature, v.title AS vol_title, v.url AS vol_url
           FROM consensus_entries c
           JOIN volumes v ON c.volume_uid = v.volume_uid
           WHERE c.is_public_eligible = 1
           ORDER BY v.archive_code, c.volume_uid, COALESCE(c.scan_index, 999999), c.entry_uid"""
    ).fetchall()

    by_vol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if (row["archive_code"] or "local") in excl:
            continue
        by_vol[row["volume_uid"]].append(dict(row))

    pages_written = 0
    ann_written = 0

    for vuid, entries in by_vol.items():
        first = entries[0]
        arch = first["archive_code"]
        vol_slug = slugify(f"{first['signature'] or first['vol_title']}_{vuid.split(':')[-1]}")[:64]
        items: list[dict[str, Any]] = []

        for e in entries:
            box = json.loads(e["crop_box_json"]) if e.get("crop_box_json") else [0.02, 0.02, 0.98, 0.95]
            x_pct = round(box[0] * 100.0, 2)
            y_pct = round(box[1] * 100.0, 2)
            w_pct = round((box[2] - box[0]) * 100.0, 2)
            h_pct = round((box[3] - box[1]) * 100.0, 2)
            target = f"{e['scan_uid']}#xywh=percent:{x_pct},{y_pct},{w_pct},{h_pct}"

            bodies: list[dict[str, Any]] = []
            if e.get("merged_orig"):
                bodies.append({"type": "TextualBody", "value": e["merged_orig"], "format": "text/plain", "purpose": "transcribing"})
            if e.get("merged_cs") or e.get("merged_summary"):
                bodies.append(
                    {
                        "type": "TextualBody",
                        "value": e["merged_cs"] or e["merged_summary"],
                        "format": "text/plain",
                        "language": "cs",
                        "purpose": "translating",
                    }
                )
            if not bodies:
                continue

            items.append(
                {
                    "id": f"urn:czarch:annotation:{e['entry_uid']}",
                    "type": "Annotation",
                    "motivation": "transcribing",
                    "target": target,
                    "body": bodies,
                    "czarch": {
                        "entry_uid": e["entry_uid"],
                        "scan_index": e["scan_index"],
                        "record_type": e["record_type"],
                        "tier": e["final_tier"],
                        "q_score": e["final_q_score"],
                        "has_dispute": bool(e["has_dispute"]),
                        "permalink": e["permalink"] or first["vol_url"],
                    },
                }
            )
            ann_written += 1

        if not items:
            continue

        doc = {
            "@context": "http://iiif.io/api/presentation/3/context.json",
            "id": f"urn:czarch:annotations:{vuid}",
            "type": "AnnotationPage",
            "label": {"cs": [first["signature"] or first["vol_title"] or vuid]},
            "license": "https://creativecommons.org/publicdomain/zero/1.0/",
            "items": items,
        }
        safe_write_text(base / arch / f"{vol_slug}.iiif.json", json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        pages_written += 1

    return {"annotation_pages": pages_written, "annotations": ann_written}


def generate_userscript(out_path: str | Path, api_base: str = "http://127.0.0.1:8765") -> Path:
    """Vygeneruje Tampermonkey/Violentmonkey Userscript pro živé čtení a opravy nad archivními portály."""
    script = f"""// ==UserScript==
// @name         czarch – živý overlay a korektura
// @namespace    https://github.com/czarch/czarch-commons
// @version      0.2.0
// @description  Zobrazí přečtené zápisy, Q-Score, spory (T1–T4) a rámečky nad českými archivy s možností 1-klik ověření.
// @match        https://digi.archives.cz/*
// @match        https://aron.vychodoceskearchivy.cz/*
// @match        https://www.portafontium.eu/*
// @match        https://www.mza.cz/actapublica/*
// @match        https://ebadatelna.soapraha.cz/*
// @match        https://digi.ceskearchivy.cz/*
// @grant        none
// ==/UserScript==

(function () {{
  "use strict";
  const API_BASE = {json.dumps(api_base)};
  const TIER_COLORS = {{
    T4: "#15803d",
    T3: "#16a34a",
    T2: "#2563eb",
    T1: "#d97706",
    DISPUTE: "#dc2626"
  }};

  function detectScanNumber() {{
    const zaoSel = document.querySelector("select.getScanSelect");
    if (zaoSel && zaoSel.selectedIndex >= 0) {{
      const txt = zaoSel.options[zaoSel.selectedIndex].textContent || "";
      const m = txt.match(/(\\d+)/);
      if (m) return parseInt(m[1], 10);
    }}
    const url = window.location.href;
    let m = url.match(/imageNumberSeparate=(\\d+)/i)
         || url.match(/scan=(\\d+)/i)
         || url.match(/page=(\\d+)/i)
         || url.match(/\\/(\\d+)(?:\\?|$)/);
    return m ? parseInt(m[1], 10) : null;
  }}

  function ensurePanel() {{
    let panel = document.getElementById("ap-overlay-panel");
    if (panel) return panel;
    panel = document.createElement("div");
    panel.id = "ap-overlay-panel";
    panel.style.cssText = [
      "position:fixed", "right:14px", "bottom:14px", "width:380px", "max-height:72vh",
      "overflow-y:auto", "z-index:999999", "background:#0f172a", "color:#f8fafc",
      "border:1px solid #334155", "border-radius:10px", "padding:12px",
      "font:13px/1.45 system-ui, -apple-system, sans-serif",
      "box-shadow:0 12px 32px rgba(0,0,0,0.45)"
    ].join(";");
    document.body.appendChild(panel);
    return panel;
  }}

  function renderEntries(panel, data, scanIdx) {{
    const entries = data.entries || [];
    const header = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <strong>czarch (${{entries.length}})</strong>
        <span style="font-size:11px;color:#94a3b8;">sn. ${{scanIdx ?? "?"}}</span>
      </div>`;
    if (!entries.length) {{
      panel.innerHTML = header + `<div style="color:#cbd5e1;">Na tomto snímku zatím nejsou uložené zápisy.</div>`;
      return;
    }}
    const cards = entries.map((e) => {{
      const color = e.has_dispute ? TIER_COLORS.DISPUTE : (TIER_COLORS[e.final_tier] || "#64748b");
      const badge = e.has_dispute ? "SPOR" : e.final_tier;
      const bodyTxt = (e.merged_orig || e.merged_summary || e.merged_cs || "").replace(/</g, "&lt;");
      return `
        <div style="border-left:4px solid ${{color}};background:#1e293b;padding:8px 10px;border-radius:6px;margin-bottom:8px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
            <span style="font-weight:600;">${{(e.title || e.record_type || "Zápis").replace(/</g, "&lt;")}}</span>
            <span style="background:${{color}};color:#fff;padding:1px 6px;border-radius:4px;font-size:11px;">${{badge}} · Q=${{Number(e.final_q_score).toFixed(2)}}</span>
          </div>
          <pre style="white-space:pre-wrap;font:12px/1.35 ui-monospace,monospace;color:#e2e8f0;margin:4px 0;">${{bodyTxt.slice(0, 600)}}</pre>
          <div style="display:flex;gap:6px;margin-top:6px;">
            <button data-verify="${{e.entry_uid}}" style="cursor:pointer;background:#16a34a;color:#fff;border:none;border-radius:4px;padding:4px 8px;font-size:11px;">Potvrdit čtení (T3)</button>
            <button data-edit="${{e.entry_uid}}" style="cursor:pointer;background:#334155;color:#fff;border:none;border-radius:4px;padding:4px 8px;font-size:11px;">Upravit a uložit</button>
          </div>
        </div>`;
    }}).join("");
    panel.innerHTML = header + cards;

    panel.querySelectorAll("button[data-verify]").forEach((btn) => {{
      btn.addEventListener("click", async () => {{
        const entryUid = btn.getAttribute("data-verify");
        const entry = entries.find((x) => x.entry_uid === entryUid);
        await submitVerification(entry, entry.merged_orig || "", entry.merged_cs || "");
      }});
    }});
    panel.querySelectorAll("button[data-edit]").forEach((btn) => {{
      btn.addEventListener("click", async () => {{
        const entryUid = btn.getAttribute("data-edit");
        const entry = entries.find((x) => x.entry_uid === entryUid);
        const updated = window.prompt("Upravený přepis:", entry.merged_orig || entry.merged_summary || "");
        if (updated !== null) {{
          await submitVerification(entry, updated, entry.merged_cs || "");
        }}
      }});
    }});
  }}

  async function submitVerification(entry, origText, csText) {{
    await fetch(`${{API_BASE}}/api/verify`, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{
        entry_uid: entry.entry_uid,
        target_tier: "T3",
        reviewer: "userscript-badatel",
        chosen_orig: origText,
        chosen_cs: csText,
        note: "Potvrzeno přímo nad skenem v prohlížeči"
      }})
    }});
    await refresh();
  }}

  async function refresh() {{
    const panel = ensurePanel();
    const scanIdx = detectScanNumber();
    const q = new URLSearchParams({{ url: window.location.href }});
    if (scanIdx !== null) q.set("scan", String(scanIdx));
    try {{
      const res = await fetch(`${{API_BASE}}/api/scan?${{q.toString()}}`);
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      renderEntries(panel, data, scanIdx);
    }} catch (err) {{
      panel.innerHTML = `<strong>czarch</strong><div style="color:#fca5a5;margin-top:4px;">Lokální server Korektovny (${{API_BASE}}) není spuštěný. Spusť: <code>czarch.py serve</code></div>`;
    }}
  }}

  setTimeout(refresh, 1200);
  window.addEventListener("hashchange", () => setTimeout(refresh, 400));
}})();
"""
    return safe_write_text(out_path, script)
