"""Hodnocení kvality čtení (Q-Score, T0–T4), konsenzus více agentů, detekce sporů a triangulace."""

from __future__ import annotations

import datetime
import json
import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from .db import CzarchDB
from .util import normalize_ascii, stable_hash

TIER_ORDER = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4}

# Matriční role, stavy a obecné popisky, které nejsou příjmeními osob
_GENEALOGY_STOP_STEMS = {
    "syn", "dcer", "manzel", "manzelk", "vdov", "vdovec", "mladenec", "mladenc",
    "poctiv", "pocestn", "vlastn", "soused", "chalupnik", "sedlak", "podruh",
    "baracnik", "zahradnik", "domkar", "mlynar", "kovar", "krejc", "sevc",
    "chlapec", "chlapc", "divk", "dit", "det", "dite", "otec", "otc", "matk",
    "zen", "muz", "zenich", "nevest", "zemrel", "krest", "pozustal", "neb",
    "neboztik", "mistr", "tovarys", "ves", "vsi", "obec", "obc", "pan", "panst",
    "rodic", "kmotr", "svedk", "svobodn", "katolik", "katolick", "farnost",
    "byval", "zdejs", "tamn", "tamtejs", "pohrb", "pohrben", "naroz", "rozen",
    "roz", "let", "rok", "mesic", "tydn", "dni", "den", "star", "mlad",
    "statk", "grunt", "dvor", "mlyn", "spital", "obydl", "cis", "dum",
    "fili", "filius", "uxor", "vidu", "viduus", "juven", "juvenis", "virg",
    "rustic", "rusticus", "inquilin", "inquilinus", "pater", "mater", "defunct",
    "defunctus", "honest", "honestus", "legitim", "legitimus", "infan", "infans",
    "puer", "puell", "spuri", "spurius", "prol", "proles", "nat", "natus",
    "mortu", "mortuus", "sepult", "sepultus", "copulat", "copulatus", "spons",
    "sponsus", "test", "testis", "patrin", "patrinus", "levan", "levans",
    "obstetr", "paroch", "parochus", "capellan", "cooperat", "catholic",
    "sohn", "tochter", "ehefrau", "wittw", "wittwer", "bauer", "hausler",
    "inmann", "knecht", "magd", "kind", "knab", "madchen", "verstorb", "geb",
}

# Nejčastější křestní jména (nevhodná jako samostatná kotva shody bez příjmení)
_COMMON_GIVEN_STEMS = {
    "jan", "joann", "joannes", "johan", "johann", "ann", "mari", "josef",
    "joseph", "josephus", "vaclav", "wencesl", "wenceslaus", "frantisk",
    "frantisek", "francisc", "franciscus", "jakub", "jacob", "jacobus",
    "jiri", "jirik", "georg", "georgius", "katerin", "catharin", "dorot",
    "doroth", "alzb", "alzbet", "elisab", "elisabeth", "tomas", "thom",
    "thomas", "matej", "matth", "matthias", "martin", "martinus", "pavel",
    "paul", "paulus", "ondrej", "andre", "andreas", "petr", "petrus",
    "anton", "antonin", "antonius", "barbor", "barbar", "ludmil", "magdalen",
    "terez", "theres", "veronik", "veronic", "rosin", "rozari", "karel",
    "carol", "carolus", "vavrinc", "laurent", "laurentius", "filip", "philip",
    "mikul", "mikulas", "nicol", "nicolaus", "stepan", "stephan", "vojtech",
    "adalbert", "adalbertus", "ignat", "ignatius", "florian", "florianus",
    "luk", "lukas", "simon", "jindrich", "henric", "kristian", "christian",
    "alois", "aloisius", "bohumil", "bozen", "emil", "rudolf", "julian",
    "klar", "mark", "market", "margar", "zuzan", "susann", "helen", "hedvik",
    "johank", "kristin", "christin", "agnes", "anezk", "viktori", "cecil",
    "apolen", "regin", "vorsil", "ursul",
}


def _extract_person_stems(persons: list[dict[str, Any]], *, drop_common_given: bool = False) -> set[str]:
    """Vytáhne čisté abecední kmeny jmen/příjmení bez matričních stop-slov a interpunkce."""
    out: set[str] = set()
    for p in persons:
        raw = normalize_ascii(p.get("name") or "")
        for tok in re.findall(r"[a-z]{3,}", raw):
            stem = _normalize_token_stem(tok)
            if len(stem) < 3:
                continue
            if tok in _GENEALOGY_STOP_STEMS or stem in _GENEALOGY_STOP_STEMS:
                continue
            if drop_common_given and (tok in _COMMON_GIVEN_STEMS or stem in _COMMON_GIVEN_STEMS):
                continue
            out.add(stem)
    return out


def score_single_reading(
    *,
    orig_text: str = "",
    cs_text: str = "",
    summary_text: str = "",
    source_status: str = "doc",
    has_crop_box: bool = False,
    settlement: str = "",
    read_method: str = "",
    record_type: str = "J",
    event_year: int | None = None,
    persons: list[dict[str, Any]] | None = None,
) -> tuple[float, list[str]]:
    """Vypočítá skóre jistoty `Q-Score` (0.00–1.00) a seznam varovných příznaků pro jedno čtení."""
    flags: list[str] = []
    st = normalize_ascii(source_status or "doc")
    full_text = f"{orig_text}\n{summary_text}".strip()

    if st in ("fam", "mh", "unk"):
        score = 0.25
        flags.append(f"neovereny_stav:{st}")
    elif st == "prob":
        score = 0.38
        flags.append("pravdepodobne_cteni")
    elif orig_text.strip():
        score = 0.68
    else:
        score = 0.55
        flags.append("chybi_diplomaticky_prepis")

    # Penalizace za nejistá a nečitelná místa
    q_marks = len(re.findall(r"\(\?\)|\[\?\]", full_text))
    if q_marks:
        score -= min(0.24, 0.06 * q_marks)
        flags.append(f"nejista_mista:{q_marks}")

    ellipses = len(re.findall(r"\[\s*(?:…|\.\.\.)\s*\]", full_text))
    if ellipses:
        score -= min(0.24, 0.08 * ellipses)
        flags.append(f"necitelna_mista:{ellipses}")

    if "nejiste" in normalize_ascii(read_method):
        score -= 0.12
        flags.append("nejista_metoda")

    # Bonusy za kvalitu struktury a lokalizace
    cols = re.findall(r"^\s*\[[^\]]+\]", orig_text or "", re.M)
    if len(cols) >= 2:
        score += 0.08
    if has_crop_box:
        score += 0.05
    if settlement:
        score += 0.04

    # Kontrola aritmetické shody věku při sňatku nebo úmrtí
    if event_year and persons:
        age_m = re.search(r"\b(\d{1,3})\s*(?:let|roků|r\.)\b", full_text)
        if age_m:
            age = int(age_m.group(1))
            for p in persons:
                by = p.get("birth_year")
                if isinstance(by, int) and abs((event_year - by) - age) <= 1:
                    score += 0.05
                    break

    # Jedno AI/projektové čtení (T1) nepřekročí strop 0.90 bez nezávislého potvrzení
    return round(max(0.10, min(0.90, score)), 3), flags


def _person_tokens(name: str) -> tuple[str, str]:
    clean = re.sub(r"\s+(?:st\.|ml\.|starsi|mladsi)$", "", normalize_ascii(name)).strip()
    parts = [p for p in clean.split() if p not in ("roz.", "roz")]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], parts[0]
    return parts[0], parts[-1]


def _normalize_token_stem(tok: str) -> str:
    s = normalize_ascii(tok)
    # České a německé skloňování/přechylování jmen a příjmení
    s = re.sub(r"(?:ovou|ove|ovi|ova|ovy|emu|em|ou|in|a|e|i|u)$", "", s)
    return s


def _same_person_loose(p1: dict[str, Any], p2: dict[str, Any]) -> bool:
    t1 = [_normalize_token_stem(t) for t in re.sub(r"\s+(?:st\.|ml\.)$", "", normalize_ascii(p1.get("name") or "")).split() if len(t) >= 2]
    t2 = [_normalize_token_stem(t) for t in re.sub(r"\s+(?:st\.|ml\.)$", "", normalize_ascii(p2.get("name") or "")).split() if len(t) >= 2]
    if not t1 or not t2:
        return False

    # Shoda v normálním i obráceném pořadí („Boxan Ladislav“ vs „Ladislav Boxan“)
    best_pairs: list[tuple[float, float]] = []
    for a_g, a_s in ((t1[0], t1[-1]), (t1[-1], t1[0])):
        for b_g, b_s in ((t2[0], t2[-1]), (t2[-1], t2[0])):
            gs = SequenceMatcher(None, a_g, b_g).ratio()
            ss = SequenceMatcher(None, a_s, b_s).ratio()
            best_pairs.append((gs, ss))
    max_g, max_s = max(best_pairs, key=lambda x: x[0] + x[1])
    if max_g >= 0.85 and max_s >= 0.72:
        return True

    # Shoda křestního jména + blízkého data narození (odhalí např. „Kulová Ludmila“ × „Ludmila Šulová“ * 11/1896)
    b1 = str(p1.get("birth_date") or p1.get("birth_year") or "")
    b2 = str(p2.get("birth_date") or p2.get("birth_year") or "")
    if max_g >= 0.85 and b1 and b2 and b1[:4] == b2[:4]:
        if len(b1) >= 7 and len(b2) >= 7 and b1[:7] == b2[:7]:
            return True
    return False


def _compare_two_readings(a: dict[str, Any], b: dict[str, Any]) -> tuple[float, list[dict[str, Any]]]:
    """Porovná dvě nezávislá čtení téhož zápisu a vrátí (agreement_score, disputes)."""
    disputes: list[dict[str, Any]] = []
    pa = json.loads(a["structured_json"] or "{}")
    pb = json.loads(b["structured_json"] or "{}")

    # 1) Shoda přesného data samotné události (u sčítání tolerance 1 dne rozhodného okamžiku 15./16. 2. 1921)
    da, db_iso = a.get("event_date_iso"), b.get("event_date_iso")
    if da and db_iso and da != db_iso:
        skip_census_night = False
        if a["record_type"] == "S" and b["record_type"] == "S":
            try:
                d_a = datetime.date.fromisoformat(da)
                d_b = datetime.date.fromisoformat(db_iso)
                if abs((d_a - d_b).days) <= 1:
                    skip_census_night = True
            except ValueError:
                pass
        if not skip_census_night:
            disputes.append(
                {
                    "type": "event_date_mismatch",
                    "field": "datum_udalosti",
                    "project_a": a["source_project"],
                    "value_a": da,
                    "project_b": b["source_project"],
                    "value_b": db_iso,
                }
            )

    # 2) Porovnání osob, jejich příjmení, dat narození a rodišť
    persons_a = pa.get("persons") or []
    persons_b = pb.get("persons") or []
    single_roles = {"dite", "krtence", "krtenec", "otec", "matka", "zenich", "nevesta", "zemrely", "zemrela"}
    role_map_a = {
        normalize_ascii(p.get("role") or ""): p
        for p in persons_a
        if normalize_ascii(p.get("role") or "") in single_roles and p.get("name")
    }
    role_map_b = {
        normalize_ascii(p.get("role") or ""): p
        for p in persons_b
        if normalize_ascii(p.get("role") or "") in single_roles and p.get("name")
    }
    for role_k in sorted(set(role_map_a) & set(role_map_b)):
        pa_r, pb_r = role_map_a[role_k], role_map_b[role_k]
        if not _same_person_loose(pa_r, pb_r):
            disputes.append(
                {
                    "type": "person_name_mismatch",
                    "field": f"osoba:{pa_r.get('role') or role_k}",
                    "project_a": a["source_project"],
                    "value_a": pa_r.get("name"),
                    "project_b": b["source_project"],
                    "value_b": pb_r.get("name"),
                }
            )
    for p1 in persons_a:
        for p2 in persons_b:
            if not _same_person_loose(p1, p2):
                continue
            t1 = {_normalize_token_stem(t) for t in re.sub(r"\s+(?:st\.|ml\.)$", "", normalize_ascii(p1.get("name") or "")).split() if len(t) >= 2}
            t2 = {_normalize_token_stem(t) for t in re.sub(r"\s+(?:st\.|ml\.)$", "", normalize_ascii(p2.get("name") or "")).split() if len(t) >= 2}
            # Pokud si kmeny jmen neodpovídají ani v libovolném pořadí
            if t1 and t2 and not (t1 <= t2 or t2 <= t1):
                # Ověř zda existuje odlišný kmen příjmení (ne pouze st./ml. nebo pád)
                unmatched_1 = sorted(x for x in t1 if max((SequenceMatcher(None, x, y).ratio() for y in t2), default=0.0) < 0.85)
                if unmatched_1:
                    disputes.append(
                        {
                            "type": "person_name_mismatch",
                            "field": "jmeno_osoby",
                            "project_a": a["source_project"],
                            "value_a": p1.get("name"),
                            "project_b": b["source_project"],
                            "value_b": p2.get("name"),
                        }
                    )
            bd1 = str(p1.get("birth_date") or "")
            bd2 = str(p2.get("birth_date") or "")
            if len(bd1) == 10 and len(bd2) == 10 and bd1 != bd2:
                disputes.append(
                    {
                        "type": "birth_date_mismatch",
                        "field": f"narozeni:{p1.get('name')}",
                        "project_a": a["source_project"],
                        "value_a": bd1,
                        "project_b": b["source_project"],
                        "value_b": bd2,
                    }
                )
            bp1 = normalize_ascii(p1.get("birth_place") or "")
            bp2 = normalize_ascii(p2.get("birth_place") or "")
            if bp1 and bp2 and bp1 != bp2 and bp1 not in bp2 and bp2 not in bp1:
                disputes.append(
                    {
                        "type": "birth_place_mismatch",
                        "field": f"rodne_misto:{p1.get('name')}",
                        "project_a": a["source_project"],
                        "value_a": p1.get("birth_place"),
                        "project_b": b["source_project"],
                        "value_b": p2.get("birth_place"),
                    }
                )

    # 3) Textová podobnost pokud mají oba přepis (vč. porovnání bez hranatých hlaviček sloupců)
    if a.get("orig_text") and b.get("orig_text"):
        na = normalize_ascii(a["orig_text"])
        nb = normalize_ascii(b["orig_text"])
        raw_sim = SequenceMatcher(None, na, nb).ratio()
        sa = normalize_ascii(re.sub(r"\[[^\]]+\]", " ", a["orig_text"]))
        sb = normalize_ascii(re.sub(r"\[[^\]]+\]", " ", b["orig_text"]))
        stripped_sim = SequenceMatcher(None, sa, sb).ratio()
        sim = max(raw_sim, stripped_sim)
    else:
        sim = 0.85 if not disputes else 0.55

    if disputes:
        sim = min(sim, max(0.25, 0.78 - 0.15 * len(disputes)))
    return round(sim, 3), disputes


def _model_family(reading: dict[str, Any]) -> str:
    """Určí modelovou/pipeline rodinu čtení pro posouzení různorodosti shody T2."""
    hay = normalize_ascii(
        " ".join(
            str(reading.get(k) or "")
            for k in ("model_id", "read_method", "source_adapter")
        )
    )
    if "claude" in hay or "anthropic" in hay:
        return "claude"
    if "gemini" in hay:
        return "gemini"
    if "gpt" in hay or "openai" in hay:
        return "openai"
    if "pero" in hay or "kraken" in hay or "htr" in hay:
        return "htr-ocr"
    if "human" in hay or "rucni" in hay:
        return "human"
    fallback = reading.get("source_adapter") or reading.get("read_method") or "unknown"
    return f"pipeline:{fallback}"


def _readings_belong_together(
    r1: dict[str, Any],
    r2: dict[str, Any],
    splits_map: dict[str, str] | None = None,
) -> bool:
    """Rozhodne, zda dvě čtení na témže snímku popisují stejný archivní zápis."""
    if splits_map:
        g1 = splits_map.get(r1.get("reading_id", ""))
        g2 = splits_map.get(r2.get("reading_id", ""))
        if (g1 is not None or g2 is not None) and g1 != g2:
            return False
    if r1["record_type"] != r2["record_type"]:
        return False
    # Dva různé záznamy z matriky-index nebo matriční řady ceske_petrovice od téhož projektu na stejném snímku se nesmí sloučit
    sa1, sa2 = r1.get("source_adapter"), r2.get("source_adapter")
    if (
        sa1 == sa2
        and r1.get("source_project") == r2.get("source_project")
        and r1.get("source_record_key") != r2.get("source_record_key")
        and (sa1 == "matriky_index" or (sa1 == "ceske_petrovice" and r1.get("record_type") in ("N", "O", "Z")))
    ):
        return False
    y1, y2 = r1.get("event_year"), r2.get("event_year")
    if y1 and y2 and abs(int(y1) - int(y2)) > 1:
        return False

    # Pro sčítání lidu postačí shoda čísla domu a osady na témže snímku
    h1 = (r1.get("house_number") or "").strip().lower()
    h2 = (r2.get("house_number") or "").strip().lower()
    if r1["record_type"] == "S" and h1 and h2:
        return h1 == h2

    # Pro matriky/ostatní: zkontroluj čísla domů, přesné datum události a společná příjmení
    s1 = r1.get("_structured") if isinstance(r1.get("_structured"), dict) else json.loads(r1["structured_json"] or "{}")
    s2 = r2.get("_structured") if isinstance(r2.get("_structured"), dict) else json.loads(r2["structured_json"] or "{}")
    houses1 = {str(h).lower() for h in (s1.get("house_numbers") or []) if h}
    houses2 = {str(h).lower() for h in (s2.get("house_numbers") or []) if h}
    if h1:
        houses1.add(h1)
    if h2:
        houses2.add(h2)

    p1 = s1.get("persons") or []
    p2 = s2.get("persons") or []
    stems1 = _extract_person_stems(p1, drop_common_given=False)
    stems2 = _extract_person_stems(p2, drop_common_given=False)
    shared_stems = stems1 & stems2

    distinctive1 = _extract_person_stems(p1, drop_common_given=True)
    distinctive2 = _extract_person_stems(p2, drop_common_given=True)
    shared_distinctive = distinctive1 & distinctive2

    d1, d2 = r1.get("event_date_iso"), r2.get("event_date_iso")
    same_date = bool(d1 and d2 and d1 == d2)
    dates_conflict = bool(d1 and d2 and d1 != d2)
    houses_conflict = bool(houses1 and houses2 and not (houses1 & houses2))

    if same_date and (shared_distinctive or (houses1 & houses2)):
        return True
    if (houses1 & houses2) and (shared_distinctive or (shared_stems and not dates_conflict)):
        return True
    if not dates_conflict and not houses_conflict and len(shared_distinctive) >= 2 and (y1 == y2):
        return True

    # Překryv souřadnic výřezu na témže snímku
    if r1.get("crop_box_json") and r2.get("crop_box_json"):
        b1 = json.loads(r1["crop_box_json"])
        b2 = json.loads(r2["crop_box_json"])
        ix0, iy0 = max(b1[0], b2[0]), max(b1[1], b2[1])
        ix1, iy1 = min(b1[2], b2[2]), min(b1[3], b2[3])
        if ix1 > ix0 and iy1 > iy0:
            inter = (ix1 - ix0) * (iy1 - iy0)
            union = (b1[2] - b1[0]) * (b1[3] - b1[1]) + (b2[2] - b2[0]) * (b2[3] - b2[1]) - inter
            if union > 0 and (inter / union) >= 0.4:
                return True
    return False


def recompute_consensus(db: CzarchDB) -> dict[str, Any]:
    """Přepočítá konsenzuální záznamy (`T1–T4`), spory mezi agenty a křížovou triangulaci."""
    cur = db.conn.cursor()
    all_readings = [dict(r) for r in cur.execute("SELECT * FROM readings ORDER BY created_at ASC, reading_id ASC").fetchall()]
    for r in all_readings:
        r["_structured"] = json.loads(r["structured_json"] or "{}")
    splits_map = db.get_reading_splits()
    privacy_overrides = db.get_privacy_overrides()

    # Nejprve sjednotíme `S` čtení bez čísla snímku se stejným domem a rokem na témže svazku, pokud jiný projekt zná snímek
    census_known_scan: dict[tuple[str, str, str, int], str] = {}
    for r in all_readings:
        if r["record_type"] == "S" and r["scan_index"] is not None and r["house_number"] and r["event_year"]:
            key = (r["volume_uid"], normalize_ascii(r["settlement"]), str(r["house_number"]).lower(), int(r["event_year"]))
            census_known_scan.setdefault(key, r["scan_uid"])

    # Seskupení po (scan_uid, record_type) s připojením bezsnímkových sčítacích bloků ke známému snímku
    by_bucket: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in all_readings:
        effective_scan = r["scan_uid"]
        if r["record_type"] == "S" and r["scan_index"] is None and r["house_number"] and r["event_year"]:
            ckey = (r["volume_uid"], normalize_ascii(r["settlement"]), str(r["house_number"]).lower(), int(r["event_year"]))
            if ckey in census_known_scan:
                effective_scan = census_known_scan[ckey]
        by_bucket[(effective_scan, r["record_type"])].append(r)

    # Shlukování na jednotlivé zápisy
    clusters: list[tuple[str, list[dict[str, Any]]]] = []
    for (scan_uid, _rtype), items in sorted(by_bucket.items()):
        local_groups: list[list[dict[str, Any]]] = []
        for item in items:
            placed = False
            for grp in local_groups:
                if any(_readings_belong_together(item, other, splits_map=splits_map) for other in grp):
                    grp.append(item)
                    placed = True
                    break
            if not placed:
                local_groups.append([item])
        for grp in local_groups:
            clusters.append((scan_uid, grp))

    # Načtení lidských ověření (`T3`/`T4`)
    verif_by_entry: dict[str, dict[str, Any]] = {}
    for v in cur.execute("SELECT * FROM verifications ORDER BY verified_at ASC").fetchall():
        verif_by_entry[v["entry_uid"]] = dict(v)

    cur.execute("DELETE FROM consensus_entries")
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()

    consensus_rows: list[dict[str, Any]] = []
    used_entry_uids: set[str] = set()
    for scan_uid, grp in clusters:
        # Stabilní identifikátor `entry_uid` nezávislý na pořadí ingestu (při ručním splitu zahrne i split skupinu)
        first_sorted = sorted(
            grp,
            key=lambda r: (
                r.get("event_date_iso") or "",
                r.get("house_number") or "",
                r.get("source_record_key") or "",
            ),
        )[0]
        # Preferuj sjednocený klíč podle data/domu/druhu, při více zápisech téhož typu na snímku vázaný i na příjmení
        first_persons = (first_sorted.get("_structured") or {}).get("persons") or []
        first_surnames = sorted(_extract_person_stems(first_persons, drop_common_given=True))
        if not first_surnames:
            first_surnames = sorted(_extract_person_stems(first_persons, drop_common_given=False))
        split_tag = splits_map.get(first_sorted["reading_id"], "")
        anchor = first_surnames[0] if first_surnames else first_sorted["source_record_key"]
        entry_uid = "ent_" + stable_hash(
            scan_uid,
            first_sorted["record_type"],
            first_sorted.get("house_number") or "",
            first_sorted.get("event_date_iso") or str(first_sorted.get("event_year") or ""),
            anchor,
            split_tag,
            length=12,
        )
        # Pokud některý z původních readingů již měl přiřazenou verifikaci nebo privacy override pod starým entry_uid, zachovej vazbu
        verif = verif_by_entry.get(entry_uid)
        if not verif and not split_tag:
            for r in grp:
                if r["entry_uid"] in verif_by_entry and r["entry_uid"] not in used_entry_uids:
                    verif = verif_by_entry[r["entry_uid"]]
                    entry_uid = r["entry_uid"]
                    break
        if entry_uid not in privacy_overrides and not split_tag:
            for r in grp:
                if r["entry_uid"] in privacy_overrides and r["entry_uid"] not in used_entry_uids:
                    entry_uid = r["entry_uid"]
                    break
        # Deterministické odlišení kolizních zápisů na témže snímku (např. dvojčata nebo dva sňatky bez čp. ve stejný den)
        if entry_uid in used_entry_uids:
            base_uid = entry_uid
            suffix_idx = 1
            while entry_uid in used_entry_uids:
                entry_uid = "ent_" + stable_hash(
                    base_uid,
                    first_sorted.get("source_record_key") or "",
                    str(suffix_idx),
                    length=12,
                )
                suffix_idx += 1
        used_entry_uids.add(entry_uid)

        for r in grp:
            cur.execute("UPDATE readings SET entry_uid = ? WHERE reading_id = ?", (entry_uid, r["reading_id"]))

        # Seřadit čtení podle kvality (diplomatický přepis má přednost před pouhým shrnutím)
        ranked = sorted(
            grp,
            key=lambda r: (
                1 if (r.get("orig_text") or "").strip() else 0,
                float(r.get("q_score") or 0.0),
                r.get("source_project") or "",
            ),
            reverse=True,
        )
        best = ranked[0]
        distinct_projects = len({r["source_project"] for r in grp})

        # Sloučení osob bez duplicit
        merged_persons: list[dict[str, Any]] = []
        seen_p: set[str] = set()
        for r in ranked:
            for p in json.loads(r["structured_json"] or "{}").get("persons") or []:
                pkey = normalize_ascii(p.get("name") or "")
                if pkey and pkey not in seen_p:
                    seen_p.add(pkey)
                    merged_persons.append(p)

        # Detekce shod a sporů mezi odlišnými projekty
        all_disputes: list[dict[str, Any]] = []
        agreements: list[float] = []
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                if grp[i]["source_project"] == grp[j]["source_project"]:
                    continue
                sim, dlist = _compare_two_readings(grp[i], grp[j])
                agreements.append(sim)
                all_disputes.extend(dlist)

        has_dispute = 1 if all_disputes else 0
        agreement_score = round(sum(agreements) / len(agreements), 3) if agreements else 1.0
        max_q = max(float(r["q_score"]) for r in grp)
        distinct_families = len({_model_family(r) for r in grp})

        if verif:
            final_tier = verif["target_tier"]
            final_q = 1.0 if final_tier == "T4" else max(0.95, max_q)
            has_dispute = 0
            t2_reason = "human_verified"
        elif has_dispute:
            final_tier = "T1"
            final_q = round(min(0.65, max_q), 3)
            t2_reason = ""
        elif distinct_projects >= 2:
            if distinct_families >= 2:
                final_tier = "T2"
                final_q = round(min(0.93, max_q + 0.16), 3)
                t2_reason = "multi_source_diverse"
            elif agreement_score >= 0.75:
                final_tier = "T2"
                final_q = round(min(0.86, max_q + 0.08), 3)
                t2_reason = "multi_source_same_model"
            else:
                final_tier = "T1"
                final_q = round(max_q, 3)
                t2_reason = ""
        else:
            final_tier = "T1"
            final_q = round(max_q, 3)
            t2_reason = ""

        merged_orig = verif["chosen_orig"] if (verif and verif.get("chosen_orig")) else (best.get("orig_text") or "")
        merged_cs = verif["chosen_cs"] if (verif and verif.get("chosen_cs")) else next((r["cs_text"] for r in ranked if r.get("cs_text")), "")
        merged_summary = verif["chosen_summary"] if (verif and verif.get("chosen_summary")) else next((r["summary_text"] for r in ranked if r.get("summary_text")), "")

        crop_box_json = next((r["crop_box_json"] for r in ranked if r.get("crop_box_json")), None)
        row_boxes_json = next((r["row_boxes_json"] for r in ranked if r.get("row_boxes_json")), None)
        permalink = next((r["permalink"] for r in ranked if r.get("permalink")), "")
        scan_index = next((r["scan_index"] for r in ranked if r.get("scan_index") is not None), None)
        is_pub = 1 if any(int(r["is_public_eligible"]) == 1 for r in grp) else 0
        priv_reason = "ok" if is_pub else (best.get("privacy_reason") or "neovereno")
        idx_elig = 1 if any(int(r["matriky_index_eligible"]) == 1 for r in grp) else 0

        ov = privacy_overrides.get(entry_uid)
        if ov and ov[0] == 1:
            is_pub = 0
            idx_elig = 0
            priv_reason = ov[1] or "rucne_soukrome"

        dispute_payload = {
            "disputes": all_disputes,
            "sources": [
                {
                    "reading_id": r["reading_id"],
                    "project": r["source_project"],
                    "record_key": r["source_record_key"],
                    "model_id": r.get("model_id") or "",
                    "model_family": _model_family(r),
                    "q_score": r["q_score"],
                    "orig_text": r["orig_text"],
                    "summary_text": r["summary_text"],
                    "event_date_iso": r["event_date_iso"],
                }
                for r in ranked
            ],
        }

        row_data = {
            "entry_uid": entry_uid,
            "volume_uid": best["volume_uid"],
            "scan_uid": scan_uid,
            "scan_index": scan_index,
            "record_type": best["record_type"],
            "event_date_iso": best.get("event_date_iso") or next((r["event_date_iso"] for r in ranked if r.get("event_date_iso")), None),
            "event_year": best.get("event_year") or next((r["event_year"] for r in ranked if r.get("event_year")), None),
            "settlement": best.get("settlement") or next((r["settlement"] for r in ranked if r.get("settlement")), ""),
            "house_number": best.get("house_number") or next((r["house_number"] for r in ranked if r.get("house_number")), ""),
            "title": best.get("title") or "",
            "merged_orig": merged_orig,
            "merged_cs": merged_cs,
            "merged_summary": merged_summary,
            "persons_json": json.dumps(merged_persons, ensure_ascii=False),
            "crop_box_json": crop_box_json,
            "row_boxes_json": row_boxes_json,
            "reading_count": len(grp),
            "distinct_projects": distinct_projects,
            "agreement_score": agreement_score,
            "final_q_score": final_q,
            "final_tier": final_tier,
            "has_dispute": has_dispute,
            "dispute_details_json": json.dumps(dispute_payload, ensure_ascii=False),
            "triangulation_links_json": "[]",
            "t2_reason": t2_reason,
            "model_diversity": distinct_families,
            "permalink": permalink,
            "is_public_eligible": is_pub,
            "privacy_reason": priv_reason,
            "matriky_index_eligible": idx_elig,
            "updated_at": now,
        }
        consensus_rows.append(row_data)

    for row in consensus_rows:
        cur.execute(
            """INSERT INTO consensus_entries (
                entry_uid, volume_uid, scan_uid, scan_index, record_type,
                event_date_iso, event_year, settlement, house_number, title,
                merged_orig, merged_cs, merged_summary, persons_json,
                crop_box_json, row_boxes_json, reading_count, distinct_projects,
                agreement_score, final_q_score, final_tier, has_dispute,
                dispute_details_json, triangulation_links_json, t2_reason, model_diversity,
                permalink, is_public_eligible, privacy_reason, matriky_index_eligible, updated_at
            ) VALUES (
                :entry_uid, :volume_uid, :scan_uid, :scan_index, :record_type,
                :event_date_iso, :event_year, :settlement, :house_number, :title,
                :merged_orig, :merged_cs, :merged_summary, :persons_json,
                :crop_box_json, :row_boxes_json, :reading_count, :distinct_projects,
                :agreement_score, :final_q_score, :final_tier, :has_dispute,
                :dispute_details_json, :triangulation_links_json, :t2_reason, :model_diversity,
                :permalink, :is_public_eligible, :privacy_reason, :matriky_index_eligible, :updated_at
            )""",
            row,
        )
    db.conn.commit()

    # Křížová triangulace napříč různými archivními skeny (pravidlo většiny osob na archu)
    tri_promoted = triangulate_across_records(db)
    db.rebuild_fts()

    return {
        "entries": len(consensus_rows),
        "disputes": sum(1 for r in consensus_rows if r["has_dispute"] == 1),
        "tier_t2_multi_agent": sum(1 for r in consensus_rows if r["final_tier"] == "T2"),
        "triangulated_promoted": tri_promoted,
    }


def _canonical_person_identity(p: dict[str, Any]) -> tuple[str, str] | None:
    name_norm = normalize_ascii(p.get("name") or "")
    stems = sorted(_normalize_token_stem(t) for t in name_norm.split() if len(t) >= 2)
    bdate = str(p.get("birth_date") or "")
    if len(stems) < 2:
        return None
    return " ".join(stems), bdate


def triangulate_across_records(db: CzarchDB) -> int:
    """Propojí osoby doložené na >= 2 různých skenech podle jména a přesného data narození.

    Povýšení T1 -> T2 provede pouze tehdy, když shodu potvrdí většina osob zápisu
    (u zápisů s > 2 osobami striktní většina, ne jediný hospodář z 10 lidí).
    """
    cur = db.conn.cursor()
    entries = [dict(r) for r in cur.execute("SELECT * FROM consensus_entries").fetchall()]
    by_identity: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for e in entries:
        persons = json.loads(e["persons_json"] or "[]")
        for p in persons:
            ident = _canonical_person_identity(p)
            if ident and len(ident[1]) == 10:
                by_identity[ident].append(e)

    links_by_entry: dict[str, list[dict[str, str]]] = defaultdict(list)
    matched_persons_by_entry: dict[str, set[str]] = defaultdict(set)
    for (name_norm, bdate), group in by_identity.items():
        distinct_scans = {e["scan_uid"] for e in group}
        if len(distinct_scans) < 2:
            continue
        for e in group:
            others = [o for o in group if o["scan_uid"] != e["scan_uid"]]
            matched_persons_by_entry[e["entry_uid"]].add(name_norm)
            for o in others[:4]:
                links_by_entry[e["entry_uid"]].append(
                    {
                        "person": name_norm,
                        "birth_date": bdate,
                        "linked_entry_uid": o["entry_uid"],
                        "linked_scan_uid": o["scan_uid"],
                        "linked_type": o["record_type"],
                        "linked_year": str(o.get("event_year") or ""),
                    }
                )

    promoted = 0
    for e in entries:
        links = links_by_entry.get(e["entry_uid"])
        if not links:
            continue
        persons = json.loads(e["persons_json"] or "[]")
        valid_person_keys = {
            ident[0]
            for p in persons
            if (ident := _canonical_person_identity(p)) is not None
        }
        matched_keys = matched_persons_by_entry.get(e["entry_uid"], set())
        total_p = len(valid_person_keys)
        matched_p = len(matched_keys)
        majority_ok = (total_p <= 2 and matched_p >= 1) or (total_p > 2 and matched_p * 2 > total_p)

        new_tier = e["final_tier"]
        new_q = float(e["final_q_score"])
        new_reason = e.get("t2_reason") or ""
        if e["final_tier"] == "T1" and int(e["has_dispute"]) == 0 and int(e["is_public_eligible"]) == 1 and majority_ok:
            new_tier = "T2"
            new_q = round(min(0.88, new_q + 0.09), 3)
            new_reason = "triangulated_majority"
            promoted += 1
        cur.execute(
            "UPDATE consensus_entries SET triangulation_links_json = ?, final_tier = ?, final_q_score = ?, t2_reason = ? WHERE entry_uid = ?",
            (json.dumps(links, ensure_ascii=False), new_tier, new_q, new_reason, e["entry_uid"]),
        )
    db.conn.commit()
    return promoted
