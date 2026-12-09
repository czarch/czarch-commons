"""Ingestér pro obecní/domovní databázi projektu Dlouhomilov (`data/houses.js` + `CHYBEJICI.md`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..bbox import estimate_census_row_boxes
from ..citations import clean_volume_signature, parse_archival_citation_fields
from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..quality import score_single_reading
from ..util import (
    extract_all_full_dates,
    normalize_ascii,
    normalize_place_text,
    normalize_settlement_name,
    parse_historical_date,
    stable_hash,
)
from .common import (
    extract_house_numbers,
    extract_persons_from_text,
    extract_settlement_from_texts,
)

# Známé permalinky sčítacích svazků ZAO Opava pro Dlouhomilov a Medelské
KNOWN_CENSUS_URLS: dict[tuple[int, str], tuple[str, str]] = {
    (1857, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/91C1E53CCD0611E2AE0E0019D13F29DB",
        "Sčítání lidu 1857, Okresní úřad Zábřeh, Dlouhomilov čp. 1–80, inv. č. 1299, kart. 253",
    ),
    (1869, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/ECB9E72ECDD211E2AE0F0019D13F29DB",
        "Sčítání lidu 1869, Okresní úřad Zábřeh, Dlouhomilov čp. 1–80, inv. č. 1392, kart. 300",
    ),
    (1880, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/D36C5F62DA6211E2AE1C0019D13F29DB",  # fallback jen pokud chybí; pro 1880 inv. 1476 nemá permalink v houses.js
        "",
    ),
    (1900, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/8DBB29D6D34511E2AE150019D13F29DB",
        "Sčítání lidu 1900, Okresní úřad Zábřeh, Dlouhomilov, inv. č. 1664, kart. 397",
    ),
    (1910, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/F54C897CD72E11E2AE190019D13F29DB",
        "Sčítání lidu 1910, Okresní úřad Zábřeh, Dlouhomilov čp. 1–115, inv. č. 1765, kart. 436",
    ),
    (1921, "dlouhomilov"): (
        "https://digi.archives.cz/da/permalink/D36C5F62DA6211E2AE1C0019D13F29DB",
        "Sčítání lidu 1921, Okresní úřad Zábřeh, Dlouhomilov a Medelské, inv. č. 1863, fascikl 3",
    ),
}
# 1880 nemá v Genealogii/Dlouhomilov permalink, proto použijeme čistou signaturní identitu bez falešného URL
KNOWN_CENSUS_URLS.pop((1880, "dlouhomilov"), None)


def _extract_scan_number_from_text(*texts: str) -> int | None:
    """Vytáhne číslo snímku ze zdrojové citace nebo názvu souboru (`snímek 0160`, `_1921_0160.jpg`)."""
    for raw in texts:
        if not raw:
            continue
        s = str(raw)
        if m := re.search(r"sním(?:ek|ky)\s+(\d{1,4})", s, re.I):
            val = int(m.group(1))
            if 1 <= val < 1500:
                return val
        if m := re.search(r"\bsn\.?\s*(\d{1,4})\b", s, re.I):
            val = int(m.group(1))
            if 1 <= val < 1500:
                return val
        if m := re.search(r"_(?:1857|1869|1880|1890|1900|1910|1921)_(\d{4})(?:_byt\d+)?\.jpg$", s, re.I):
            val = int(m.group(1))
            if 1 <= val < 1500:
                return val
        if m := re.search(r"_(\d{4})\.jpg$", s, re.I):
            val = int(m.group(1))
            if 1 <= val < 1500:
                return val
    return None


def _build_census_orig_text(house_label: str, settlement: str, census_block: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Vytvoří strukturovaný tabulkový přepis obyvatel sčítacího archu a extrahuje osoby."""
    year = census_block.get("year") or ""
    cdate = census_block.get("censusDate") or census_block.get("date") or str(year)
    lines = [f"[Sčítací arch {year} | {settlement} čp. {house_label} | {cdate}]"]
    persons: list[dict[str, Any]] = []
    for idx, inh in enumerate(census_block.get("inhabitants") or [], start=1):
        name = (inh.get("name") or "").strip()
        rel = (inh.get("relation") or inh.get("position") or "").strip()
        bdate = (inh.get("birthDate") or str(inh.get("birthYear") or "")).strip()
        bplace = normalize_place_text(inh.get("birthPlace") or "").strip()
        occ = (inh.get("occupation") or "").strip()
        relig = (inh.get("religion") or "").strip()
        nat = (inh.get("nationality") or "").strip()
        lit = (inh.get("literacy") or "").strip()
        cols = [p for p in (name, rel, bdate, bplace, relig, nat, occ, lit) if p]
        lines.append(f"{idx}. " + " | ".join(cols))

        clean_name = re.sub(r"\s*\([^)]*\)", "", name).strip()
        clean_name = re.sub(r"^(?:P\.\s+|Dr\.\s+)", "", clean_name).strip()
        words = clean_name.split()
        iso_b, yr_b = parse_historical_date(bdate)
        persons.append(
            {
                "name": clean_name or name,
                "surname": words[-1] if words else "",
                "given_name": " ".join(words[:-1]) if len(words) > 1 else "",
                "role": rel,
                "birth_date": iso_b or bdate,
                "birth_year": yr_b,
                "birth_place": bplace,
                "occupation": occ,
            }
        )
    return "\n".join(lines), persons


def _infer_timeline_record_type(source: str, owner: str, event: str) -> str:
    txt = normalize_ascii(f"{source} {owner} {event}")
    # Primární druh zápisu (i když citace na konci zmiňuje v závorce „(rejstřík sn. 146)“)
    if any(k in txt for k in ("matrika oddan", "matricni zapis snatk", "snatek", "(o 1")) or "×" in f"{owner} {event}":
        return "O"
    if any(k in txt for k in ("matrika zemrel", "matricni zapis umrt", "umrti", "(z 1")) or "†" in f"{owner} {event}":
        return "Z"
    if any(k in txt for k in ("matrika narozen", "krest", "(n 1")):
        return "N"
    if "rejstrik" in txt or "i-z" in txt or "i-o" in txt or "i-n" in txt:
        return "I"
    if "scitani" in txt or "scitaci" in txt:
        return "S"
    if "grunt" in txt or "pozemkov" in txt:
        return "G"
    if "lanov" in txt or "rektifik" in txt or "katastr" in txt:
        return "K"
    return "J"


def _split_timeline_multi_scan(tm: dict[str, Any]) -> list[tuple[int | None, str, str]]:
    """Rozdělí sdružené timeline položky typu `snímky 175 a 177` na jednotlivé snímky."""
    src = tm.get("source") or ""
    event = tm.get("event") or ""
    owner = tm.get("owner") or ""
    m = re.search(r"snímky\s+(\d+)\s+a\s+(\d+)", src, re.I)
    if m and "1938" in event and "1940" in event:
        s1, s2 = int(m.group(1)), int(m.group(2))
        sentences = [s.strip() for s in re.split(r"(?<=\.)\s+(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])", event) if s.strip()]
        e1 = next((s for s in sentences if "1938" in s), event)
        e2 = next((s for s in sentences if "1940" in s), event)
        return [
            (s1, "1938", e1),
            (s2, "1940", e2),
        ]
    return [(_extract_scan_number_from_text(src, tm.get("scanFile") or ""), str(tm.get("year") or ""), event)]


def ingest_dlouhomilov_project(
    db: CzarchDB,
    project_dir: str | Path,
    project_name: str | None = None,
    reference_year: int | None = None,
    default_model: str = "",
) -> dict[str, int]:
    """Načte obecní databázi Dlouhomilov (`data/houses.js`) a poznámky (`CHYBEJICI.md`)."""
    root = Path(project_dir)
    houses_path = root / "data" / "houses.js"
    if not houses_path.exists():
        raise FileNotFoundError(f"Chybí {houses_path}")

    raw_js = houses_path.read_text(encoding="utf-8")
    houses = json.loads(raw_js[raw_js.index("[") : raw_js.rindex("]") + 1])
    proj = project_name or root.name

    readings_count = 0
    landmarks_count = 0
    private_filtered = 0

    for house in houses:
        hid = house.get("id") or "unknown"
        house_nr = str(house.get("number") or "").strip()
        if not house_nr and (m := re.search(r"(\d+[a-z]?)$", hid)):
            house_nr = m.group(1)
        default_sett = normalize_settlement_name(house.get("settlement") or "")
        if not default_sett:
            if hid.startswith("medelske"):
                default_sett = "Medelské"
            elif hid.startswith("benkov"):
                default_sett = "Benkov"
            else:
                default_sett = "Dlouhomilov"

        # 1) Sčítací operáty (1857–1921)
        for c in house.get("census") or []:
            year = c.get("year")
            if isinstance(year, str) and year.isdigit():
                year = int(year)
            sett = normalize_settlement_name(c.get("settlement") or default_sett)
            c_house = str(c.get("houseNumber") or house_nr or hid)
            src_text = c.get("archiveSource") or c.get("source") or ""
            scan_file = c.get("scanFile") or ""

            sett_ascii = normalize_ascii(sett)
            unit_sett = "dlouhomilov" if sett_ascii in ("dlouhomilov", "medelske") else sett_ascii
            known_url, known_title = KNOWN_CENSUS_URLS.get((year, unit_sett), ("", ""))
            if not src_text and known_title:
                src_text = known_title
            elif not src_text:
                src_text = f"ZAO Opava / SOkA Šumperk, Sčítání lidu {year}, obec {sett}"

            inv_m = re.search(r"inv_c_(\d+)|inv\.?\s*č\.?\s*(\d+)", f"{src_text} {scan_file}", re.I)
            inv_str = (inv_m.group(1) or inv_m.group(2)) if inv_m else ""
            vol_title = clean_volume_signature(known_title or src_text)
            is_benkov = unit_sett == "benkov"
            census_fund_name = "Okresní úřad Šumperk – I" if is_benkov else "Okresní úřad Zábřeh"
            census_fund_abbr = "f. OÚ Šumperk I" if is_benkov else "f. OÚ Zábřeh"
            census_nad = "999" if is_benkov else "1000"
            parsed_cit = parse_archival_citation_fields(
                "za-opava",
                archiv_text="SOkA Šumperk",
                svazek_text=vol_title,
                signature=f"{src_text} {scan_file}",
                record_type="S",
                places=[sett],
                scan_filename=scan_file,
            )

            priv_vol = evaluate_public_eligibility(
                "S",
                year if isinstance(year, int) else None,
                url=known_url,
                source_status="doc",
                archiv_text=src_text,
                svazek_text=vol_title,
                reference_year=reference_year,
            )

            vol_uid = db.resolve_or_register_volume(
                archiv_text="SOkA Šumperk",
                svazek_text=vol_title,
                url=known_url,
                signature=f"inv. č. {inv_str}" if inv_str else vol_title,
                places=[sett],
                records={"S": str(year)} if year else {},
                scan_filename=scan_file,
                settlement=sett,
                year=year if isinstance(year, int) else None,
                record_type="S",
                is_public_eligible=1 if priv_vol.eligible else 0,
                privacy_reason=priv_vol.reason,
                archive_branch="SOkA Šumperk",
                fund_name=census_fund_name,
                fund_abbr=census_fund_abbr,
                nad_number=census_nad,
                inv_no=inv_str or parsed_cit["inv_no"],
                box_no=parsed_cit["box_no"],
            )

            scan_idx = _extract_scan_number_from_text(src_text, c.get("sourceScan") or "", scan_file)
            # Poznámka ke starým pořadovým číslům 0584–0723 z CHYBEJICI.md (pokud nejsou z permalinku)
            is_legacy_seq = bool(scan_idx and 584 <= scan_idx <= 723 and year == 1921 and "snímek" not in src_text.lower())
            scan_label = f"{sett}_cp{c_house}_{year}" if scan_idx is None else str(scan_idx)
            scan_uid = db.upsert_scan(
                volume_uid=vol_uid,
                scan_index=scan_idx,
                scan_label=scan_label,
                permalink=known_url,
            )

            orig_text, persons = _build_census_orig_text(c_house, sett, c)
            inh_names = ", ".join(p["name"] for p in persons[:6])
            summary = normalize_place_text(
                c.get("note")
                or f"Sčítání {year}, {sett} čp. {c_house}: {len(persons)} osob ({inh_names})."
            )
            row_labels = [f"{p['name']} ({p.get('role') or 'obyvatel'})" for p in persons]
            row_boxes = estimate_census_row_boxes(row_labels)

            preview_path = ""
            if scan_file:
                cand = root / scan_file
                if cand.exists():
                    preview_path = str(cand)

            cdate_raw = c.get("censusDate") or c.get("date") or str(year or "")
            date_iso, ev_year = parse_historical_date(cdate_raw)
            ev_year = ev_year or (year if isinstance(year, int) else None)
            read_method = "full_res_split" if scan_file else "census_table"
            q_score, uflags = score_single_reading(
                orig_text=orig_text,
                cs_text="",
                summary_text=summary,
                source_status="doc",
                has_crop_box=True,
                settlement=sett,
                read_method=read_method,
                record_type="S",
                event_year=ev_year,
                persons=persons,
            )
            if is_legacy_seq:
                uflags.append("poradove_cislo_archu_0584_0723")

            rec_key = f"{hid}_census_{year}_{scan_idx or 'noscan'}"
            db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": scan_uid,
                    "scan_index": scan_idx,
                    "source_project": proj,
                    "source_adapter": "dlouhomilov",
                    "source_record_key": rec_key,
                    "model_id": str(c.get("model") or default_model or "dlouhomilov/census-workflow").strip(),
                    "read_method": read_method,
                    "record_type": "S",
                    "event_date_raw": cdate_raw,
                    "event_date_iso": date_iso,
                    "event_year": ev_year,
                    "settlement": sett,
                    "house_number": c_house,
                    "title": c.get("scanTitle") or f"Sčítání {ev_year} – {sett} čp. {c_house}",
                    "orig_text": orig_text,
                    "cs_text": summary,
                    "summary_text": summary,
                    "structured": {
                        "persons": persons,
                        "dates": extract_all_full_dates(orig_text),
                        "house_numbers": [c_house],
                        "columns": ["Jméno", "Vztah", "Datum narození", "Místo narození", "Vyznání", "Národnost", "Povolání", "Gramotnost"],
                    },
                    "crop_box": [0.02, 0.02, 0.98, 0.95],
                    "row_boxes": row_boxes,
                    "source_status": "doc",
                    "uncertainty_flags": uflags,
                    "q_score": q_score,
                    "tier": "T1",
                    "local_preview_path": preview_path,
                    "permalink": known_url,
                    "is_public_eligible": 1 if priv_vol.eligible else 0,
                    "privacy_reason": priv_vol.reason,
                    "matriky_index_eligible": 0,
                }
            )
            readings_count += 1

            if scan_idx is not None:
                db.upsert_landmark(
                    volume_uid=vol_uid,
                    scan_index=scan_idx,
                    landmark_type="house_sheet",
                    record_type="S",
                    year_from=ev_year,
                    year_to=ev_year,
                    place=sett,
                    house_number=c_house,
                    note="sekvenční číslo archu (ověřit v prohlížeči)" if is_legacy_seq else f"{sett} čp. {c_house}",
                    source_project=proj,
                    is_public_eligible=1 if priv_vol.eligible else 0,
                )
                landmarks_count += 1

        # 2) Matriční, gruntovní a katastrální položky v `timeline`
        for tm_idx, tm in enumerate(house.get("timeline") or []):
            src = tm.get("source") or ""
            archive_url = tm.get("archiveUrl") or ""
            owner = tm.get("owner") or ""
            scan_file = tm.get("scanFile") or ""
            # Zpracujeme položky s konkrétním snímkem, archivním URL nebo signaturou
            if not (archive_url or re.search(r"sn(?:ímek|ímky|\.?\s*\d+)|sign\.?\s+[A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+", src, re.I)):
                continue
            rtype = _infer_timeline_record_type(src, owner, tm.get("event") or "")
            parts = _split_timeline_multi_scan(tm)
            for sub_i, (scan_idx, sub_year_txt, sub_event) in enumerate(parts):
                full_text = f"{owner} — {sub_event}" if owner else sub_event
                dates_found = extract_all_full_dates(full_text)
                date_iso, ev_year = parse_historical_date(dates_found[0] if dates_found else sub_year_txt)
                if not ev_year:
                    _, ev_year = parse_historical_date(str(tm.get("year") or ""))

                st = "doc" if tm.get("sourceType", "verified") == "verified" else "prob"
                if "pomocník" in src.lower() or "nejist" in full_text.lower():
                    st = "prob"

                priv = evaluate_public_eligibility(
                    rtype,
                    ev_year,
                    url=archive_url,
                    source_status=st,
                    archiv_text=src,
                    svazek_text=src,
                    reference_year=reference_year,
                )
                if not priv.eligible:
                    private_filtered += 1

                cleaned_src = clean_volume_signature(src)
                vol_uid = db.resolve_or_register_volume(
                    archiv_text=src,
                    svazek_text=cleaned_src,
                    url=archive_url,
                    signature=cleaned_src,
                    places=[default_sett],
                    scan_filename=scan_file,
                    settlement=default_sett,
                    year=ev_year,
                    record_type=rtype,
                    is_public_eligible=1 if priv.eligible else 0,
                    privacy_reason=priv.reason,
                )
                scan_uid = db.upsert_scan(
                    volume_uid=vol_uid,
                    scan_index=scan_idx,
                    scan_label=f"{hid}_tm{tm_idx}_{sub_i}",
                    permalink=archive_url,
                )

                houses_found = extract_house_numbers(full_text, src)
                if house_nr and house_nr not in houses_found:
                    houses_found.insert(0, house_nr)
                sett = extract_settlement_from_texts(full_text) or default_sett
                persons = extract_persons_from_text("", full_text, owner)

                preview_path = ""
                if scan_file:
                    cand = root / scan_file
                    if cand.exists():
                        preview_path = str(cand)

                q_score, uflags = score_single_reading(
                    orig_text="",
                    cs_text=normalize_place_text(full_text),
                    summary_text=normalize_place_text(full_text),
                    source_status=st,
                    has_crop_box=False,
                    settlement=sett,
                    read_method="timeline_summary",
                    record_type=rtype,
                    event_year=ev_year,
                    persons=persons,
                )

                rec_key = f"{hid}_tl_{tm_idx}_{sub_i}_{stable_hash(src, full_text, length=8)}"
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": scan_uid,
                        "scan_index": scan_idx,
                        "source_project": proj,
                        "source_adapter": "dlouhomilov",
                        "source_record_key": rec_key,
                        "model_id": str(tm.get("model") or default_model or "dlouhomilov/timeline").strip(),
                        "read_method": "timeline_summary",
                        "record_type": rtype,
                        "event_date_raw": dates_found[0] if dates_found else sub_year_txt,
                        "event_date_iso": date_iso,
                        "event_year": ev_year,
                        "settlement": sett,
                        "house_number": houses_found[0] if houses_found else house_nr,
                        "title": normalize_place_text(tm.get("scanTitle") or owner or f"{sett} čp. {house_nr}"),
                        "orig_text": "",
                        "cs_text": normalize_place_text(full_text),
                        "summary_text": normalize_place_text(full_text),
                        "structured": {
                            "persons": persons,
                            "dates": dates_found,
                            "house_numbers": houses_found,
                        },
                        "crop_box": None,
                        "source_status": st,
                        "uncertainty_flags": uflags,
                        "q_score": q_score,
                        "tier": "T1",
                        "local_preview_path": preview_path,
                        "permalink": archive_url,
                        "is_public_eligible": 1 if priv.eligible else 0,
                        "privacy_reason": priv.reason,
                        "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
                    }
                )
                readings_count += 1

    # 3) CHYBEJICI.md: prázdné ruby a sběrné archy pro sčítání 1921 (inv. č. 1863)
    chybejici = root / "pracovni" / "scitani_1921" / "CHYBEJICI.md"
    if chybejici.exists():
        vol_uid_1921 = db.resolve_or_register_volume(
            archiv_text="SOkA Šumperk",
            svazek_text=KNOWN_CENSUS_URLS[(1921, "dlouhomilov")][1],
            url=KNOWN_CENSUS_URLS[(1921, "dlouhomilov")][0],
            signature="inv. č. 1863, fascikl 3",
            places=["Dlouhomilov", "Medelské"],
            records={"S": "1921"},
            settlement="Dlouhomilov",
            year=1921,
            record_type="S",
            archive_branch="SOkA Šumperk",
            fund_name="Okresní úřad Zábřeh",
            fund_abbr="f. OÚ Zábřeh",
            nad_number="1000",
            inv_no="1863",
            box_no="fasc. 3",
        )
        for line in chybejici.read_text(encoding="utf-8", errors="replace").splitlines():
            if m := re.match(r"^\s*-\s*(\d{2,4})\s*=\s*(.+)$", line):
                sn = int(m.group(1))
                desc = m.group(2).strip()
                ltype = "blank_scan" if "prázdný" in desc.lower() else "house_sheet"
                db.upsert_landmark(
                    volume_uid=vol_uid_1921,
                    scan_index=sn,
                    landmark_type=ltype,
                    record_type="S",
                    year_from=1921,
                    year_to=1921,
                    place="Medelské",
                    note=desc,
                    source_project=proj,
                    is_public_eligible=1,
                )
                landmarks_count += 1

    return {
        "volumes": len(KNOWN_CENSUS_URLS),
        "readings": readings_count,
        "landmarks": landmarks_count,
        "private_filtered": private_filtered,
    }
