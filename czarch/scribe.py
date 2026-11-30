"""Generátor písařského profilu a terminologického taháku konkrétního archivního svazku."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from .db import CzarchDB
from .quality import TIER_ORDER
from .util import normalize_ascii, unique_preserve


def build_scribe_profile(db: CzarchDB, volume_or_query: str) -> dict[str, Any]:
    """Sestaví písařský tahák (jazyk, sloupce, faráři, příjmení, vzory) pro zadaný svazek."""
    vol_uid = db.resolve_volume_uid(volume_or_query) or volume_or_query
    vol = db.conn.execute("SELECT * FROM volumes WHERE volume_uid = ?", (vol_uid,)).fetchone()
    if not vol:
        return {"found": False, "query": volume_or_query}

    entries = [
        dict(r)
        for r in db.conn.execute(
            "SELECT * FROM consensus_entries WHERE volume_uid = ? ORDER BY final_q_score DESC, scan_index ASC",
            (vol_uid,),
        ).fetchall()
    ]
    readings = [
        dict(r)
        for r in db.conn.execute("SELECT * FROM readings WHERE volume_uid = ?", (vol_uid,)).fetchall()
    ]

    # Preferuj kvalitnější zápisy (T2–T4) pro vzory a sloupce
    sorted_entries = sorted(
        entries,
        key=lambda e: (TIER_ORDER.get(e["final_tier"], 1), float(e["final_q_score"])),
        reverse=True,
    )

    col_counter: Counter[str] = Counter()
    priest_counter: Counter[str] = Counter()
    surname_counter: Counter[str] = Counter()
    lang_scores = Counter({"čeština": 0, "němčina": 0, "latina": 0})
    abbr_counter: Counter[str] = Counter()

    abbr_candidates = (
        "kat.", "kath.", "manž.", "roz.", "vým.", "coop.", "čp.", "sezd.", "bývší",
        "inwohner", "häusler", "bauer", "grundbesitzer", "ausgedinger", "cop.", "testes",
    )

    for r in readings:
        orig = r.get("orig_text") or ""
        st = json.loads(r.get("structured_json") or "{}")
        for col in st.get("columns") or []:
            col_counter[col] += 1
        if st.get("priest_or_scribe"):
            priest_counter[st["priest_or_scribe"]] += 1
        for p in st.get("persons") or []:
            if p.get("surname") and len(p["surname"]) >= 3:
                surname_counter[p["surname"]] += 1

        low = orig.lower()
        if any(w in low for w in ("rolník", "manžel", "dcera", "syn", "narozen", "zemřel", "oddán")):
            lang_scores["čeština"] += 1
        if any(w in low for w in ("sohn", "tochter", "ehegattin", "geboren", "getauft", "bauer", "häusler")):
            lang_scores["němčina"] += 1
        if any(w in low for w in ("filius", "filia", "uxor", "baptiz", "copul", "sepult", "testes")):
            lang_scores["latina"] += 1
        for ab in abbr_candidates:
            if ab in low:
                abbr_counter[ab] += 1

    examples = []
    for e in sorted_entries:
        if (e.get("merged_orig") or "").strip():
            examples.append(
                {
                    "entry_uid": e["entry_uid"],
                    "scan_index": e["scan_index"],
                    "tier": e["final_tier"],
                    "q_score": e["final_q_score"],
                    "orig_excerpt": e["merged_orig"][:500],
                }
            )
            if len(examples) >= 3:
                break

    landmarks = [
        dict(l)
        for l in db.conn.execute(
            "SELECT scan_index, scan_end, landmark_type, year_from, year_to, place, letters, note FROM landmarks WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 99999)",
            (vol_uid,),
        ).fetchall()
    ]

    languages = [lang for lang, cnt in lang_scores.most_common() if cnt > 0]
    return {
        "found": True,
        "volume_uid": vol_uid,
        "signature": vol["signature"],
        "title": vol["title"],
        "archive_code": vol["archive_code"],
        "url": vol["url"],
        "entry_count": len(entries),
        "languages": languages or ["čeština / němčina (nezjištěno z přepisů)"],
        "priests_and_scribes": [k for k, _ in priest_counter.most_common(8)],
        "column_schema": [k for k, _ in col_counter.most_common(16)],
        "frequent_surnames": [k for k, _ in surname_counter.most_common(20)],
        "common_abbreviations": [k for k, _ in abbr_counter.most_common(12)],
        "few_shot_examples": examples,
        "landmarks": landmarks[:25],
    }


def format_scribe_profile_markdown(profile: dict[str, Any]) -> str:
    """Naformátuje písařský profil jako stručný tahák pro vložení do kontextu agenta."""
    if not profile.get("found"):
        return f"Svazek `{profile.get('query', '')}` zatím není v databázi czarch."
    lines = [
        f"# Písařský tahák: {profile.get('signature') or profile.get('title')}",
        f"- **Kanonické URI:** `{profile['volume_uid']}`",
        f"- **Jazyk zápisů:** {', '.join(profile.get('languages') or [])}",
    ]
    if profile.get("priests_and_scribes"):
        lines.append(f"- **Zjištění faráři / zapisovatelé:** {', '.join(profile['priests_and_scribes'])}")
    if profile.get("column_schema"):
        lines.append(f"- **Struktura sloupců:** `{'` → `'.join(profile['column_schema'])}`")
    if profile.get("frequent_surnames"):
        lines.append(f"- **Častá místní příjmení:** {', '.join(profile['frequent_surnames'])}")
    if profile.get("common_abbreviations"):
        lines.append(f"- **Typické zkratky v knize:** {', '.join(profile['common_abbreviations'])}")
    if profile.get("few_shot_examples"):
        lines.append("\n## Ověřené vzorové přepisy (few-shot)")
        for ex in profile["few_shot_examples"]:
            lines.append(f"### Snímek {ex['scan_index']} ({ex['tier']}, Q={ex['q_score']})\n```\n{ex['orig_excerpt']}\n```")
    return "\n".join(lines)
