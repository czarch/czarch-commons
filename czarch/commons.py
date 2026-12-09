"""Obousměrná synchronizace mezi lokální SQLite databází a otevřeným Git Commons (`commons/`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .citations import CITATION_FIELDS, format_archival_citation
from .db import CzarchDB
from .privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES, evaluate_public_eligibility, sanitize_public_text
from .quality import recompute_consensus
from .util import safe_write_text, slugify


def _public_contributor(project: str, alias_map: dict[str, str] | None = None) -> str:
    if alias_map and project in alias_map:
        return alias_map[project]
    return project


def _volume_filename(vol: dict[str, Any]) -> str:
    base = slugify(vol.get("signature") or vol.get("portal_id") or vol["volume_uid"])[:64]
    suffix = slugify(vol.get("portal_id") or vol["volume_uid"].split(":")[-1])[:24]
    return f"{base}__{suffix}.json" if suffix and suffix not in base else f"{base}.json"


def export_to_commons(
    db: CzarchDB,
    commons_dir: str | Path,
    *,
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Exportuje výhradně veřejně způsobilé archivní záznamy (`is_public_eligible = 1`) do Git Commons bez binárních skenů."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    cdir = Path(commons_dir)
    volumes_dir = cdir / "volumes"
    readings_dir = cdir / "readings"
    volumes_dir.mkdir(parents=True, exist_ok=True)
    readings_dir.mkdir(parents=True, exist_ok=True)

    cur = db.conn.cursor()
    vols = [
        dict(r)
        for r in cur.execute(
            "SELECT * FROM volumes WHERE is_public_eligible = 1 ORDER BY archive_code, volume_uid"
        ).fetchall()
        if (r["archive_code"] or "local") not in excl
        and (r["volume_uid"].split(":")[1] if ":" in r["volume_uid"] else "local") not in excl
    ]

    exported_vols = 0
    exported_readings = 0
    exported_landmarks = 0

    for vol in vols:
        vuid = vol["volume_uid"]
        uid_arch = vuid.split(":")[1] if vuid.startswith("czarch:") and len(vuid.split(":")) >= 3 else ""
        arch = uid_arch or vol["archive_code"] or "local"
        fname = _volume_filename(vol)
        rel_stem = fname[:-5]

        aliases = [
            r["alias_key"]
            for r in cur.execute("SELECT alias_key FROM volume_aliases WHERE volume_uid = ? ORDER BY alias_key", (vuid,)).fetchall()
        ]
        landmarks = [
            {
                "landmark_id": r["landmark_id"],
                "scan_index": r["scan_index"],
                "scan_end": r["scan_end"],
                "landmark_type": r["landmark_type"],
                "record_type": r["record_type"],
                "year_from": r["year_from"],
                "year_to": r["year_to"],
                "place": r["place"],
                "house_number": r["house_number"],
                "letters": r["letters"],
                "page_label": r["page_label"],
                "note": sanitize_public_text(r["note"]),
                "source_project": _public_contributor(r["source_project"], alias_map),
                "tier": "T0",
            }
            for r in cur.execute(
                """SELECT * FROM landmarks
                   WHERE volume_uid = ? AND is_public_eligible = 1
                     AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
                     AND source_project != 'mapa-matrik'
                     AND source_project NOT LIKE 'mapa-matrik:%'
                   ORDER BY COALESCE(scan_index, 999999), landmark_id""",
                (vuid,),
            ).fetchall()
        ]
        scans = {
            r["scan_uid"]: {
                "scan_index": r["scan_index"],
                "scan_label": r["scan_label"],
                "permalink": r["permalink"],
                "image_width": r["image_width"],
                "image_height": r["image_height"],
                "image_sha256": r["image_sha256"],
            }
            for r in cur.execute(
                "SELECT * FROM scans WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 999999), scan_uid",
                (vuid,),
            ).fetchall()
        }

        # Čtení tohoto svazku (strictly is_public_eligible = 1, BEZ privacy_overrides a BEZ local_preview_path!)
        r_rows = [
            dict(r)
            for r in cur.execute(
                """SELECT * FROM readings
                   WHERE volume_uid = ? AND is_public_eligible = 1
                     AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
                     AND source_adapter NOT IN ('mapa_matrik', 'matriky_index')
                     AND NOT EXISTS (
                         SELECT 1 FROM privacy_overrides po
                         WHERE po.entry_uid = readings.entry_uid AND po.force_private = 1
                     )
                   ORDER BY COALESCE(scan_index, 999999), entry_uid, reading_id""",
                (vuid,),
            ).fetchall()
        ]
        if not (landmarks or r_rows):
            continue

        vol_payload = {
            "schema": 1,
            "license": "CC0-1.0",
            "volume_uid": vuid,
            "archive_code": arch,
            "portal": vol["portal"],
            "portal_id": vol["portal_id"],
            "url": vol["url"],
            "signature": vol["signature"],
            "title": vol["title"],
            "archive_branch": vol.get("archive_branch") or "",
            "fund_name": vol.get("fund_name") or "",
            "fund_abbr": vol.get("fund_abbr") or "",
            "nad_number": vol.get("nad_number") or "",
            "inv_no": vol.get("inv_no") or "",
            "ref_no": vol.get("ref_no") or "",
            "box_no": vol.get("box_no") or "",
            "book_signature": vol.get("book_signature") or "",
            "archival_citation": format_archival_citation(vol),
            "places": json.loads(vol["places_json"] or "[]"),
            "records": json.loads(vol["records_json"] or "{}"),
            "scan_count": vol["scan_count"],
            "order_type": vol["order_type"],
            "aliases": aliases,
            "landmarks": landmarks,
            "scans": scans,
        }
        safe_write_text(
            volumes_dir / arch / fname,
            json.dumps(vol_payload, ensure_ascii=False, indent=2) + "\n",
        )
        exported_vols += 1
        exported_landmarks += len(landmarks)

        if r_rows:
            lines: list[str] = []
            for r in r_rows:
                rec = {
                    "schema": 1,
                    "license": "CC0-1.0",
                    "reading_id": r["reading_id"],
                    "entry_uid": r["entry_uid"],
                    "volume_uid": r["volume_uid"],
                    "scan_uid": r["scan_uid"],
                    "scan_index": r["scan_index"],
                    "source_project": _public_contributor(r["source_project"], alias_map),
                    "source_adapter": r["source_adapter"],
                    "source_record_key": r["source_record_key"],
                    "model_id": r["model_id"],
                    "read_method": r["read_method"],
                    "record_type": r["record_type"],
                    "event_date_raw": r["event_date_raw"],
                    "event_date_iso": r["event_date_iso"],
                    "event_year": r["event_year"],
                    "settlement": r["settlement"],
                    "house_number": r["house_number"],
                    "title": r["title"],
                    "orig_text": r["orig_text"],
                    "cs_text": r["cs_text"],
                    "summary_text": r["summary_text"],
                    "structured": json.loads(r["structured_json"] or "{}"),
                    "crop_box": json.loads(r["crop_box_json"]) if r["crop_box_json"] else None,
                    "row_boxes": json.loads(r["row_boxes_json"]) if r["row_boxes_json"] else None,
                    "source_status": r["source_status"],
                    "uncertainty_flags": json.loads(r["uncertainty_flags_json"] or "[]"),
                    "q_score": r["q_score"],
                    "tier": r["tier"],
                    "permalink": r["permalink"],
                    "matriky_index_eligible": bool(r["matriky_index_eligible"]),
                    "created_at": r["created_at"],
                }
                lines.append(json.dumps(rec, ensure_ascii=False))
                exported_readings += 1
            safe_write_text(readings_dir / arch / f"{rel_stem}.jsonl", "\n".join(lines) + "\n")

    # Lidská ověření jen u veřejně způsobilých záznamů (bez vyloučených nearchivních zdrojů)
    verif_rows = []
    for v in cur.execute(
        """SELECT v.*, vol.archive_code AS vol_archive_code FROM verifications v
           JOIN consensus_entries c ON v.entry_uid = c.entry_uid
           JOIN volumes vol ON c.volume_uid = vol.volume_uid
           WHERE c.is_public_eligible = 1
             AND NOT EXISTS (
                 SELECT 1 FROM privacy_overrides po
                 WHERE po.entry_uid = v.entry_uid AND po.force_private = 1
             )
           ORDER BY v.verified_at, v.verification_id"""
    ).fetchall():
        vd = dict(v)
        arch_v = vd.pop("vol_archive_code", "local") or "local"
        if arch_v not in excl:
            verif_rows.append(vd)
    verif_lines = [json.dumps(v, ensure_ascii=False) for v in verif_rows]
    safe_write_text(cdir / "verifications.jsonl", ("\n".join(verif_lines) + "\n") if verif_lines else "")

    return {
        "volumes": exported_vols,
        "landmarks": exported_landmarks,
        "readings": exported_readings,
        "verifications": len(verif_rows),
    }


def import_from_commons(db: CzarchDB, commons_dir: str | Path) -> dict[str, int]:
    """Načte otevřená data z `commons/` do lokální SQLite DB a přepočítá konsenzus."""
    cdir = Path(commons_dir)
    vols_imported = 0
    landmarks_imported = 0
    readings_imported = 0
    verifs_imported = 0

    volumes_dir = cdir / "volumes"
    if volumes_dir.exists():
        for vf in sorted(volumes_dir.rglob("*.json")):
            data = json.loads(vf.read_text(encoding="utf-8"))
            vuid = db.resolve_or_register_volume(
                archiv_text=data.get("archive_code") or "",
                svazek_text=data.get("title") or data.get("signature") or "",
                url=data.get("url") or "",
                signature=data.get("signature") or "",
                places=data.get("places") or [],
                records=data.get("records") or {},
                scan_count=data.get("scan_count"),
                order_type=data.get("order_type") or "",
                explicit_volume_uid=data.get("volume_uid") or "",
                is_public_eligible=1,
                **{k: (data.get(k) or "") for k in CITATION_FIELDS},
            )
            for ak in data.get("aliases") or []:
                db.conn.execute("INSERT OR IGNORE INTO volume_aliases (alias_key, volume_uid) VALUES (?, ?)", (ak, vuid))
            for suid, sdata in (data.get("scans") or {}).items():
                db.upsert_scan(
                    volume_uid=vuid,
                    scan_index=sdata.get("scan_index"),
                    scan_label=sdata.get("scan_label") or "",
                    permalink=sdata.get("permalink") or data.get("url") or "",
                    image_width=sdata.get("image_width"),
                    image_height=sdata.get("image_height"),
                    image_sha256=sdata.get("image_sha256") or "",
                )
            for lm in data.get("landmarks") or []:
                db.upsert_landmark(
                    volume_uid=vuid,
                    scan_index=lm.get("scan_index"),
                    scan_end=lm.get("scan_end"),
                    landmark_type=lm.get("landmark_type") or "year_start",
                    record_type=lm.get("record_type") or "",
                    year_from=lm.get("year_from"),
                    year_to=lm.get("year_to"),
                    place=lm.get("place") or "",
                    house_number=lm.get("house_number") or "",
                    letters=lm.get("letters") or "",
                    page_label=lm.get("page_label") or "",
                    note=lm.get("note") or "",
                    source_project=lm.get("source_project") or "commons",
                    is_public_eligible=1,
                )
                landmarks_imported += 1
            vols_imported += 1

    readings_dir = cdir / "readings"
    if readings_dir.exists():
        for rf in sorted(readings_dir.rglob("*.jsonl")):
            for line in rf.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                priv = evaluate_public_eligibility(
                    r.get("record_type"),
                    r.get("event_year"),
                    url=r.get("permalink") or "",
                    source_status=r.get("source_status") or "doc",
                    svazek_text=r.get("volume_uid") or "",
                )
                r["is_public_eligible"] = 1 if priv.eligible else 0
                r["privacy_reason"] = priv.reason
                r["matriky_index_eligible"] = 1 if priv.matriky_index_eligible else 0
                db.upsert_scan(
                    volume_uid=r["volume_uid"],
                    scan_index=r.get("scan_index"),
                    scan_label=str(r.get("scan_index") or r["scan_uid"]),
                    permalink=r.get("permalink") or "",
                )
                db.upsert_reading(r)
                readings_imported += 1

    verif_file = cdir / "verifications.jsonl"
    if verif_file.exists():
        for line in verif_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            v = json.loads(line)
            db.conn.execute(
                """INSERT OR REPLACE INTO verifications (
                    verification_id, entry_uid, volume_uid, scan_uid, target_tier, reviewer,
                    chosen_orig, chosen_cs, chosen_summary, note, verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    v["verification_id"],
                    v["entry_uid"],
                    v["volume_uid"],
                    v["scan_uid"],
                    v["target_tier"],
                    v["reviewer"],
                    v.get("chosen_orig") or "",
                    v.get("chosen_cs") or "",
                    v.get("chosen_summary") or "",
                    v.get("note") or "",
                    v["verified_at"],
                ),
            )
            verifs_imported += 1
        db.conn.commit()

    recompute_consensus(db)
    return {
        "volumes": vols_imported,
        "landmarks": landmarks_imported,
        "readings": readings_imported,
        "verifications": verifs_imported,
    }
