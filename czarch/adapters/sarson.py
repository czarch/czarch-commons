"""Ingestér pro projekty skillů `rodokmen` a `genealog` (Jindřich Šaršon)."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

from ..bbox import inspect_image_meta, locate_crop_in_page, normalize_box
from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..quality import score_single_reading
from ..uri import parse_portal_url
from ..util import (
    extract_all_full_dates,
    extract_year_range,
    normalize_place_text,
    parse_historical_date,
    stable_hash,
)
from .common import (
    extract_columns_from_orig,
    extract_house_numbers,
    extract_persons_from_text,
    extract_priest_or_scribe,
    extract_settlement_from_texts,
    ingest_landmarks_from_volume_description,
    ingest_research_log_landmarks,
)


def _load_osoby_status_map(data_dir: Path) -> dict[str, str]:
    """Načte z `data/osoby.py` mapování klíče zápisu -> nejpřísnější stav (`doc` vs `prob`)."""
    osoby_path = data_dir / "osoby.py"
    if not osoby_path.exists():
        return {}
    ns: dict[str, Any] = {}
    try:
        exec(osoby_path.read_text(encoding="utf-8-sig"), {}, ns)
    except Exception:
        return {}
    status_by_key: dict[str, str] = {}
    for person in (ns.get("P") or {}).values():
        if not isinstance(person, dict):
            continue
        st = person.get("st", "doc")
        for key in person.get("r") or []:
            # Preferuj doc, pokud je alespoň u jedné osoby doloženo
            if key not in status_by_key or st == "doc":
                status_by_key[key] = st
    return status_by_key


def _load_archivalie_scan_map(project_root: Path) -> dict[tuple[str, int], Path]:
    """Vrátí mapu (složka_svazku, scan_index) -> cesta ke staženému celému snímku v `archivalie/`."""
    mapping: dict[tuple[str, int], Path] = {}
    arch_dir = project_root / "archivalie"
    if not arch_dir.exists():
        return mapping
    for vol_dir in arch_dir.iterdir():
        if not vol_dir.is_dir():
            continue
        for img in vol_dir.glob("*.jpg"):
            m = re.match(r"^(\d+)", img.stem)
            if m:
                mapping[(vol_dir.name, int(m.group(1)))] = img
    return mapping


def _extract_scan_index(rec: dict[str, Any]) -> int | None:
    sn = rec.get("snimek")
    if isinstance(sn, int):
        return sn
    if isinstance(sn, str) and sn.strip().isdigit():
        return int(sn.strip())
    odkaz = rec.get("odkaz") or ""
    parsed = parse_portal_url(odkaz)
    if parsed and parsed.scan_index is not None:
        return parsed.scan_index
    return None


def _resolve_crop_box(
    project_root: Path,
    klic: str,
    zvyrazneni: dict[str, Any],
    sv_key: str,
    scan_idx: int | None,
    archivalie_map: dict[tuple[str, int], Path],
) -> tuple[list[float] | None, str, dict[str, Any]]:
    """Zjistí souřadnice výřezu na celé stránce a cestu k lokálnímu náhledu (jen do lokální DB)."""
    zv = zvyrazneni.get(klic) or {}
    # 1) Dopředná podpora page_box přímo z rozšířeného tools/vyrez.py
    if zv.get("page_box"):
        box = normalize_box(zv["page_box"])
        preview = ""
        for folder in ("vyrezy", "zdroje"):
            cand = project_root / folder / f"{klic}.jpg"
            if cand.exists():
                preview = str(cand)
                break
        return box, preview, {}

    preview_path = ""
    full_crop_path: Path | None = None
    for folder in ("zdroje", "vyrezy"):
        cand = project_root / folder / f"{klic}.jpg"
        if cand.exists():
            if not full_crop_path and folder == "zdroje":
                full_crop_path = cand
            if folder == "vyrezy" or not preview_path:
                preview_path = str(cand)

    # 2) Zpětné spárování výřezu s celou stránkou v `archivalie/` nebo `originaly/`
    page_meta: dict[str, Any] = {}
    if full_crop_path and scan_idx is not None:
        page_path = archivalie_map.get((sv_key, scan_idx))
        if not page_path:
            # Zkus hledat shodu v originaly/
            orig_dir = project_root / "originaly"
            if orig_dir.exists():
                for cand in orig_dir.glob(f"*{scan_idx:03d}*.jpg"):
                    page_path = cand
                    break
        if page_path and page_path.exists():
            page_meta = inspect_image_meta(page_path)
            found_box, corr = locate_crop_in_page(page_path, full_crop_path)
            if found_box and corr >= 0.45:
                return found_box, preview_path, page_meta

    # 3) Fallback na existující boxes v `zvyrazneni.json`
    boxes = zv.get("boxes") or []
    if boxes and isinstance(boxes[0], (list, tuple)):
        return normalize_box(boxes[0]), preview_path, page_meta
    return None, preview_path, page_meta


def ingest_sarson_project(
    db: CzarchDB,
    project_dir: str | Path,
    project_name: str | None = None,
    reference_year: int | None = None,
    default_model: str = "",
) -> dict[str, int]:
    """Načte data z projektu skillu `rodokmen` nebo `genealog` do databáze czarch."""
    root = Path(project_dir)
    data_dir = root / "data"
    if not data_dir.exists():
        raise FileNotFoundError(f"Chybí složka data/ v {root}")

    proj = project_name or root.name
    svazky = json.loads((data_dir / "svazky.json").read_text(encoding="utf-8")) if (data_dir / "svazky.json").exists() else {}
    zaznamy = json.loads((data_dir / "zaznamy.json").read_text(encoding="utf-8")) if (data_dir / "zaznamy.json").exists() else []
    prepisy = json.loads((data_dir / "prepisy.json").read_text(encoding="utf-8")) if (data_dir / "prepisy.json").exists() else {}
    zvyrazneni = json.loads((data_dir / "zvyrazneni.json").read_text(encoding="utf-8")) if (data_dir / "zvyrazneni.json").exists() else {}

    osoby_status = _load_osoby_status_map(data_dir)
    archivalie_map = _load_archivalie_scan_map(root)

    volumes_count = 0
    readings_count = 0
    landmarks_count = 0
    private_filtered = 0

    vol_uid_map: dict[str, str] = {}
    for sv_key, sv in svazky.items():
        y_from, y_to = extract_year_range(sv.get("svazek") or "")
        priv_vol = evaluate_public_eligibility(
            "I",
            y_to,
            url=sv.get("url") or "",
            soukrome=bool(sv.get("soukrome")),
            source_status="doc",
            archiv_text=sv.get("archiv") or "",
            svazek_text=sv.get("svazek") or "",
            reference_year=reference_year,
        )
        places = [p.strip() for p in re.split(r"[,;]", sv.get("popis") or "") if p.strip() and len(p.strip()) < 45]
        # Omezit jen na krátké názvy obcí, ne dlouhé věty popisu
        clean_places = [p for p in places if not any(w in p.lower() for w in ("snímk", "oddíl", "str.", "fol.", "rejstřík"))]
        records: dict[str, str] = {}
        sv_title = sv.get("svazek") or ""
        if y_from and y_to:
            for d in re.findall(r"(?<![A-Za-z])([NOZIS])(?![A-Za-z])", sv_title):
                records[d] = f"{y_from}–{y_to}"

        vol_uid = db.resolve_or_register_volume(
            archiv_text=sv.get("archiv") or "",
            svazek_text=sv_title,
            url=sv.get("url") or "",
            signature=sv_title,
            places=clean_places,
            records=records,
            notes=[sv["popis"]] if sv.get("popis") else [],
            is_public_eligible=1 if priv_vol.eligible else 0,
            privacy_reason=priv_vol.reason,
        )
        vol_uid_map[sv_key] = vol_uid
        volumes_count += 1
        landmarks_count += ingest_landmarks_from_volume_description(
            db,
            vol_uid,
            sv.get("popis") or "",
            source_project=proj,
            is_public_eligible=1 if priv_vol.eligible else 0,
        )

    for z in zaznamy:
        klic = z.get("klic") or stable_hash(json.dumps(z, sort_keys=True))
        sv_key = z.get("svazek") or ""
        sv = svazky.get(sv_key) or {}
        vol_uid = vol_uid_map.get(sv_key)
        if not vol_uid:
            vol_uid = db.resolve_or_register_volume(
                archiv_text=sv.get("archiv") or "",
                svazek_text=sv.get("svazek") or sv_key,
                url=z.get("odkaz") or sv.get("url") or "",
            )
            vol_uid_map[sv_key] = vol_uid

        scan_idx = _extract_scan_index(z)
        scan_label = str(z.get("strana") or z.get("datum") or klic)
        crop_box, preview_path, page_meta = _resolve_crop_box(root, klic, zvyrazneni, sv_key, scan_idx, archivalie_map)
        scan_uid = db.upsert_scan(
            volume_uid=vol_uid,
            scan_index=scan_idx,
            scan_label=scan_label,
            permalink=z.get("odkaz") or sv.get("url") or "",
            image_width=page_meta.get("width"),
            image_height=page_meta.get("height"),
            image_sha256=page_meta.get("sha256") or "",
        )

        tr = prepisy.get(klic) or {}
        orig_text = tr.get("orig") or ""
        cs_text = normalize_place_text(tr.get("cs") or "")
        summary_text = normalize_place_text(z.get("shrnuti") or "")
        datum_raw = z.get("datum") or ""
        date_iso, event_year = parse_historical_date(datum_raw)
        rtype = (z.get("druh") or "J").strip().upper()[:1]
        st = osoby_status.get(klic, "doc")
        if z.get("cteni") == "nejiste":
            st = "prob"

        priv = evaluate_public_eligibility(
            rtype,
            event_year,
            url=z.get("odkaz") or sv.get("url") or "",
            soukrome=bool(sv.get("soukrome")),
            source_status=st,
            archiv_text=sv.get("archiv") or "",
            svazek_text=sv.get("svazek") or "",
            reference_year=reference_year,
        )
        if not priv.eligible:
            private_filtered += 1

        houses = extract_house_numbers(orig_text, summary_text, z.get("nazev") or "", z.get("strana") or "")
        settlement = extract_settlement_from_texts(z.get("nazev") or "", orig_text, summary_text, sv.get("popis") or "")
        persons = extract_persons_from_text(orig_text, summary_text, z.get("nazev") or "")
        columns = extract_columns_from_orig(orig_text)
        priest = extract_priest_or_scribe(orig_text)

        read_method = "full_res_split" if orig_text else "summary_only"
        q_score, uncertainty_flags = score_single_reading(
            orig_text=orig_text,
            cs_text=cs_text,
            summary_text=summary_text,
            source_status=st,
            has_crop_box=bool(crop_box),
            settlement=settlement,
            read_method=read_method,
            record_type=rtype,
            event_year=event_year,
            persons=persons,
        )

        structured = {
            "persons": persons,
            "dates": extract_all_full_dates(f"{datum_raw}\n{orig_text}\n{summary_text}"),
            "house_numbers": houses,
            "columns": columns,
            "priest_or_scribe": priest,
            "page_label": z.get("strana") or "",
        }

        db.upsert_reading(
            {
                "volume_uid": vol_uid,
                "scan_uid": scan_uid,
                "scan_index": scan_idx,
                "source_project": proj,
                "source_adapter": "sarson",
                "source_record_key": klic,
                "model_id": str(z.get("model") or tr.get("model") or default_model or "claude/rodokmen-skill").strip(),
                "read_method": read_method,
                "record_type": rtype,
                "event_date_raw": datum_raw,
                "event_date_iso": date_iso,
                "event_year": event_year,
                "settlement": settlement,
                "house_number": houses[0] if houses else "",
                "title": normalize_place_text(z.get("nazev") or klic),
                "orig_text": orig_text,
                "cs_text": cs_text,
                "summary_text": summary_text,
                "structured": structured,
                "crop_box": crop_box,
                "source_status": st,
                "uncertainty_flags": uncertainty_flags,
                "q_score": q_score,
                "tier": "T1",
                "local_preview_path": preview_path,
                "permalink": z.get("odkaz") or sv.get("url") or "",
                "is_public_eligible": 1 if priv.eligible else 0,
                "privacy_reason": priv.reason,
                "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
            }
        )
        readings_count += 1

        if scan_idx is not None and event_year is not None:
            db.upsert_landmark(
                volume_uid=vol_uid,
                scan_index=scan_idx,
                landmark_type="year_start",
                record_type=rtype,
                year_from=event_year,
                year_to=event_year,
                place=settlement,
                house_number=houses[0] if houses else "",
                page_label=z.get("strana") or "",
                note=f"Doloženo zápisem {klic}",
                source_project=proj,
                is_public_eligible=1 if priv.eligible else 0,
            )
            landmarks_count += 1

    # Také vytěž `archivalie/*/zdroje.tsv` jako scan registry (bez stahování z webu)
    arch_dir = root / "archivalie"
    if arch_dir.exists():
        for tsv in arch_dir.glob("*/zdroje.tsv"):
            sv_folder = tsv.parent.name
            vol_uid = vol_uid_map.get(sv_folder) or db.resolve_volume_uid(sv_folder)
            if not vol_uid:
                continue
            with tsv.open(encoding="utf-8", errors="replace") as handle:
                for row in csv.reader(handle, delimiter="\t"):
                    if len(row) >= 3 and row[0].strip().isdigit():
                        db.upsert_scan(
                            volume_uid=vol_uid,
                            scan_index=int(row[0].strip()),
                            permalink=row[2].strip(),
                        )

    landmarks_count += ingest_research_log_landmarks(db, data_dir / "research_log.md", source_project=proj)
    return {
        "volumes": volumes_count,
        "readings": readings_count,
        "landmarks": landmarks_count,
        "private_filtered": private_filtered,
    }
