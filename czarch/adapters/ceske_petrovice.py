"""Ingestér pro obecní/historický projekt České Petrovice (ARON SOA Hradec Králové)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..bbox import estimate_census_row_boxes
from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..quality import score_single_reading
from ..util import (
    extract_all_full_dates,
    extract_year_range,
    normalize_place_text,
    parse_historical_date,
    stable_hash,
)
from .common import extract_house_numbers, extract_persons_from_text

SETTLEMENT_CP = "České Petrovice"
ARCHIVE_TEXT_CP = "SOA Hradec Králové (ARON)"


def _compress_scan_ranges(scans: list[int]) -> list[tuple[int, int]]:
    """Sloučí seřazený seznam čísel snímků na souvislé intervaly `(start, end)`."""
    nums = sorted({int(s) for s in scans if isinstance(s, int) or str(s).isdigit()})
    if not nums:
        return []
    ranges: list[tuple[int, int]] = []
    start = end = nums[0]
    for n in nums[1:]:
        if n <= end + 1:
            end = n
        else:
            ranges.append((start, end))
            start = end = n
    ranges.append((start, end))
    return ranges


def _resolve_local_file(root: Path, raw_path: str | None) -> str:
    """Ověří lokální cestu náhledu vůči kořenu projektu (včetně převodu absolutních cest ze starších výpisů)."""
    if not raw_path:
        return ""
    cand = Path(raw_path)
    if cand.exists() and cand.is_file():
        return str(cand)
    # Pokus o relativizaci od názvu projektu / podsložek zdroje / vyrezy
    norm = str(raw_path).replace("\\", "/")
    for marker in ("zdroje/", "vyrezy/"):
        if marker in norm:
            rel = marker + norm.split(marker, 1)[1]
            p2 = root / rel
            if p2.exists() and p2.is_file():
                return str(p2)
    p3 = root / norm.lstrip("/")
    if p3.exists() and p3.is_file():
        return str(p3)
    return ""


def _find_census_preview(root: Path, year: int, cp: Any, scan_idx: int | None = None) -> str:
    """Najde existující lokální náhled sčítacího archu v `zdroje/` nebo `vyrezy/`."""
    zdroje = root / "zdroje"
    vyrezy = root / "vyrezy"
    cp_str = str(cp).lower() if cp is not None else ""
    if zdroje.exists():
        if year == 1921 and cp_str:
            for p in sorted(zdroje.glob(f"scitani_1921_cp{cp_str}_*.jpg")):
                return str(p)
        if year == 1910 and scan_idx is not None:
            cand = zdroje / f"scitani_1910_po_s{scan_idx:02d}.jpg"
            if cand.exists():
                return str(cand)
        if year == 1869 and cp_str:
            for p in sorted(zdroje.glob(f"scitani_1869_cp{cp_str}_*.jpg")):
                return str(p)
    if vyrezy.exists() and year == 1921 and cp_str:
        for p in sorted(vyrezy.glob(f"scitani_1921_cp{cp_str}_*_preview.jpg")):
            return str(p)
    return ""


def _parse_cp_resident_line(line: str) -> dict[str, Any]:
    """Vytáhne jméno, datum narození a roli z jednoho řádku `residents_summary`."""
    raw = str(line or "").strip()
    # Vzor: „Umlaufová Marie (*12.9.1876[? viz pozn.], majitelka bytu, vdova, ...)“
    m = re.match(r"^([^(]+?)\s*\(\s*\*?\s*([^)]+)\)", raw)
    if not m:
        clean = re.sub(r"\s*\([^)]*\)", "", raw).strip(" ,;-")
        words = clean.split()
        return {
            "name": clean,
            "surname": words[0] if len(words) >= 2 else "",
            "given_name": " ".join(words[1:]) if len(words) >= 2 else clean,
            "role": "",
            "birth_date": "",
            "birth_year": None,
            "birth_place": "",
        }
    name = re.sub(r"\s+", " ", m.group(1)).strip(" ,;-")
    inside = m.group(2)
    parts = [p.strip() for p in inside.split(",")]
    birth_raw = parts[0] if parts else ""
    birth_clean = re.sub(r"\[[^\]]*\]", "", birth_raw).strip()
    iso_b, yr_b = parse_historical_date(birth_clean)
    role = parts[1] if len(parts) > 1 else ""
    words = name.split()
    return {
        "name": name,
        "surname": words[0] if len(words) >= 2 else "",
        "given_name": " ".join(words[1:]) if len(words) >= 2 else name,
        "role": role,
        "birth_date": iso_b or birth_clean,
        "birth_year": yr_b,
        "birth_place": "",
    }


def _ingest_research_log_cp(
    db: CzarchDB,
    log_path: Path,
    sign_map: dict[str, str],
    census_map: dict[tuple[int, str], str],
    project_name: str,
) -> int:
    """Vytěží `T0` poznámky a rozsahy snímků z 4sloupcových tabulek v `data/research_log.md`."""
    if not log_path.exists():
        return 0
    count = 0
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or set(cells[0]) <= {"-", ":"}:
            continue
        pramen, zdroj, rozsah, zjisteni = cells[0], cells[1], cells[2], cells[3]
        if "Fond" in pramen or "ARON APU" in zdroj:
            continue

        vol_uid = None
        if m := re.search(r"\bsign\.?\s*([0-9]+-[0-9]+|\d{4,5})\b", f"{pramen} {zdroj}", re.I):
            vol_uid = sign_map.get(m.group(1).lower())
        if not vol_uid and (m := re.search(r"\b([0-9a-f]{8})\b", zdroj, re.I)):
            pref = m.group(1).lower()
            for row in db.conn.execute("SELECT volume_uid FROM volumes WHERE archive_code = 'soa-zamrsk'").fetchall():
                if pref in row["volume_uid"]:
                    vol_uid = row["volume_uid"]
                    break
        if not vol_uid and "1921" in f"{pramen} {rozsah}":
            vol_uid = census_map.get((1921, ""))
        if not vol_uid:
            continue

        # Rozsahy typu „s001–s004“, „s010–s089“, „1–286“
        for rm in re.finditer(r"\bs?(\d{1,4})\s*[–-]\s*s?(\d{1,4})\b", rozsah, re.I):
            s1, s2 = int(rm.group(1)), int(rm.group(2))
            if 1 <= s1 <= s2 <= 2000:
                ltype = "index_start" if "index" in zjisteni.lower() else "inspected_range"
                y1, y2 = extract_year_range(f"{pramen} {rozsah} {zjisteni}")
                db.upsert_landmark(
                    volume_uid=vol_uid,
                    scan_index=s1,
                    scan_end=s2,
                    landmark_type=ltype,
                    year_from=y1,
                    year_to=y2,
                    place=SETTLEMENT_CP,
                    note=f"{pramen}: {zjisteni}"[:240],
                    source_project=project_name,
                    is_public_eligible=1,
                )
                count += 1
    return count


def ingest_ceske_petrovice_project(
    db: CzarchDB,
    project_root: str | Path,
    *,
    project_name: str | None = None,
    reference_year: int | None = None,
    default_model: str = "",
) -> dict[str, int]:
    """Načte data z projektu `Ceske_Petrovice` (ARON SOA Hradec Králové) striktně read-only."""
    root = Path(project_root)
    proj = project_name or "Obec-Ceske-Petrovice"
    data_dir = root / "data"
    pracovni_dir = root / "pracovni"

    arch_path = data_dir / "archival_sources.json"
    domy_path = data_dir / "domy_1771_1921.json"
    m23_path = pracovni_dir / "m23_1_extracted.json"
    cm_path = pracovni_dir / "civil_mortality_findings.json"

    stats = {
        "volumes": 0,
        "landmarks": 0,
        "readings": 0,
        "public_readings": 0,
        "private_readings": 0,
    }

    sign_to_vol: dict[str, str] = {}
    sign_to_url: dict[str, str] = {}
    census_to_vol: dict[tuple[int, str], str] = {}
    census_to_url: dict[tuple[int, str], str] = {}
    seen_vol_uids: set[str] = set()

    # 1) Registrace svazků a T0 rozsahů z archival_sources.json
    if arch_path.exists():
        arch_data = json.loads(arch_path.read_text(encoding="utf-8-sig"))

        for reg in arch_data.get("aron_parish_registers") or []:
            sign = str(reg.get("sign") or "").strip()
            apu = str(reg.get("apu_id") or "").strip().lower()
            url = reg.get("permalink") or (f"https://aron.vychodoceskearchivy.cz/apu/{apu}" if apu else "")
            types_list = [str(t) for t in (reg.get("types") or [])]
            records_dict = {t[0].upper(): str(reg.get("dates") or "") for t in types_list if t}
            dates_str = str(reg.get("dates") or "")
            _, y_to = extract_year_range(dates_str)
            first_type = next((k for k in records_dict if k in ("N", "O", "Z", "I")), "N")
            priv = evaluate_public_eligibility(
                first_type,
                y_to,
                url=url,
                archiv_text=ARCHIVE_TEXT_CP,
                svazek_text=f"sign. {sign} {dates_str}",
                reference_year=reference_year,
            )
            title = f"{reg.get('originator') or 'Farnost České Petrovice'}, sign. {sign} ({dates_str})"
            vuid = db.resolve_or_register_volume(
                archiv_text=ARCHIVE_TEXT_CP,
                svazek_text=title,
                url=url,
                signature=f"sign. {sign}" if sign else "",
                places=[SETTLEMENT_CP],
                records=records_dict,
                scan_count=reg.get("scans"),
                is_public_eligible=1 if priv.eligible else 0,
                privacy_reason=priv.reason,
            )
            if vuid not in seen_vol_uids:
                seen_vol_uids.add(vuid)
                stats["volumes"] += 1
            if sign:
                sign_to_vol[sign.lower()] = vuid
                sign_to_url[sign.lower()] = url
            for s1, s2 in _compress_scan_ranges(reg.get("inspected_scans") or []):
                db.upsert_landmark(
                    volume_uid=vuid,
                    scan_index=s1,
                    scan_end=s2 if s2 != s1 else None,
                    landmark_type="inspected_range",
                    place=SETTLEMENT_CP,
                    note=f"Prohlédnuto sign. {sign}: sn. {s1}" + (f"–{s2}" if s2 != s1 else ""),
                    source_project=proj,
                    is_public_eligible=1 if priv.eligible else 0,
                )
                stats["landmarks"] += 1

        for cen in arch_data.get("aron_censuses") or []:
            year = cen.get("year")
            part = str(cen.get("part") or "").strip()
            apu = str(cen.get("apu_id") or "").strip().lower()
            url = cen.get("permalink") or (f"https://aron.vychodoceskearchivy.cz/apu/{apu}" if apu else "")
            inv_c = cen.get("inv_c")
            sig = f"Sčítání {year} České Petrovice" + (f" ({part})" if part else "")
            if inv_c:
                sig += f", inv. č. {inv_c}"
            priv = evaluate_public_eligibility(
                "S",
                int(year) if year else None,
                url=url,
                archiv_text=ARCHIVE_TEXT_CP,
                svazek_text=sig,
                reference_year=reference_year,
            )
            vuid = db.resolve_or_register_volume(
                archiv_text=str(cen.get("fund") or ARCHIVE_TEXT_CP),
                svazek_text=sig,
                url=url,
                signature=sig,
                places=[SETTLEMENT_CP],
                records={"S": str(year or "")},
                scan_count=cen.get("scans"),
                is_public_eligible=1 if priv.eligible else 0,
                privacy_reason=priv.reason,
            )
            if vuid not in seen_vol_uids:
                seen_vol_uids.add(vuid)
                stats["volumes"] += 1
            if year:
                y_int = int(year)
                census_to_vol[(y_int, "")] = census_to_vol.get((y_int, ""), vuid)
                census_to_url[(y_int, "")] = census_to_url.get((y_int, ""), url)
                part_low = part.lower()
                if "svazek 1" in part_low:
                    census_to_vol[(y_int, "sv1")] = vuid
                    census_to_url[(y_int, "sv1")] = url
                elif "svazek 2" in part_low:
                    census_to_vol[(y_int, "sv2")] = vuid
                    census_to_url[(y_int, "sv2")] = url
                elif "(po)" in part_low or "obyvatel" in part_low:
                    census_to_vol[(y_int, "po")] = vuid
                    census_to_url[(y_int, "po")] = url
                elif "(pz)" in part_low or "zvířectv" in part_low:
                    census_to_vol[(y_int, "pz")] = vuid
                    census_to_url[(y_int, "pz")] = url
            for s1, s2 in _compress_scan_ranges(cen.get("inspected_scans") or []):
                db.upsert_landmark(
                    volume_uid=vuid,
                    scan_index=s1,
                    scan_end=s2 if s2 != s1 else None,
                    landmark_type="inspected_range",
                    record_type="S",
                    year_from=int(year) if year else None,
                    year_to=int(year) if year else None,
                    place=SETTLEMENT_CP,
                    note=f"Sčítání {year}: sn. {s1}" + (f"–{s2}" if s2 != s1 else ""),
                    source_project=proj,
                    is_public_eligible=1 if priv.eligible else 0,
                )
                stats["landmarks"] += 1

        for civ in arch_data.get("aron_civil_registers") or []:
            sign = str(civ.get("sign") or "").strip()
            apu = str(civ.get("apu_id") or "").strip().lower()
            url = civ.get("permalink") or (f"https://aron.vychodoceskearchivy.cz/apu/{apu}" if apu else "")
            types_str = "; ".join(str(t) for t in (civ.get("types") or []))
            _, y_to = extract_year_range(types_str)
            priv = evaluate_public_eligibility(
                "O",
                y_to,
                url=url,
                archiv_text=ARCHIVE_TEXT_CP,
                svazek_text=f"Civilní matrika sign. {sign} {types_str}",
                reference_year=reference_year,
            )
            vuid = db.resolve_or_register_volume(
                archiv_text=str(civ.get("originator") or ARCHIVE_TEXT_CP),
                svazek_text=f"Civilní matrika OÚ Žamberk, sign. {sign} ({types_str})",
                url=url,
                signature=f"sign. {sign}",
                places=[SETTLEMENT_CP],
                records={"O": types_str, "N": types_str, "Z": types_str},
                scan_count=civ.get("scans"),
                is_public_eligible=1 if priv.eligible else 0,
                privacy_reason=priv.reason,
            )
            if vuid not in seen_vol_uids:
                seen_vol_uids.add(vuid)
                stats["volumes"] += 1
            if sign:
                sign_to_vol[sign.lower()] = vuid
                sign_to_url[sign.lower()] = url
            for s1, s2 in _compress_scan_ranges(civ.get("inspected_scans") or []):
                db.upsert_landmark(
                    volume_uid=vuid,
                    scan_index=s1,
                    scan_end=s2 if s2 != s1 else None,
                    landmark_type="inspected_range",
                    place=SETTLEMENT_CP,
                    note=f"Civilní matrika sign. {sign}: sn. {s1}" + (f"–{s2}" if s2 != s1 else ""),
                    source_project=proj,
                    is_public_eligible=1 if priv.eligible else 0,
                )
                stats["landmarks"] += 1

    # 2) T0 body z research_log.md
    stats["landmarks"] += _ingest_research_log_cp(db, data_dir / "research_log.md", sign_to_vol, census_to_vol, proj)

    def _emit_reading(
        *,
        vol_uid: str,
        vol_url: str,
        scan_idx: int | None,
        record_type: str,
        rec_key: str,
        date_raw: str,
        date_iso: str | None,
        event_year: int | None,
        house_number: str,
        title: str,
        orig_text: str,
        summary_text: str,
        persons: list[dict[str, Any]],
        preview_path: str = "",
        row_boxes: list[dict[str, Any]] | None = None,
        read_method: str = "aron_structured_extract",
    ) -> None:
        priv = evaluate_public_eligibility(
            record_type,
            event_year,
            url=vol_url,
            source_status="doc",
            archiv_text=ARCHIVE_TEXT_CP,
            svazek_text=title,
            reference_year=reference_year,
        )
        scan_uid = db.upsert_scan(volume_uid=vol_uid, scan_index=scan_idx, permalink=vol_url)
        q_score, uflags = score_single_reading(
            orig_text=orig_text,
            cs_text=summary_text,
            summary_text=summary_text,
            source_status="doc",
            has_crop_box=False,
            settlement=SETTLEMENT_CP,
            read_method=read_method,
            record_type=record_type,
            event_year=event_year,
            persons=persons,
        )
        db.upsert_reading(
            {
                "volume_uid": vol_uid,
                "scan_uid": scan_uid,
                "scan_index": scan_idx,
                "source_project": proj,
                "source_adapter": "ceske_petrovice",
                "source_record_key": rec_key,
                "model_id": default_model.strip(),
                "read_method": read_method,
                "record_type": record_type,
                "event_date_raw": date_raw,
                "event_date_iso": date_iso,
                "event_year": event_year,
                "settlement": SETTLEMENT_CP,
                "house_number": house_number,
                "title": title,
                "orig_text": orig_text,
                "cs_text": summary_text,
                "summary_text": summary_text,
                "structured": {
                    "persons": persons,
                    "dates": extract_all_full_dates(f"{date_raw}\n{orig_text}\n{summary_text}"),
                    "house_numbers": [house_number] if house_number else extract_house_numbers(orig_text, summary_text),
                },
                "crop_box": None,
                "row_boxes": row_boxes,
                "source_status": "doc",
                "uncertainty_flags": uflags,
                "q_score": q_score,
                "tier": "T1",
                "local_preview_path": preview_path,
                "permalink": vol_url,
                "is_public_eligible": 1 if priv.eligible else 0,
                "privacy_reason": priv.reason,
                "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
            }
        )
        stats["readings"] += 1
        if priv.eligible:
            stats["public_readings"] += 1
        else:
            stats["private_readings"] += 1

    # 3) Sčítání lidu 1921, 1869 a 1910_po z data/domy_1771_1921.json (BEZ earliest_1771_1784)
    if domy_path.exists():
        domy = json.loads(domy_path.read_text(encoding="utf-8-sig"))
        for house in domy.get("houses") or []:
            cp_raw = str(house.get("cp") or "").strip()
            if not cp_raw:
                continue

            # 3a) Sčítání 1921
            c21 = house.get("census_1921")
            if isinstance(c21, dict) and c21:
                scan_idx = c21.get("scan_order")
                vuid_21 = census_to_vol.get((1921, "")) or db.resolve_or_register_volume(
                    archiv_text=ARCHIVE_TEXT_CP,
                    svazek_text="Sčítání lidu 1921 České Petrovice",
                    url="https://aron.vychodoceskearchivy.cz/apu/f60944b0-189c-4af2-a4c9-705055a84f4e",
                    places=[SETTLEMENT_CP],
                    records={"S": "1921"},
                )
                url_21 = census_to_url.get((1921, ""), "https://aron.vychodoceskearchivy.cz/apu/f60944b0-189c-4af2-a4c9-705055a84f4e")
                lines = [f"[Sčítací arch 1921 | {SETTLEMENT_CP} čp. {cp_raw} | 15. 2. 1921]"]
                if c21.get("house_owner"):
                    lines.append(f"[Majitel domu] {c21['house_owner']}")
                persons_21: list[dict[str, Any]] = []
                res_list = c21.get("residents_summary") or []
                for idx, item in enumerate(res_list, start=1):
                    lines.append(f"{idx}. {item}")
                    p_obj = _parse_cp_resident_line(item)
                    if p_obj.get("name"):
                        persons_21.append(p_obj)
                if not res_list:
                    lines.append("[Stav domu] Neobýván" if not c21.get("inhabited") else "[Stav domu] Obydlen")
                if c21.get("notes"):
                    lines.append(f"[Poznámka] {c21['notes']}")
                preview = _find_census_preview(root, 1921, cp_raw, scan_idx)
                row_boxes = estimate_census_row_boxes([str(item)[:60] for item in res_list]) if res_list else None
                summary = (
                    f"Sčítání 1921, {SETTLEMENT_CP} čp. {cp_raw}: "
                    + (f"{c21.get('head_name')} ({c21.get('total_present', 0)} přítomných)" if c21.get("inhabited") else f"neobýván (majitel {c21.get('house_owner') or '?'})")
                )
                _emit_reading(
                    vol_uid=vuid_21,
                    vol_url=url_21,
                    scan_idx=int(scan_idx) if scan_idx is not None else None,
                    record_type="S",
                    rec_key=f"cp_s1921_cp{cp_raw}_s{scan_idx}",
                    date_raw="15. 2. 1921",
                    date_iso="1921-02-15",
                    event_year=1921,
                    house_number=cp_raw,
                    title=f"Sčítání 1921 – {SETTLEMENT_CP} čp. {cp_raw}",
                    orig_text="\n".join(lines),
                    summary_text=summary,
                    persons=persons_21,
                    preview_path=preview,
                    row_boxes=row_boxes,
                )

            # 3b) Sčítání 1869 (pouze vzorkované domy s reálným obsahem)
            c69 = house.get("census_1869")
            if isinstance(c69, dict) and (c69.get("head_name") or c69.get("scan_inside") or c69.get("residents_summary")):
                apu69 = str(c69.get("volume_apu") or "").strip().lower()
                url_69 = f"https://aron.vychodoceskearchivy.cz/apu/{apu69}" if apu69 else census_to_url.get((1869, "sv1"), "")
                vuid_69 = db.resolve_or_register_volume(
                    archiv_text=ARCHIVE_TEXT_CP,
                    svazek_text="Sčítání lidu 1869 České Petrovice",
                    url=url_69,
                    places=[SETTLEMENT_CP],
                    records={"S": "1869"},
                )
                scan_69 = c69.get("scan_inside") or c69.get("scan_cover")
                lines69 = [f"[Sčítací arch 1869 | {SETTLEMENT_CP} čp. {cp_raw} | 31. 12. 1869]"]
                if c69.get("head_name"):
                    lines69.append(f"[Hlava domu] {c69['head_name']}")
                if c69.get("head_occupation"):
                    lines69.append(f"[Povolání] {c69['head_occupation']}")
                persons_69: list[dict[str, Any]] = []
                for idx, item in enumerate(c69.get("residents_summary") or [], start=1):
                    lines69.append(f"{idx}. {item}")
                if c69.get("notes"):
                    lines69.append(f"[Poznámka] {c69['notes']}")
                orig69 = "\n".join(lines69)
                persons_69 = extract_persons_from_text(orig69, str(c69.get("head_name") or ""))
                prev69 = _resolve_local_file(root, c69.get("proof_image")) or _find_census_preview(root, 1869, cp_raw, scan_69)
                _emit_reading(
                    vol_uid=vuid_69,
                    vol_url=url_69,
                    scan_idx=int(scan_69) if scan_69 is not None else None,
                    record_type="S",
                    rec_key=f"cp_s1869_cp{cp_raw}_s{scan_69}",
                    date_raw="31. 12. 1869",
                    date_iso="1869-12-31",
                    event_year=1869,
                    house_number=cp_raw,
                    title=f"Sčítání 1869 – {SETTLEMENT_CP} čp. {cp_raw}",
                    orig_text=orig69,
                    summary_text=f"Sčítání 1869, {SETTLEMENT_CP} čp. {cp_raw}: {c69.get('head_name') or ''} (přítomno {c69.get('present_count', '?')})",
                    persons=persons_69,
                    preview_path=prev69,
                )

            # 3c) Sčítání 1910 (přehled obyvatelstva po)
            c10 = house.get("census_1910_po")
            if isinstance(c10, dict) and c10.get("sheet"):
                vuid_10 = census_to_vol.get((1910, "po")) or census_to_vol.get((1910, ""))
                url_10 = census_to_url.get((1910, "po")) or census_to_url.get((1910, ""), "")
                if vuid_10:
                    sm = re.search(r"(\d+)$", str(c10["sheet"]))
                    scan_10 = int(sm.group(1)) if sm else None
                    orig10 = (
                        f"[Sčítání 1910 – přehled obyvatelstva | {SETTLEMENT_CP} čp. {cp_raw} | list {c10['sheet']}]\n"
                        f"[Přítomno] {c10.get('anwesend_gesamt', 0)} (M {c10.get('maennlich', 0)} / Ž {c10.get('weiblich', 0)})\n"
                        f"[Obcovací řeč] něm. {c10.get('sprache_deutsch', 0)} / čes. {c10.get('sprache_boehmisch', 0)}\n"
                        f"[Náboženství] řím.-kat. {c10.get('religion_roem_kath', 0)}"
                    )
                    if c10.get("anmerkung"):
                        orig10 += f"\n[Poznámka] {c10['anmerkung']}"
                    prev10 = _find_census_preview(root, 1910, cp_raw, scan_10)
                    _emit_reading(
                        vol_uid=vuid_10,
                        vol_url=url_10,
                        scan_idx=scan_10,
                        record_type="S",
                        rec_key=f"cp_s1910po_cp{cp_raw}_s{scan_10}",
                        date_raw="31. 12. 1910",
                        date_iso="1910-12-31",
                        event_year=1910,
                        house_number=cp_raw,
                        title=f"Sčítání 1910 (po) – {SETTLEMENT_CP} čp. {cp_raw}",
                        orig_text=orig10,
                        summary_text=f"Sčítání 1910 (po), {SETTLEMENT_CP} čp. {cp_raw}: {c10.get('anwesend_gesamt', 0)} přítomných.",
                        persons=[],
                        preview_path=prev10,
                    )

    # 4) Křestní matrika 23-1 (1769–1784) z pracovni/m23_1_extracted.json
    if m23_path.exists():
        m23 = json.loads(m23_path.read_text(encoding="utf-8-sig"))
        vuid_23_1 = sign_to_vol.get("23-1") or db.resolve_or_register_volume(
            archiv_text=ARCHIVE_TEXT_CP,
            svazek_text="N České Petrovice, sign. 23-1 (1770–1784)",
            url="https://aron.vychodoceskearchivy.cz/apu/1fe9c209-25bf-47d8-99b3-22adea3d960c",
            signature="sign. 23-1",
            places=[SETTLEMENT_CP],
            records={"N": "1770-1784"},
        )
        url_23_1 = sign_to_url.get("23-1", "https://aron.vychodoceskearchivy.cz/apu/1fe9c209-25bf-47d8-99b3-22adea3d960c")
        for idx, ent in enumerate(m23.get("entries") or [], start=1):
            scan_raw = str(ent.get("scan") or "")
            sm = re.search(r"s?(\d{1,4})", scan_raw, re.I)
            scan_idx = int(sm.group(1)) if sm else None
            d_raw = str(ent.get("date") or "")
            d_iso, yr = parse_historical_date(d_raw)
            cp_val = str(ent.get("cp") or "")
            father = str(ent.get("father") or "").strip()
            mother = str(ent.get("mother") or "").strip()
            child = str(ent.get("child") or "").strip()
            lines_m = [f"[Datum] {d_raw}"]
            if ent.get("folio") or ent.get("side"):
                lines_m.append(f"[Folio / strana] {ent.get('folio') or ''} ({ent.get('side') or ''})".strip())
            if cp_val:
                lines_m.append(f"[Číslo domu] {cp_val}" + (f" ({ent['cp_note']})" if ent.get("cp_note") else ""))
            if child:
                lines_m.append(f"[Křtěnec] {child}")
            if father:
                lines_m.append(f"[Otec] {father}")
            if mother:
                lines_m.append(f"[Matka] {mother}")
            if ent.get("status"):
                lines_m.append(f"[Stav] {ent['status']}")
            if ent.get("baptizans"):
                lines_m.append(f"[Křtil] {ent['baptizans']}")
            if ent.get("locus"):
                lines_m.append(f"[Místo] {normalize_place_text(ent['locus'])}")
            if ent.get("notes"):
                lines_m.append(f"[Poznámka] {ent['notes']}")

            persons_m: list[dict[str, Any]] = []
            father_surname = re.split(r"[\s/]+", father)[0].strip() if father else ""
            if child:
                child_full = f"{child} {father_surname}".strip() if (father_surname and " " not in child) else child
                persons_m.append({"name": child_full, "surname": father_surname, "role": "křtěnec", "birth_date": d_iso or d_raw, "birth_year": yr, "birth_place": SETTLEMENT_CP})
            if father and " " in father:
                persons_m.append({"name": father, "surname": father_surname, "role": "otec"})
            if mother:
                m_full = f"{mother} {father_surname}".strip() if (father_surname and " " not in mother) else mother
                persons_m.append({"name": m_full, "surname": father_surname, "role": "matka"})

            prev_m = ""
            if scan_idx is not None and (root / "zdroje").exists():
                for cand in sorted((root / "zdroje").glob(f"matrika_23_1_*s{scan_idx:02d}*.jpg")):
                    prev_m = str(cand)
                    break

            _emit_reading(
                vol_uid=vuid_23_1,
                vol_url=url_23_1,
                scan_idx=scan_idx,
                record_type="N",
                rec_key=f"cp_m23_1_{idx:04d}_{stable_hash(scan_raw, d_raw, cp_val, child, length=6)}",
                date_raw=d_raw,
                date_iso=d_iso,
                event_year=yr,
                house_number=cp_val,
                title=f"Křest {child or '?'} ({d_raw}, čp. {cp_val or '?'})",
                orig_text="\n".join(lines_m),
                summary_text=f"Křest {d_raw}, {SETTLEMENT_CP} čp. {cp_val or '?'}: {child}, rodiče {father} a {mother}.",
                persons=persons_m,
                preview_path=prev_m,
            )

    # 5) Civilní a úmrtní matriky z pracovni/civil_mortality_findings.json
    if cm_path.exists():
        cm = json.loads(cm_path.read_text(encoding="utf-8-sig"))
        covered_scan_pairs: set[tuple[str, int]] = set()

        def _vol_for_sign(sig_raw: str, url_hint: str = "") -> tuple[str, str]:
            m = re.search(r"(\d{1,3}-\d{1,5}|\d{4,5})", sig_raw.replace("_", "-"))
            key = m.group(1).lower() if m else ""
            if key in sign_to_vol:
                return sign_to_vol[key], (url_hint or sign_to_url.get(key, ""))
            vuid_x = db.resolve_or_register_volume(
                archiv_text=ARCHIVE_TEXT_CP,
                svazek_text=f"Matrika {sig_raw} České Petrovice",
                url=url_hint,
                signature=f"sign. {key}" if key else sig_raw,
                places=[SETTLEMENT_CP],
            )
            return vuid_x, url_hint

        # 5a) Civilní matriky sign_6376 a sign_8272
        for reg_key, default_sig in (("sign_6376", "6376"), ("sign_8272", "8272")):
            block = (cm.get("civil_registers") or {}).get(reg_key) or {}
            for idx, ent in enumerate(block.get("entries") or [], start=1):
                scan_idx = ent.get("scan_order")
                perm = ent.get("aron_permalink") or ""
                vuid_c, base_url_c = _vol_for_sign(default_sig, perm)
                if scan_idx is not None:
                    covered_scan_pairs.add((vuid_c, int(scan_idx)))
                sec = str(ent.get("section") or "")
                rtype = "N" if sec.startswith("N") else ("O" if (sec.startswith("O") or "Ohlášky" in sec) else "Z")
                d_raw = str(ent.get("date") or ent.get("banns_posted") or "")
                d_iso, yr = parse_historical_date(d_raw)
                if not yr and ent.get("marriage_follow_up"):
                    _, yr = parse_historical_date(str(ent["marriage_follow_up"]))

                lines_c = [f"[Matrika {default_sig} | {sec} | {ent.get('folio_entry') or ''}]"]
                if ent.get("date"):
                    lines_c.append(f"[Datum] {ent['date']}")
                if ent.get("child_and_place"):
                    lines_c.append(f"[Dítě a místo] {ent['child_and_place']}")
                if ent.get("midwife_text"):
                    lines_c.append(f"[Porodní bába] {ent['midwife_text']}")
                if ent.get("banns_posted"):
                    lines_c.append(f"[Ohlášky] {ent['banns_posted']}")
                persons_c: list[dict[str, Any]] = []
                for role_k, role_lbl in (("groom", "ženich"), ("bride", "nevěsta")):
                    person_dict = ent.get(role_k)
                    if isinstance(person_dict, dict) and person_dict.get("name"):
                        lines_c.append(f"[{role_lbl.capitalize()}] {person_dict['name']} | {person_dict.get('born', '')} | {person_dict.get('residence', '')}")
                        b_iso, b_yr = parse_historical_date(person_dict.get("born"))
                        persons_c.append(
                            {
                                "name": person_dict["name"],
                                "role": role_lbl,
                                "birth_date": b_iso or str(person_dict.get("born") or ""),
                                "birth_year": b_yr,
                                "birth_place": person_dict.get("birthplace") or "",
                            }
                        )
                if ent.get("witnesses"):
                    lines_c.append(f"[Svědkové] {'; '.join(ent['witnesses'])}")
                if ent.get("note"):
                    lines_c.append(f"[Poznámka] {ent['note']}")
                orig_c = "\n".join(lines_c)
                if not persons_c:
                    persons_c = extract_persons_from_text(orig_c, ent.get("child_and_place") or "")
                houses_c = extract_house_numbers(orig_c)
                prev_c = _resolve_local_file(root, ent.get("proof_file"))
                summary_c = (
                    f"{sec} ({ent.get('folio_entry') or ''}): "
                    + (ent.get("child_and_place") or " × ".join(p["name"] for p in persons_c[:2]))
                )
                _emit_reading(
                    vol_uid=vuid_c,
                    vol_url=perm or base_url_c,
                    scan_idx=int(scan_idx) if scan_idx is not None else None,
                    record_type=rtype,
                    rec_key=f"cp_civ_{default_sig}_{idx:03d}_s{scan_idx}",
                    date_raw=d_raw,
                    date_iso=d_iso,
                    event_year=yr,
                    house_number=houses_c[0] if houses_c else "",
                    title=f"Civilní matrika {default_sig} – {sec} ({yr or '?'})",
                    orig_text=orig_c,
                    summary_text=summary_c,
                    persons=persons_c,
                    preview_path=prev_c,
                )

        # 5b) Úmrtní matriky sign_23_5 a sign_23_8990
        mort = cm.get("mortality_registers") or {}
        s23_5 = mort.get("sign_23_5_1783_1844") or {}
        for idx, item in enumerate(s23_5.get("crisis_and_notable_entries") or [], start=1):
            scan_idx = item.get("scan_order")
            perm = item.get("aron_permalink") or ""
            vuid_m, base_url_m = _vol_for_sign("23-5", perm)
            if scan_idx is not None:
                covered_scan_pairs.add((vuid_m, int(scan_idx)))
            d_raw = str(item.get("date") or "")
            d_iso, yr = parse_historical_date(d_raw)
            hl = str(item.get("highlight") or "")
            houses_m = extract_house_numbers(hl)
            _emit_reading(
                vol_uid=vuid_m,
                vol_url=perm or base_url_m,
                scan_idx=int(scan_idx) if scan_idx is not None else None,
                record_type="Z",
                rec_key=f"cp_mort_23_5_{idx:03d}_s{scan_idx}",
                date_raw=d_raw,
                date_iso=d_iso,
                event_year=yr,
                house_number=houses_m[0] if houses_m else "",
                title=f"Úmrtní matrika 23-5, sn. {scan_idx} ({yr or '?'})",
                orig_text=hl,
                summary_text=hl[:400],
                persons=extract_persons_from_text(hl, hl),
            )

        s23_8990 = mort.get("sign_23_8990_1845_1942") or {}
        for idx, pf in enumerate(s23_8990.get("period_findings") or [], start=1):
            scans_str = str(pf.get("scans") or "")
            sm = re.search(r"s?(\d{1,4})", scans_str, re.I)
            scan_idx = int(sm.group(1)) if sm else None
            perms = pf.get("aron_permalinks") or []
            perm = perms[0] if perms else ""
            vuid_m, base_url_m = _vol_for_sign("23-8990", perm)
            if scan_idx is not None:
                covered_scan_pairs.add((vuid_m, int(scan_idx)))
            period = str(pf.get("period") or "")
            _, yr = extract_year_range(period)
            hl_text = "\n".join(str(x) for x in (pf.get("highlights") or []))
            houses_m = extract_house_numbers(hl_text)
            _emit_reading(
                vol_uid=vuid_m,
                vol_url=perm or base_url_m,
                scan_idx=scan_idx,
                record_type="Z",
                rec_key=f"cp_mort_23_8990_{idx:03d}_s{scan_idx}",
                date_raw=period,
                date_iso=None,
                event_year=yr,
                house_number=houses_m[0] if houses_m else "",
                title=f"Úmrtní matrika 23-8990 – {period}",
                orig_text=hl_text,
                summary_text=hl_text[:400],
                persons=extract_persons_from_text(hl_text, hl_text),
            )

        # 5c) Proof scans, které ještě nebyly pokryty výše (např. proof_6376 nebo další)
        for ps in cm.get("proof_scans_zdroje_vyrezy") or []:
            scan_idx = ps.get("scan_order")
            perm = ps.get("aron_permalink") or ""
            reg = str(ps.get("register") or "")
            vuid_p, base_url_p = _vol_for_sign(reg, perm)
            if scan_idx is not None and (vuid_p, int(scan_idx)) in covered_scan_pairs:
                continue
            d_raw = str(ps.get("date") or "")
            d_iso, yr = parse_historical_date(d_raw)
            desc = str(ps.get("description") or "")
            prev_p = _resolve_local_file(root, ps.get("full_scan_path"))
            if not prev_p:
                for c in ps.get("crops") or []:
                    prev_p = _resolve_local_file(root, c)
                    if prev_p:
                        break
            rtype = "Z" if "23-8990" in reg or "23-5" in reg or "úmrt" in desc.lower() else ("O" if "sňatek" in desc.lower() else "N")
            houses_p = extract_house_numbers(desc)
            _emit_reading(
                vol_uid=vuid_p,
                vol_url=perm or base_url_p,
                scan_idx=int(scan_idx) if scan_idx is not None else None,
                record_type=rtype,
                rec_key=f"cp_proof_{ps.get('id') or scan_idx}",
                date_raw=d_raw,
                date_iso=d_iso,
                event_year=yr,
                house_number=houses_p[0] if houses_p else "",
                title=f"{reg} ({ps.get('page_or_folio') or ''}) – {d_raw}",
                orig_text=desc,
                summary_text=desc,
                persons=extract_persons_from_text(desc, desc),
                preview_path=prev_p,
            )

    return stats
