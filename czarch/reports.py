"""Generátor přehledu lidských oprav, rozdělených sporů a uzávěr soukromí pro zdrojové projekty (read-only)."""

from __future__ import annotations

import datetime
from collections import defaultdict
from typing import Any

from .db import CzarchDB


def build_corrections_data(db: CzarchDB) -> dict[str, Any]:
    """Seskupí lidská ověření (T3/T4), rozdělené spory a ruční soukromí podle zdrojových projektů."""
    cur = db.conn.cursor()

    # Nejnovější verifikace pro každé entry_uid
    latest_verifs: dict[str, dict[str, Any]] = {}
    for v in cur.execute("SELECT * FROM verifications ORDER BY verified_at ASC, verification_id ASC").fetchall():
        latest_verifs[v["entry_uid"]] = dict(v)

    projects: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {"verifications": [], "splits": [], "privacy_overrides": []}
    )

    for entry_uid, v in latest_verifs.items():
        ce = cur.execute(
            """SELECT c.*, vol.signature, vol.title AS vol_title, vol.archive_code, vol.url AS vol_url
               FROM consensus_entries c
               JOIN volumes vol ON c.volume_uid = vol.volume_uid
               WHERE c.entry_uid = ?""",
            (entry_uid,),
        ).fetchone()
        if not ce:
            continue
        r_rows = cur.execute(
            "SELECT * FROM readings WHERE entry_uid = ? ORDER BY source_project, reading_id",
            (entry_uid,),
        ).fetchall()
        chosen_orig = (v.get("chosen_orig") or ce["merged_orig"] or "").strip()
        chosen_cs = (v.get("chosen_cs") or ce["merged_cs"] or "").strip()
        chosen_sum = (v.get("chosen_summary") or ce["merged_summary"] or "").strip()
        for r in r_rows:
            orig_src = (r["orig_text"] or r["summary_text"] or r["cs_text"] or "").strip()
            target_cmp = chosen_orig or chosen_sum or chosen_cs
            projects[r["source_project"]]["verifications"].append(
                {
                    "entry_uid": entry_uid,
                    "reading_id": r["reading_id"],
                    "source_record_key": r["source_record_key"],
                    "target_tier": v["target_tier"],
                    "reviewer": v["reviewer"],
                    "verified_at": v["verified_at"],
                    "note": v["note"] or "",
                    "archive_code": ce["archive_code"],
                    "volume_signature": ce["signature"] or ce["vol_title"] or ce["volume_uid"],
                    "scan_index": r["scan_index"] if r["scan_index"] is not None else ce["scan_index"],
                    "settlement": ce["settlement"],
                    "house_number": ce["house_number"],
                    "permalink": r["permalink"] or ce["permalink"] or ce["vol_url"] or "",
                    "puvodni_text": orig_src,
                    "schvaleny_text": target_cmp,
                    "changed": orig_src != target_cmp,
                }
            )

    for s in cur.execute(
        """SELECT rs.*, r.source_project, r.source_record_key, r.scan_index, r.title,
                  vol.signature, vol.title AS vol_title
           FROM reading_splits rs
           JOIN readings r ON rs.reading_id = r.reading_id
           JOIN volumes vol ON r.volume_uid = vol.volume_uid
           ORDER BY r.source_project, rs.created_at DESC"""
    ).fetchall():
        projects[s["source_project"]]["splits"].append(
            {
                "reading_id": s["reading_id"],
                "source_record_key": s["source_record_key"],
                "split_group": s["split_group"],
                "note": s["note"] or "",
                "scan_index": s["scan_index"],
                "title": s["title"],
                "volume_signature": s["signature"] or s["vol_title"],
                "created_at": s["created_at"],
            }
        )

    for po in cur.execute(
        """SELECT po.*, c.volume_uid, c.scan_index, c.title, vol.signature, vol.title AS vol_title
           FROM privacy_overrides po
           JOIN consensus_entries c ON po.entry_uid = c.entry_uid
           JOIN volumes vol ON c.volume_uid = vol.volume_uid
           WHERE po.force_private = 1
           ORDER BY po.updated_at DESC"""
    ).fetchall():
        r_rows = cur.execute(
            "SELECT DISTINCT source_project, source_record_key FROM readings WHERE entry_uid = ?",
            (po["entry_uid"],),
        ).fetchall()
        for r in r_rows:
            projects[r["source_project"]]["privacy_overrides"].append(
                {
                    "entry_uid": po["entry_uid"],
                    "source_record_key": r["source_record_key"],
                    "reason": po["reason"] or "rucne_soukrome",
                    "updated_at": po["updated_at"],
                    "scan_index": po["scan_index"],
                    "title": po["title"],
                    "volume_signature": po["signature"] or po["vol_title"],
                }
            )

    ordered_projects = {k: projects[k] for k in sorted(projects.keys())}
    return {
        "generated_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        "totals": {
            "projects": len(ordered_projects),
            "verifications": sum(len(v["verifications"]) for v in ordered_projects.values()),
            "changed_texts": sum(1 for v in ordered_projects.values() for item in v["verifications"] if item["changed"]),
            "splits": sum(len(v["splits"]) for v in ordered_projects.values()),
            "privacy_overrides": sum(len(v["privacy_overrides"]) for v in ordered_projects.values()),
        },
        "projects": ordered_projects,
    }


def format_corrections_markdown(data: dict[str, Any]) -> str:
    """Naformátuje přehled oprav z Korektovny do čitelného Markdownu rozděleného podle projektů."""
    totals = data.get("totals") or {}
    lines = [
        "# Přehled oprav z Korektovny (czarch)",
        "",
        f"- **Vygenerováno:** {data.get('generated_at', '')}",
        f"- **Projektů s akcemi:** {totals.get('projects', 0)}",
        f"- **Ověřených čtení (T3/T4):** {totals.get('verifications', 0)} (z toho změn textu oproti zdroji: {totals.get('changed_texts', 0)})",
        f"- **Rozdělených falešných sporů:** {totals.get('splits', 0)}",
        f"- **Ručně uzamknutých soukromých záznamů:** {totals.get('privacy_overrides', 0)}",
        "",
        "> Zdrojové projekty (`Dlouhomilov`, `Genealogie`, `Ceske_Petrovice`) nejsou tímto reportem nikdy automaticky přepisovány.",
        "",
    ]

    projects = data.get("projects") or {}
    if not projects:
        lines.append("_Zatím nebyly v Korektovně provedeny žádné opravy ani ruční ověření._")
        return "\n".join(lines) + "\n"

    for proj_name, bucket in projects.items():
        lines.append(f"## Projekt: {proj_name}")
        lines.append("")
        verifs = bucket.get("verifications") or []
        if verifs:
            lines.append("### Ověřené a opravené zápisy (T3 / T4)")
            lines.append("")
            for item in verifs:
                status_tag = "ZMĚNA TEXTU" if item["changed"] else "POTVRZENO BEZE ZMĚNY"
                loc = f"{item['volume_signature']} · sn. {item['scan_index'] if item['scan_index'] is not None else '?'}"
                lines.append(f"- **[{item['target_tier']} | {status_tag}] `{item['source_record_key']}`** ({loc}, {item['settlement']} čp. {item['house_number'] or '–'})")
                if item.get("note"):
                    lines.append(f"  - Poznámka: {item['note']}")
                if item.get("permalink"):
                    lines.append(f"  - Odkaz: {item['permalink']}")
                if item["changed"]:
                    lines.append(f"  - Původní text v projektu:\n    ```text\n    {item['puvodni_text']}\n    ```")
                    lines.append(f"  - Schválený text ({item['target_tier']}):\n    ```text\n    {item['schvaleny_text']}\n    ```")
            lines.append("")

        splits = bucket.get("splits") or []
        if splits:
            lines.append("### Rozdělené falešné spory")
            lines.append("")
            for sp in splits:
                lines.append(f"- **`{sp['source_record_key']}`** ({sp['volume_signature']} · sn. {sp['scan_index'] or '?'}): {sp['note'] or 'odděleno jako samostatný zápis'}")
            lines.append("")

        privs = bucket.get("privacy_overrides") or []
        if privs:
            lines.append("### Ručně označeno jako soukromé")
            lines.append("")
            for po in privs:
                lines.append(f"- **`{po['source_record_key']}`** (`{po['entry_uid']}`, {po['volume_signature']}): důvod `{po['reason']}`")
            lines.append("")

    return "\n".join(lines) + "\n"
