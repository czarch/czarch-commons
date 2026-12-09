"""Sdílená karta jednotlivého sporného/nejistého čtení pro externí archivní revizi (T4)."""

from __future__ import annotations

import html
import json
from typing import Any

from .citations import format_archival_citation
from .contributions import anonymize_source_id
from .db import CzarchDB
from .privacy import sanitize_public_text


def describe_crop_position(crop_box: list[float] | None) -> str:
    """Převede normalizovaný obdélník `[x0, y0, x1, y1]` na srozumitelný popis polohy na stránce."""
    if not crop_box or len(crop_box) != 4:
        return "celá stránka / poloha výřezu neuvedena"
    try:
        x0, y0, x1, y1 = [float(v) for v in crop_box]
    except (TypeError, ValueError):
        return "poloha výřezu neuvedena"

    yc = (y0 + y1) / 2.0
    xc = (x0 + x1) / 2.0
    if y1 - y0 >= 0.85 and x1 - x0 >= 0.85:
        return f"celá stránka (x: {round(x0 * 100)}–{round(x1 * 100)} %, y: {round(y0 * 100)}–{round(y1 * 100)} %)"

    v_pos = "horní část stránky" if yc < 0.36 else ("střední část stránky" if yc <= 0.66 else "dolní část stránky")
    if x1 - x0 >= 0.72:
        h_pos = "přes celou šířku"
    elif xc < 0.45:
        h_pos = "levá polovina"
    elif xc > 0.55:
        h_pos = "pravá polovina"
    else:
        h_pos = "střed stránky"
    return f"{v_pos}, {h_pos} (y: {round(y0 * 100)}–{round(y1 * 100)} %)"


def build_review_card_data(
    db: CzarchDB,
    entry_uid: str,
    *,
    question: str = "",
    anonymize_sources: bool = True,
) -> dict[str, Any]:
    """Sestaví bezpečnou (bez binárních skenů a bez lokálních cest) kartu jednoho zápisu k revizi."""
    cur = db.conn.cursor()
    ce = cur.execute("SELECT * FROM consensus_entries WHERE entry_uid = ?", (entry_uid,)).fetchone()
    if not ce:
        raise KeyError(f"Neznámé entry_uid: {entry_uid}")
    ce_d = dict(ce)

    vol = cur.execute("SELECT * FROM volumes WHERE volume_uid = ?", (ce_d["volume_uid"],)).fetchone()
    vol_d = dict(vol) if vol else {"volume_uid": ce_d["volume_uid"], "archive_code": ""}

    crop_box = json.loads(ce_d["crop_box_json"]) if ce_d.get("crop_box_json") else None
    dispute_details = json.loads(ce_d.get("dispute_details_json") or "{}")
    disputes = dispute_details.get("disputes") or []

    readings_out: list[dict[str, Any]] = []
    for r in cur.execute(
        """SELECT reading_id, source_project, source_adapter, model_id, read_method,
                  event_date_raw, event_date_iso, settlement, house_number, title,
                  orig_text, cs_text, summary_text, source_status, uncertainty_flags_json,
                  q_score, permalink
           FROM readings
           WHERE entry_uid = ?
           ORDER BY q_score DESC, reading_id ASC""",
        (entry_uid,),
    ).fetchall():
        rd = dict(r)
        src_proj = rd.get("source_project") or ""
        readings_out.append(
            {
                "reading_id": rd["reading_id"],
                "source_project": anonymize_source_id(src_proj) if anonymize_sources else src_proj,
                "model_id": rd.get("model_id") or "",
                "read_method": rd.get("read_method") or "",
                "q_score": round(float(rd.get("q_score") or 0.5), 3),
                "source_status": rd.get("source_status") or "doc",
                "orig_text": sanitize_public_text(rd.get("orig_text") or ""),
                "cs_text": sanitize_public_text(rd.get("cs_text") or ""),
                "summary_text": sanitize_public_text(rd.get("summary_text") or ""),
                "uncertainty_flags": json.loads(rd.get("uncertainty_flags_json") or "[]"),
            }
        )

    verifs_out = [
        {
            "verification_id": v["verification_id"],
            "target_tier": v["target_tier"],
            "reviewer": v["reviewer"],
            "chosen_orig": sanitize_public_text(v["chosen_orig"] or ""),
            "chosen_cs": sanitize_public_text(v["chosen_cs"] or ""),
            "note": sanitize_public_text(v["note"] or ""),
            "verified_at": v["verified_at"],
        }
        for v in cur.execute(
            "SELECT * FROM verifications WHERE entry_uid = ? ORDER BY verified_at DESC",
            (entry_uid,),
        ).fetchall()
    ]

    citation = format_archival_citation(vol_d, scan_index=ce_d.get("scan_index"))
    permalink = (ce_d.get("permalink") or vol_d.get("url") or "").strip()

    return {
        "schema": 1,
        "entry_uid": entry_uid,
        "canonical_scan_uri": ce_d["scan_uid"],
        "volume_uid": ce_d["volume_uid"],
        "archival_citation": citation,
        "archive_branch": vol_d.get("archive_branch") or "",
        "fund_abbr": vol_d.get("fund_abbr") or "",
        "permalink": permalink,
        "scan_index": ce_d.get("scan_index"),
        "record_type": ce_d.get("record_type") or "",
        "event_date_iso": ce_d.get("event_date_iso") or "",
        "settlement": ce_d.get("settlement") or "",
        "house_number": ce_d.get("house_number") or "",
        "title": sanitize_public_text(ce_d.get("title") or ""),
        "final_tier": ce_d.get("final_tier") or "T1",
        "final_q_score": round(float(ce_d.get("final_q_score") or 0.5), 3),
        "has_dispute": bool(ce_d.get("has_dispute")),
        "disputes": disputes,
        "crop_box": crop_box,
        "crop_position_hint": describe_crop_position(crop_box),
        "question": sanitize_public_text(question.strip()),
        "merged_orig": sanitize_public_text(ce_d.get("merged_orig") or ""),
        "merged_cs": sanitize_public_text(ce_d.get("merged_cs") or ""),
        "merged_summary": sanitize_public_text(ce_d.get("merged_summary") or ""),
        "readings": readings_out,
        "verifications": verifs_out,
        "verify_cli_command": f'czarch.py verify {entry_uid} --tier T4 --reviewer "FF UPOL"',
    }


def render_review_card_markdown(card: dict[str, Any]) -> str:
    """Vygeneruje čistý Markdown karty čtení vhodný do e-mailu či GitHub Issue."""
    lines: list[str] = [
        f"# Karta archivního zápisu k revizi: {card.get('title') or card['entry_uid']}",
        "",
        f"- **Citace pramene:** {card['archival_citation']}",
        f"- **Kanonické URI:** `{card['canonical_scan_uri']}` (`{card['entry_uid']}`)",
        f"- **Odkaz do archivu:** {card['permalink'] or '(není k dispozici)'}",
        f"- **Poloha na snímku:** {card['crop_position_hint']}",
        f"- **Obec / čp. / datum:** {card['settlement'] or '–'} · čp. {card['house_number'] or '–'} · {card['event_date_iso'] or '–'}",
        f"- **Stav v `czarch`:** `{card['final_tier']}` (Q={card['final_q_score']:.2f})"
        + (" · **SPOR**" if card.get("has_dispute") else ""),
    ]
    if card.get("question"):
        lines.extend(["", "## Paleografický dotaz", "", card["question"]])

    if card.get("disputes"):
        lines.extend(["", "## Zjištěný rozpor mezi přepisy", ""])
        for d in card["disputes"]:
            lines.append(
                f"- **{d.get('field', 'pole')}:** `{d.get('value_a', '')}` × `{d.get('value_b', '')}`"
            )

    lines.extend(["", "## Navržený diplomatický přepis", ""])
    lines.append("```text")
    lines.append(card.get("merged_orig") or card.get("merged_summary") or "(prázdné)")
    lines.append("```")

    if card.get("merged_cs"):
        lines.extend(["", "## Český převod / shrnutí", "", card["merged_cs"]])

    if len(card.get("readings") or []) > 1:
        lines.extend(["", "## Porovnání variant čtení", ""])
        for idx, r in enumerate(card["readings"], start=1):
            flags = ", ".join(r.get("uncertainty_flags") or [])
            lines.append(
                f"### Varianta {idx} (`{r['source_project']}` · {r.get('model_id') or r.get('read_method') or 'čtení'} · Q={r['q_score']:.2f})"
                + (f" · příznaky: `{flags}`" if flags else "")
            )
            lines.append("```text")
            lines.append(r.get("orig_text") or r.get("summary_text") or "")
            lines.append("```")

    lines.extend(
        [
            "",
            "---",
            f"Po schválení zapsat jako etalon `T4`: `{card['verify_cli_command']}`",
        ]
    )
    return "\n".join(lines) + "\n"


def _render_crop_svg(crop_box: list[float] | None) -> str:
    if not crop_box or len(crop_box) != 4:
        return ""
    try:
        x0, y0, x1, y1 = [max(0.0, min(1.0, float(v))) for v in crop_box]
    except (TypeError, ValueError):
        return ""
    w = 120
    h = 160
    rx = round(x0 * w, 1)
    ry = round(y0 * h, 1)
    rw = max(4.0, round((x1 - x0) * w, 1))
    rh = max(4.0, round((y1 - y0) * h, 1))
    return (
        f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" aria-label="Náčrtek polohy výřezu na stránce">'
        f'<rect x="1" y="1" width="{w-2}" height="{h-2}" rx="4" fill="#fffbeb" stroke="#cbd5e1" stroke-width="1.5"/>'
        f'<line x1="10" y1="30" x2="{w-10}" y2="30" stroke="#e2e8f0" stroke-width="1"/>'
        f'<line x1="10" y1="60" x2="{w-10}" y2="60" stroke="#e2e8f0" stroke-width="1"/>'
        f'<line x1="10" y1="90" x2="{w-10}" y2="90" stroke="#e2e8f0" stroke-width="1"/>'
        f'<line x1="10" y1="120" x2="{w-10}" y2="120" stroke="#e2e8f0" stroke-width="1"/>'
        f'<rect x="{rx}" y="{ry}" width="{rw}" height="{rh}" fill="rgba(217, 119, 6, 0.28)" stroke="#b45309" stroke-width="2" rx="2"/>'
        f"</svg>"
    )


def render_review_card_html(card: dict[str, Any]) -> str:
    """Vygeneruje samostatnou single-file HTML kartu pro e-mailovou či odbornou konzultaci."""
    title = html.escape(card.get("title") or card["entry_uid"])
    citation = html.escape(card.get("archival_citation") or "")
    scan_uri = html.escape(card.get("canonical_scan_uri") or "")
    entry_uid = html.escape(card.get("entry_uid") or "")
    permalink = (card.get("permalink") or "").strip()
    pos_hint = html.escape(card.get("crop_position_hint") or "")
    svg_hint = _render_crop_svg(card.get("crop_box"))

    archive_btn = (
        f'<a class="btn-archive" href="{html.escape(permalink)}" target="_blank" rel="noopener noreferrer">'
        f"🏛️ Otevřít originální snímek v archivu ↗</a>"
        if permalink
        else '<span class="muted">Přímý permalink do archivu není u tohoto záznamu evidován.</span>'
    )

    question_block = (
        f'<section class="box box-question"><h2>Paleografický dotaz ke kontrole</h2>'
        f'<p>{html.escape(card["question"])}</p></section>'
        if card.get("question")
        else ""
    )

    dispute_block = ""
    if card.get("disputes"):
        items = "".join(
            f"<li><strong>{html.escape(str(d.get('field', 'pole')))}:</strong> "
            f"<code>{html.escape(str(d.get('value_a', '')))}</code> × "
            f"<code>{html.escape(str(d.get('value_b', '')))}</code></li>"
            for d in card["disputes"]
        )
        dispute_block = f'<section class="box box-dispute"><h2>Zjištěný rozpor mezi přepisy</h2><ul>{items}</ul></section>'

    readings = card.get("readings") or []
    variants_html = ""
    if len(readings) > 1:
        cards_v = []
        for idx, r in enumerate(readings, start=1):
            flags = ", ".join(r.get("uncertainty_flags") or [])
            flag_txt = f" · příznaky: <code>{html.escape(flags)}</code>" if flags else ""
            cards_v.append(
                f'<div class="variant">'
                f'<div class="variant-hdr"><strong>Varianta {idx}</strong> '
                f'<span class="muted">{html.escape(r["source_project"])} · '
                f'{html.escape(r.get("model_id") or r.get("read_method") or "")} · Q={r["q_score"]:.2f}{flag_txt}</span></div>'
                f'<pre>{html.escape(r.get("orig_text") or r.get("summary_text") or "")}</pre>'
                f"</div>"
            )
        variants_html = f'<section class="box"><h2>Porovnání variant ({len(readings)})</h2><div class="variants">{"".join(cards_v)}</div></section>'

    merged_orig_raw = card.get("merged_orig") or card.get("merged_summary") or ""
    reply_template = (
        f"Revize T4 pro {card['entry_uid']} ({card['archival_citation']}):\n"
        f"Ověřený přepis:\n{merged_orig_raw}\n\n"
        f"Poznámka recenzenta: "
    )

    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Karta k revizi · {title}</title>
  <style>
    :root {{ color-scheme: light; }}
    body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0; padding: 24px 16px; background: #f8fafc; color: #0f172a; line-height: 1.55; }}
    main {{ max-width: 920px; margin: 0 auto; background: #fff; border: 1px solid #cbd5e1; border-radius: 12px; padding: 24px; box-shadow: 0 4px 18px rgba(15, 23, 42, 0.06); }}
    h1 {{ margin: 0 0 8px; font-size: 1.35rem; color: #451a03; }}
    h2 {{ margin: 0 0 8px; font-size: 1rem; color: #1e293b; }}
    .meta {{ display: grid; grid-template-columns: 1fr auto; gap: 16px; align-items: start; background: #fffbeb; border: 1px solid #fde68a; border-radius: 10px; padding: 14px 16px; margin-bottom: 18px; }}
    .meta-rows p {{ margin: 4px 0; font-size: 0.93rem; }}
    .btn-archive {{ display: inline-block; margin-top: 10px; background: #92400e; color: #fff; text-decoration: none; font-weight: 700; padding: 9px 15px; border-radius: 8px; }}
    .btn-archive:hover {{ background: #78350f; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.78rem; font-weight: 700; background: #e2e8f0; color: #0f172a; }}
    .badge-dispute {{ background: #fee2e2; color: #991b1b; }}
    .box {{ border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; background: #fff; }}
    .box-question {{ background: #eff6ff; border-color: #bfdbfe; }}
    .box-dispute {{ background: #fef2f2; border-color: #fecaca; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Consolas, monospace; font-size: 0.88rem; margin: 6px 0 0; }}
    .variants {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }}
    .variant {{ border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px; background: #f8fafc; }}
    .variant-hdr {{ font-size: 0.86rem; margin-bottom: 6px; }}
    textarea {{ width: 100%; min-height: 120px; box-sizing: border-box; font-family: ui-monospace, Consolas, monospace; font-size: 0.86rem; padding: 10px; border: 1px solid #cbd5e1; border-radius: 8px; }}
    .btn-copy {{ margin-top: 8px; padding: 8px 14px; border: 0; border-radius: 8px; background: #0f766e; color: #fff; font-weight: 600; cursor: pointer; }}
    .btn-copy:hover {{ background: #115e59; }}
    .muted {{ color: #64748b; font-size: 0.86rem; }}
    code {{ background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-size: 0.84rem; }}
  </style>
</head>
<body>
  <main>
    <div style="margin-bottom:10px;">
      <span class="badge">{html.escape(card.get("final_tier") or "T1")} · Q={card.get("final_q_score", 0.5):.2f}</span>
      {('<span class="badge badge-dispute">SPOR</span>' if card.get("has_dispute") else "")}
      <span class="muted"> · karta pro jednotlivou odbornou revizi (bez binárních skenů)</span>
    </div>
    <h1>{title}</h1>

    <section class="meta">
      <div class="meta-rows">
        <p><strong>Archivní citace:</strong> {citation}</p>
        <p><strong>Obec / čp. / datum:</strong> {html.escape(card.get("settlement") or "–")} · čp. {html.escape(card.get("house_number") or "–")} · {html.escape(card.get("event_date_iso") or "–")}</p>
        <p><strong>Poloha na snímku:</strong> {pos_hint}</p>
        <p><strong>Kanonické URI:</strong> <code>{scan_uri}</code> · <code>{entry_uid}</code></p>
        <div>{archive_btn}</div>
      </div>
      <div>{svg_hint}</div>
    </section>

    {question_block}
    {dispute_block}

    <section class="box">
      <h2>Navržený diplomatický přepis</h2>
      <pre>{html.escape(merged_orig_raw or "(prázdné)")}</pre>
      {(f'<h2 style="margin-top:12px;">Český převod / shrnutí</h2><p>{html.escape(card["merged_cs"])}</p>' if card.get("merged_cs") else "")}
    </section>

    {variants_html}

    <section class="box">
      <h2>Zkopírovat odpověď k revizi pro e-mail (T4)</h2>
      <p class="muted">Opravený text můžete rovnou zkopírovat a poslat zpět e-mailem pro uložení jako archivní standard <code>T4</code>:</p>
      <textarea id="reply-box">{html.escape(reply_template)}</textarea>
      <div>
        <button type="button" class="btn-copy" onclick="copyReply()">📋 Zkopírovat odpověď do schránky</button>
        <span id="copy-status" class="muted" style="margin-left:8px;"></span>
      </div>
      <p class="muted" style="margin-top:10px;">CLI příkaz pro zapsání ověření: <code>{html.escape(card["verify_cli_command"])}</code></p>
    </section>
  </main>
  <script>
    function copyReply() {{
      const box = document.getElementById("reply-box");
      const st = document.getElementById("copy-status");
      if (!box) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(box.value).then(() => {{
          if (st) st.textContent = "Zkopírováno do schránky.";
        }});
      }} else {{
        box.select();
        document.execCommand("copy");
        if (st) st.textContent = "Zkopírováno.";
      }}
    }}
  </script>
</body>
</html>
"""
