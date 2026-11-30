"""Ingestér pro projekty skillu `dejiny-domu` (V. Žoha / vzoha/dejiny-domu-skill)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..bbox import normalize_box
from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..quality import score_single_reading
from ..uri import parse_portal_url
from ..util import (
    extract_all_full_dates,
    extract_year_range,
    normalize_place_text,
    normalize_settlement_name,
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


def _load_domy_context(data_dir: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Načte z `data/domy.py` metadata obce a mapu klíč zápisu -> {house_number, st, cteni, dum}."""
    domy_path = data_dir / "domy.py"
    if not domy_path.exists():
        return {}, {}
    ns: dict[str, Any] = {}
    try:
        exec(domy_path.read_text(encoding="utf-8-sig"), {}, ns)
    except Exception:
        return {}, {}

    obec = ns.get("OBEC") or {}
    obec_name = normalize_settlement_name(obec.get("nazev") or "")
    by_rec_key: dict[str, dict[str, Any]] = {}
    for house_key, house in (ns.get("D") or {}).items():
        if not isinstance(house, dict):
            continue
        cp = str(house.get("cp") or house_key)
        cast = normalize_settlement_name(house.get("cast") or obec_name)
        for section in ("udalosti", "drzitele", "obyvatele"):
            for item in house.get(section) or []:
                if not isinstance(item, dict):
                    continue
                for rkey in item.get("r") or []:
                    by_rec_key[rkey] = {
                        "house_number": cp,
                        "settlement": cast,
                        "st": item.get("st") or house.get("st") or "doc",
                        "cteni_nejiste": item.get("cteni") == "nejiste",
                        "dum_nejiste": item.get("dum") == "nejiste",
                    }
    return obec, by_rec_key


def ingest_vzoha_project(
    db: CzarchDB,
    project_dir: str | Path,
    project_name: str | None = None,
    reference_year: int | None = None,
) -> dict[str, int]:
    """Načte data projektu ve formátu `vzoha/dejiny-domu-skill` (`domy.py`, `zaznamy.json`, `prepisy.json`, ...)."""
    root = Path(project_dir)
    data_dir = root / "data"
    if not data_dir.exists():
        raise FileNotFoundError(f"Chybí složka data/ v {root}")

    proj = project_name or root.name
    obec, domy_rec_map = _load_domy_context(data_dir)
    obec_name = normalize_settlement_name(obec.get("nazev") or "")

    svazky = json.loads((data_dir / "svazky.json").read_text(encoding="utf-8")) if (data_dir / "svazky.json").exists() else {}
    zaznamy = json.loads((data_dir / "zaznamy.json").read_text(encoding="utf-8")) if (data_dir / "zaznamy.json").exists() else []
    prepisy = json.loads((data_dir / "prepisy.json").read_text(encoding="utf-8")) if (data_dir / "prepisy.json").exists() else {}
    zvyrazneni = json.loads((data_dir / "zvyrazneni.json").read_text(encoding="utf-8")) if (data_dir / "zvyrazneni.json").exists() else {}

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
        places = [obec_name] if obec_name else []
        for p in re.split(r"[,;]", sv.get("popis") or ""):
            ps = normalize_settlement_name(p)
            if ps and len(ps) < 40 and ps not in places and not any(w in ps.lower() for w in ("snímk", "oddíl", "fol.", "str.")):
                places.append(ps)
        vol_uid = db.resolve_or_register_volume(
            archiv_text=sv.get("archiv") or "",
            svazek_text=sv.get("svazek") or "",
            url=sv.get("url") or "",
            signature=sv.get("svazek") or "",
            places=places,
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
        vol_uid = vol_uid_map.get(sv_key) or db.resolve_or_register_volume(
            archiv_text=sv.get("archiv") or "",
            svazek_text=sv.get("svazek") or sv_key,
            url=z.get("odkaz") or sv.get("url") or "",
        )
        vol_uid_map[sv_key] = vol_uid

        sn_raw = z.get("snimek")
        scan_idx = int(sn_raw) if isinstance(sn_raw, int) or (isinstance(sn_raw, str) and sn_raw.strip().isdigit()) else None
        if scan_idx is None:
            parsed = parse_portal_url(z.get("odkaz") or "")
            if parsed:
                scan_idx = parsed.scan_index

        scan_uid = db.upsert_scan(
            volume_uid=vol_uid,
            scan_index=scan_idx,
            scan_label=str(z.get("strana") or klic),
            permalink=z.get("odkaz") or sv.get("url") or "",
        )

        tr = prepisy.get(klic) or {}
        orig_text = tr.get("orig") or ""
        cs_text = normalize_place_text(tr.get("cs") or "")
        summary_text = normalize_place_text(z.get("shrnuti") or "")
        datum_raw = z.get("datum") or ""
        date_iso, event_year = parse_historical_date(datum_raw)
        rtype = (z.get("druh") or "J").strip().upper()[:1]

        dom_ctx = domy_rec_map.get(klic, {})
        st = dom_ctx.get("st") or "doc"
        if dom_ctx.get("cteni_nejiste") or dom_ctx.get("dum_nejiste"):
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

        houses = extract_house_numbers(orig_text, summary_text, z.get("nazev") or "")
        if dom_ctx.get("house_number") and dom_ctx["house_number"] not in houses:
            houses.insert(0, str(dom_ctx["house_number"]))

        settlement = dom_ctx.get("settlement") or extract_settlement_from_texts(z.get("nazev") or "", orig_text, summary_text) or obec_name
        persons = extract_persons_from_text(orig_text, summary_text, z.get("nazev") or "")

        zv = zvyrazneni.get(klic) or {}
        crop_box = None
        if zv.get("page_box"):
            crop_box = normalize_box(zv["page_box"])
        elif zv.get("boxes") and isinstance(zv["boxes"][0], (list, tuple)):
            crop_box = normalize_box(zv["boxes"][0])

        preview_path = ""
        for folder in ("vyrezy", "zdroje"):
            cand = root / folder / f"{klic}.jpg"
            if cand.exists():
                preview_path = str(cand)
                break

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

        db.upsert_reading(
            {
                "volume_uid": vol_uid,
                "scan_uid": scan_uid,
                "scan_index": scan_idx,
                "source_project": proj,
                "source_adapter": "vzoha",
                "source_record_key": klic,
                "model_id": "claude/dejiny-domu-skill",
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
                "structured": {
                    "persons": persons,
                    "dates": extract_all_full_dates(f"{datum_raw}\n{orig_text}\n{summary_text}"),
                    "house_numbers": houses,
                    "columns": extract_columns_from_orig(orig_text),
                    "priest_or_scribe": extract_priest_or_scribe(orig_text),
                },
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

        if scan_idx is not None:
            db.upsert_landmark(
                volume_uid=vol_uid,
                scan_index=scan_idx,
                landmark_type="house_sheet" if rtype in ("S", "G") else "year_start",
                record_type=rtype,
                year_from=event_year,
                year_to=event_year,
                place=settlement,
                house_number=houses[0] if houses else "",
                note=f"dejiny-domu: {klic}",
                source_project=proj,
                is_public_eligible=1 if priv.eligible else 0,
            )
            landmarks_count += 1

    # Fronta orientačních bodů z `pracovni/sdileni/body.jsonl`
    body_jsonl = root / "pracovni" / "sdileni" / "body.jsonl"
    if body_jsonl.exists():
        for line in body_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            b = json.loads(line)
            sv_key = b.get("svazek") or ""
            vol_uid = vol_uid_map.get(sv_key) or db.resolve_volume_uid(sv_key)
            if not vol_uid:
                continue
            db.upsert_landmark(
                volume_uid=vol_uid,
                scan_index=b.get("scan"),
                landmark_type="index_start" if b.get("letters") else "year_start",
                record_type=b.get("type") or "",
                year_from=b.get("year"),
                year_to=b.get("year_to") or b.get("year"),
                place=b.get("place") or "",
                letters=b.get("letters") or "",
                page_label=b.get("page") or "",
                note=b.get("note") or "",
                source_project=proj,
                is_public_eligible=1,
            )
            landmarks_count += 1

    landmarks_count += ingest_research_log_landmarks(db, data_dir / "research_log.md", source_project=proj)
    return {
        "volumes": volumes_count,
        "readings": readings_count,
        "landmarks": landmarks_count,
        "private_filtered": private_filtered,
    }
