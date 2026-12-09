"""Sdílená extrakce entit, sloupců a T0 orientačních bodů ze zdrojových dat."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..uri import extract_signature_aliases, parse_portal_url
from ..util import (
    extract_all_full_dates,
    extract_year_range,
    normalize_ascii,
    normalize_place_text,
    normalize_settlement_name,
    parse_historical_date,
    unique_preserve,
)

# Běžná klíčová slova řádků / sloupců, která nejsou jmény osob
_NON_NAME_PREFIXES = (
    "svazek", "list", "strana", "kniha", "rok", "den", "cislo", "obec", "osada",
    "poznamk", "ohlas", "priloh", "zaopat", "pohrb", "nemoc", "pricina", "duvod",
    "naboz", "vyr", "gramot", "povolan", "oddavaj", "krestitel", "kmotr", "svedk",
    "baba", "zkousena", "stav", "narodn", "domovsk", "od kdy", "arch", "byt",
)


_COMMON_GIVEN_NAMES_ASCII: set[str] = {
    "antonin", "josef", "jan", "johann", "frantisek", "franz", "karel", "karl",
    "petr", "pavel", "paul", "jakub", "vaclav", "jiri", "georg", "alois",
    "martin", "matous", "ondrej", "tomas", "jakob", "ignac", "vincent", "vincenc",
    "rudolf", "edvard", "anna", "marie", "maria", "terezie", "theresia",
    "katerina", "barbora", "barbara", "johanna", "amalia", "amalie", "rozalie",
    "bozena", "anezka", "emilie", "alzbeta", "magdalena", "josefa", "frantiska",
    "veronika", "hedvika", "helena", "pavlina", "ludmila", "marketa", "julie", "klara",
}


def extract_columns_from_orig(orig_text: str) -> list[str]:
    """Vytáhne názvy sloupců ve formátu [Název sloupce] z diplomatického přepisu."""
    cols: list[str] = []
    for line in (orig_text or "").splitlines():
        m = re.match(r"^\s*\[([^\]]{2,80})\]", line)
        if m:
            cols.append(m.group(1).strip())
    return unique_preserve(cols)


_MARGINAL_SECTION_RE = re.compile(
    r"^\s*\[(?:Přípisy?|Okraj|Farní lístek[^\]]*)\]",
    re.I,
)


def _extract_houses_from_chunk(s: str) -> list[str]:
    found: list[str] = []
    for pat in (
        r"(?:čp\.?|cp\.?|č\.\s*p\.?|č\.\s*d\.?|čís\.?\s*domu?|číslo\s+domu|číslo\s+domovní|haus[-\s]*nro?\.?)\s*(\d+[a-z]?)",
        r"\[(?:Číslo domu|Haus[-\s]*Nro?\.?)\]\s*(?:[^\d\n]{0,30}?)(\d+[a-z]?)\b",
        r"(?:Dlouhomilov|Medelské|Benkov|Leština|Kolšov|Bludov|Spálov|Bukov|Bratrušov|Neurazy|Srby)\s+(?:čp\.?|č\.?)\s*(\d+[a-z]?)",
        r"\bcp(\d+[a-z]?)\b",
    ):
        for m in re.finditer(pat, s, re.I):
            found.append(m.group(1).lower())
    return found


def extract_house_numbers(*texts: str) -> list[str]:
    """Vytáhne všechna čísla popisná (hlavní text před přípisy a okrajem, např. čp. 29, číslo domovní 13)."""
    primary: list[str] = []
    marginal: list[str] = []
    for raw in texts:
        if not raw:
            continue
        p_lines: list[str] = []
        m_lines: list[str] = []
        for line in str(raw).splitlines():
            if _MARGINAL_SECTION_RE.match(line):
                m_lines.append(line)
            elif "Přípisy:" in line:
                before, _, after = line.partition("Přípisy:")
                p_lines.append(before)
                m_lines.append(after)
            else:
                p_lines.append(line)
        primary.extend(_extract_houses_from_chunk("\n".join(p_lines)))
        if m_lines:
            marginal.extend(_extract_houses_from_chunk("\n".join(m_lines)))
    return unique_preserve([*primary, *marginal])


def extract_settlement_from_texts(*texts: str) -> str:
    """Pokusí se rozpoznat název obce/osady v normalizovaném tvaru."""
    joined = " ".join(t for t in texts if t)
    norm_j = normalize_ascii(joined)
    # Odfiltruj správní / panský kontext (např. „Velkostatek Zábřeh“, „OÚ Šumperk“), aby nepřebil skutečnou obec
    norm_j = re.sub(
        r"\b(?:velkostatek\s+zabreh|panstvi\s+zabreh|okresni\s+urad\s+(?:zabreh|sumperk)|okresni\s+hejtmanstvi\s+(?:zabreh|sumperk)|(?:f\.\s*)?(?:ou|vs)\s+(?:zabreh|sumperk)(?:\s+i)?)\b",
        " ",
        norm_j,
    )
    known = [
        ("medelske", "Medelské"),
        ("dreihofen", "Medelské"),
        ("benkov", "Benkov"),
        ("benke", "Benkov"),
        ("dlouhomilov", "Dlouhomilov"),
        ("lomigsdorf", "Dlouhomilov"),
        ("lestina", "Leština"),
        ("kolsov", "Kolšov"),
        ("bludov", "Bludov"),
        ("brnicko", "Brníčko"),
        ("bratrusov", "Bratrušov"),
        ("lesni albrechtice", "Lesní Albrechtice"),
        ("olbersdorf", "Lesní Albrechtice"),
        ("spalov", "Spálov"),
        ("bukov", "Bukov"),
        ("rozna", "Rožná"),
        ("klokocuvek", "Klokočůvek"),
        ("strazek", "Strážek"),
        ("valterovice", "Valteřovice"),
        ("neurazy", "Neurazy"),
        ("sobesuky", "Soběsuky"),
        ("zabreh", "Zábřeh"),
        ("hulvaky", "Ostrava-Hulváky"),
        ("lesnice", "Lesnice"),
    ]
    for needle, label in known:
        if re.search(rf"\b{re.escape(needle)}\b", norm_j):
            return label
    # Obecný vzor „v Obci čp.“ nebo „obec Obec“
    if m := re.search(r"(?:\bobec|\bves|\bv)\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+(?:\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+)?)\s+čp\.", joined):
        return normalize_settlement_name(m.group(1))
    return ""


def extract_persons_from_text(
    orig_text: str = "",
    summary_text: str = "",
    nazev: str = "",
) -> list[dict[str, Any]]:
    """Extrahuje zmiňované osoby a jejich příjmení z přepisu a shrnutí."""
    persons: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    combined = "\n".join(x for x in (orig_text, summary_text, nazev) if x)

    def add_person(full_name: str, role: str = "", bdate: str = "", bplace: str = "") -> None:
        clean = re.sub(r"\s+", " ", full_name).strip(" ,.;|:-–()[]")
        clean = re.sub(r"\s+(?:st\.|ml\.|starší|mladší)$", "", clean, flags=re.I).strip()
        if len(clean) < 4:
            return
        low = normalize_ascii(clean)
        if any(low.startswith(p) for p in _NON_NAME_PREFIXES):
            return
        words = clean.split()
        if not (2 <= len(words) <= 4):
            return
        if not all(w[0].isupper() for w in words if w not in ("roz.", "ml.", "st.")):
            return
        # Odfiltruj povolání omylem zachycené jako rodiště za rokem (např. „* 1793, Grundbesitzer – vlastník“)
        bp_clean = re.sub(r",?\s*(?:křtěn|pohřben)[^,;]*", "", bplace, flags=re.I)
        bp_clean = normalize_place_text(bp_clean).strip(" ,;-–")
        bp_low = normalize_ascii(bp_clean)
        if (
            any(k in bp_low for k in ("grundbesitzer", "vlastnik", "rolnik", "sedlak", "domkar", "vymenkar", "podruh", "kojak", "celedin", "sluzka"))
            or any(tok in bp_low for tok in ("†", "fol.", "str.", "pag.", "sn."))
            or (bp_clean and not re.search(r"[a-záčďéěíňóřšťúůýžäöüß]{3,}", bp_clean, re.I))
        ):
            bp_clean = ""
        key = normalize_ascii(clean)
        iso_b, yr_b = parse_historical_date(bdate)
        if key not in by_key:
            item = {
                "name": clean,
                "surname": words[-1],
                "given_name": " ".join(words[:-1]),
                "role": role,
                "birth_date": iso_b or bdate,
                "birth_year": yr_b,
                "birth_place": bp_clean,
            }
            by_key[key] = item
            persons.append(item)
        else:
            existing = by_key[key]
            if not existing.get("role") and role:
                existing["role"] = role
            if not existing.get("birth_date") and (iso_b or bdate):
                existing["birth_date"] = iso_b or bdate
            if not existing.get("birth_year") and yr_b:
                existing["birth_year"] = yr_b
            if not existing.get("birth_place") and bp_clean:
                existing["birth_place"] = bp_clean

    # 1) Řádky sčítacích archů: „1. Dvořák Josef | ... | 3. června 1879 | Dlouhomilov“
    for line in (orig_text or "").splitlines():
        if re.match(r"^\s*\d+\.\s+", line) and "|" in line:
            parts = [p.strip() for p in re.sub(r"^\s*\d+\.\s+", "", line).split("|")]
            if parts:
                name_part = re.sub(r"^(?:P\.\s+|Dr\.\s+)", "", parts[0])
                bdate = ""
                bplace = ""
                for cell in parts[1:]:
                    if re.search(r"\b1[789]\d{2}\b", cell) and not bdate:
                        bdate = cell
                    elif bdate and not bplace and not any(k in normalize_ascii(cell) for k in ("katol", "ceska", "nemecka", "zenat", "vdan", "svobod", "vdov")):
                        bplace = cell.split(",")[0].strip()
                add_person(name_part, role=parts[1] if len(parts) > 1 else "", bdate=bdate, bplace=bplace)

    # 2) Označené role ve sloupcích matriky ([Ženich], [Nevěsta], [Otec], [Matka], [Jméno zemřelého])
    for line in (orig_text or "").splitlines():
        m = re.match(r"^\s*\[(Ženich|Nevěsta|Jméno zemřelého|Jméno zemřelé|Otec|Matka|Křtěnec|Jméno křtěnce)[^\]]*\]\s*(.+)$", line, re.I)
        if m:
            role = m.group(1)
            body = m.group(2).split(",")[0].split("|")[0].strip()
            body = re.sub(r"\s*\([^)]*\)", "", body).strip()
            body = re.split(r"\s+v\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]", body)[0].strip()
            b_words = body.split()
            if len(b_words) == 2:
                w0_n, w1_n = normalize_ascii(b_words[0]), normalize_ascii(b_words[1])
                if w1_n in _COMMON_GIVEN_NAMES_ASCII and w0_n not in _COMMON_GIVEN_NAMES_ASCII:
                    body = f"{b_words[1]} {b_words[0]}"
            b_m = re.search(r"nar\.\s*(\d{1,2}\.\s*[a-záčďéěíňóřšťúůýž.]+\s*\d{4})\s*(?:v\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+))?", m.group(2), re.I)
            add_person(body, role=role, bdate=b_m.group(1) if b_m else "", bplace=(b_m.group(2) or "") if b_m else "")

    # 3) Jména se závorkou (* datum místo) ze shrnutí nebo timeline
    up_ch = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽÄÖÜ"
    lo_ch = "a-záčďéěíňóřšťúůýžäöüß"
    name_date_pat = re.compile(
        rf"([{up_ch}][{lo_ch}]+(?:\s+[{up_ch}][{lo_ch}]+){{1,3}})\s*\(\s*\*\s*([^)]+)\)"
    )
    for m in name_date_pat.finditer(combined):
        inside = m.group(2).strip()
        birth_part = re.split(r"[,;]\s*(?:†|\+|zemř\.|fol\.|str\.|pag\.|sn\.|křtěn)", inside, maxsplit=1, flags=re.I)[0].strip()
        iso_b, _ = parse_historical_date(birth_part)
        place_guess = re.sub(r"^[0-9.\s]+(?:[IVX]+\.\s*)?(?:\d{4})?\s*", "", birth_part).strip(" ,")
        add_person(m.group(1), bdate=iso_b or birth_part, bplace=place_guess)

    # 4) Obecný fallback jmen ze shrnutí/názvu
    for m in re.finditer(rf"\b([{up_ch}][{lo_ch}]{{2,}}\s+[{up_ch}][{lo_ch}]{{2,}}(?:\s+[{up_ch}][{lo_ch}]{{2,}})?)\b", summary_text or nazev):
        add_person(m.group(1))

    return persons


def extract_priest_or_scribe(orig_text: str) -> str:
    """Extrahuje jméno oddávajícího / křtícího / faráře ze zápisu."""
    for line in (orig_text or "").splitlines():
        if re.match(r"^\s*\[(?:Oddávající|Křtil|Křestitel|Des Taufenden|Zaopatřil)[^\]]*\]\s*(.+)$", line, re.I):
            m = re.match(r"^\s*\[[^\]]+\]\s*(.+)$", line)
            if m:
                val = m.group(1).split(".")[0].strip()
                return val[:120]
    return ""


def ingest_landmarks_from_volume_description(
    db: CzarchDB,
    volume_uid: str,
    popis: str,
    source_project: str,
    is_public_eligible: int = 1,
) -> int:
    """Vytěží orientační body (T0) z popisu svazku v `svazky.json`."""
    if not popis:
        return 0
    count = 0
    # Např. „1889 = sn. 89“, „1915 sn. 92“, „sn. 144–145 (1889)“, „rejstřík sn. 322–324“
    for m in re.finditer(r"\b(1[5-9]\d{2})(?:\s*[–-]\s*(1[5-9]\d{2}))?\s*(?:=|na)?\s*~?\s*sn\.?\s*(\d+)(?:\s*[–-]\s*(\d+))?", popis, re.I):
        y1 = int(m.group(1))
        y2 = int(m.group(2)) if m.group(2) else y1
        s1 = int(m.group(3))
        s2 = int(m.group(4)) if m.group(4) else None
        db.upsert_landmark(
            volume_uid=volume_uid,
            scan_index=s1,
            scan_end=s2,
            landmark_type="year_start",
            year_from=y1,
            year_to=y2,
            note=m.group(0).strip(),
            source_project=source_project,
            is_public_eligible=is_public_eligible,
        )
        count += 1

    # Oddíly obcí: „Bukov sn. 127“, „Lesní Albrechtice ... sn. 77–110“
    for m in re.finditer(r"([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+(?:\s+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+)?)\s+(?:od\s+|kolem\s+)?~?\s*sn\.?\s*(\d+)", popis):
        place = m.group(1).strip()
        if normalize_ascii(place) in ("rejstrik", "index", "list", "str", "pag", "fol", "od", "do"):
            continue
        s1 = int(m.group(2))
        db.upsert_landmark(
            volume_uid=volume_uid,
            scan_index=s1,
            landmark_type="section_start",
            place=place,
            note=m.group(0).strip(),
            source_project=source_project,
            is_public_eligible=is_public_eligible,
        )
        count += 1

    # Rejstříky: „rejstřík sn. 341–349“, „I-Z (sn. 341–349)“
    for m in re.finditer(r"(?:rejstřík|index|I-[NOZ])\s*(?:\([^)]*\)\s*)?(?:od|na)?\s*\(?~?\s*sn\.?\s*(\d+)(?:\s*[–-]\s*(\d+))?", popis, re.I):
        s1 = int(m.group(1))
        s2 = int(m.group(2)) if m.group(2) else None
        db.upsert_landmark(
            volume_uid=volume_uid,
            scan_index=s1,
            scan_end=s2,
            landmark_type="index_start",
            record_type="I",
            note=m.group(0).strip(),
            source_project=source_project,
            is_public_eligible=is_public_eligible,
        )
        count += 1
    return count


def ingest_research_log_landmarks(
    db: CzarchDB,
    log_path: str | Path,
    source_project: str,
) -> int:
    """Vytěží orientační body `T0` a negativně prohledané rozsahy z `data/research_log.md`."""
    p = Path(log_path)
    if not p.exists():
        return 0
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    count = 0
    for line in lines:
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 6 or cells[0] in ("#", "---") or set(cells[0]) <= {"-"}:
            continue
        zdroj = cells[2] if len(cells) > 2 else ""
        rozsah = cells[3] if len(cells) > 3 else ""
        hledano = cells[4] if len(cells) > 4 else ""
        vysledek = cells[5] if len(cells) > 5 else ""

        if not zdroj or zdroj in ("–", "-"):
            continue
        aliases = extract_signature_aliases(archiv_text=zdroj, svazek_text=zdroj)
        if not aliases:
            continue
        volume_uid = db.resolve_volume_uid(zdroj)
        if not volume_uid:
            # Zaregistrujeme svazek ze signatury deníku jako navigační kostru
            y_from, y_to = extract_year_range(f"{zdroj} {rozsah}")
            priv = evaluate_public_eligibility("I", y_to, archiv_text=zdroj, svazek_text=zdroj)
            if not priv.eligible and priv.reason.startswith("chybi_verejny"):
                continue
            volume_uid = db.resolve_or_register_volume(
                archiv_text=zdroj,
                svazek_text=zdroj,
                is_public_eligible=1 if priv.eligible else 0,
                privacy_reason=priv.reason,
            )

        vol_row = db.conn.execute("SELECT is_public_eligible FROM volumes WHERE volume_uid = ?", (volume_uid,)).fetchone()
        is_pub = int(vol_row["is_public_eligible"]) if vol_row else 1
        combined = f"{rozsah} ; {vysledek}"
        is_negative = bool(re.search(r"\bnenalezeno\b", vysledek, re.I))

        # Rozsahy snímků „sn. 42–48“, „sn. 101–105“
        for m in re.finditer(r"sn\.?\s*(\d+)\s*[–-]\s*(\d+)", combined, re.I):
            s1, s2 = int(m.group(1)), int(m.group(2))
            y1, y2 = extract_year_range(rozsah)
            db.upsert_landmark(
                volume_uid=volume_uid,
                scan_index=s1,
                scan_end=s2,
                landmark_type="negative_search" if is_negative else "section_start",
                year_from=y1,
                year_to=y2,
                note=f"{hledano}: {rozsah}"[:240],
                source_project=source_project,
                is_public_eligible=is_pub,
            )
            count += 1

        # Konkrétní roky a snímky ve výsledku „r. 1908 je na sn. 40“, „1884 = sn. 32“
        for m in re.finditer(r"\b(1[5-9]\d{2})\s*(?:je\s+na|=|→)?\s*~?\s*sn\.?\s*(\d+)", combined, re.I):
            yr, sn = int(m.group(1)), int(m.group(2))
            db.upsert_landmark(
                volume_uid=volume_uid,
                scan_index=sn,
                landmark_type="year_start",
                year_from=yr,
                year_to=yr,
                note=m.group(0),
                source_project=source_project,
                is_public_eligible=is_pub,
            )
            count += 1

        # Zjištěné chyby rejstříku
        if "rejstřík" in normalize_ascii(vysledek) and ("chybn" in normalize_ascii(vysledek) or "chyb" in normalize_ascii(vysledek)):
            sn_m = re.search(r"sn\.?\s*(\d+)", combined, re.I)
            db.upsert_landmark(
                volume_uid=volume_uid,
                scan_index=int(sn_m.group(1)) if sn_m else None,
                landmark_type="folio_note",
                note=vysledek[:260],
                source_project=source_project,
                is_public_eligible=is_pub,
            )
            count += 1

    return count
