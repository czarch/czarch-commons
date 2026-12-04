"""Tvorba veřejného SQLite snapshotu (`czarch-public.db.gz`) a bezpečný `pull` do lokální databáze."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import sqlite3
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from .commons import export_to_commons, import_from_commons
from .db import CzarchDB
from .privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES, evaluate_public_eligibility
from .quality import recompute_consensus
from .util import safe_write_bytes, safe_write_text

DEFAULT_SNAPSHOT_URL = "https://github.com/czarch/czarch-commons/releases/latest/download/czarch-public.db.gz"


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def build_public_snapshot(
    db: CzarchDB,
    out_path: str | Path,
    *,
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
) -> dict[str, Any]:
    """Vytvoří čistý gzipovaný veřejný SQLite snapshot bez soukromých záznamů a lokálních cest."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives

    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        commons_tmp = t / "commons"
        snap_db_path = t / "czarch-public.db"

        exp_stats = export_to_commons(db, commons_tmp, alias_map=alias_map, excluded_archives=excl)
        snap_db = CzarchDB(snap_db_path)
        try:
            import_from_commons(snap_db, commons_tmp)
            snap_db.conn.execute("UPDATE readings SET local_preview_path = ''")
            snap_db.conn.commit()
            snap_db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            snap_db.conn.execute("VACUUM")
            counts = {
                "volumes": snap_db.conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0],
                "landmarks": snap_db.conn.execute("SELECT COUNT(*) FROM landmarks").fetchone()[0],
                "readings": snap_db.conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0],
                "consensus_entries": snap_db.conn.execute("SELECT COUNT(*) FROM consensus_entries").fetchone()[0],
                "verifications": snap_db.conn.execute("SELECT COUNT(*) FROM verifications").fetchone()[0],
            }
        finally:
            snap_db.close()

        raw_bytes = snap_db_path.read_bytes()
        gz_bytes = gzip.compress(raw_bytes, compresslevel=9, mtime=0)
        safe_write_bytes(target, gz_bytes)
        gz_sha256 = hashlib.sha256(gz_bytes).hexdigest()

    manifest = {
        "schema": 1,
        "license": "CC0-1.0",
        "generated_at": _utcnow(),
        "artifact": target.name,
        "sha256": gz_sha256,
        "size_bytes": len(gz_bytes),
        "raw_db_bytes": len(raw_bytes),
        "exported_commons": exp_stats,
        "counts": counts,
    }
    manifest_path = target.parent / "snapshot-manifest.json"
    safe_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {
        "output": str(target),
        "manifest": str(manifest_path),
        "sha256": gz_sha256,
        "size_bytes": len(gz_bytes),
        **counts,
    }


def _read_snapshot_bytes(source: str | Path) -> bytes:
    src_str = str(source)
    if src_str.startswith(("http://", "https://")):
        req = urllib.request.Request(src_str, headers={"User-Agent": "czarch/0.2.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    p = Path(src_str)
    if not p.exists():
        raise FileNotFoundError(f"Snapshot neexistuje: {p}")
    return p.read_bytes()


def pull_public_snapshot(
    db: CzarchDB,
    source: str | Path = DEFAULT_SNAPSHOT_URL,
    *,
    expected_sha256: str = "",
) -> dict[str, Any]:
    """Stáhne veřejný snapshot (`czarch-public.db.gz`) a bezpečně jej sloučí s lokální DB."""
    payload = _read_snapshot_bytes(source)
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if expected_sha256 and actual_sha256.lower() != expected_sha256.strip().lower():
        raise ValueError(f"Nesouhlasí SHA-256 snapshotu: očekáváno {expected_sha256}, získáno {actual_sha256}")

    raw_db_bytes = gzip.decompress(payload) if payload[:2] == b"\x1f\x8b" else payload

    with tempfile.TemporaryDirectory() as tmp:
        src_path = Path(tmp) / "pulled.db"
        src_path.write_bytes(raw_db_bytes)
        src_conn = sqlite3.connect(str(src_path))
        src_conn.row_factory = sqlite3.Row
        try:
            volumes_merged = 0
            landmarks_merged = 0
            readings_added = 0
            verifications_added = 0

            vol_rows = src_conn.execute(
                "SELECT * FROM volumes WHERE is_public_eligible = 1 ORDER BY archive_code, volume_uid"
            ).fetchall()
            vol_map: dict[str, str] = {}
            for v in vol_rows:
                arch = v["archive_code"] or "local"
                if arch in DEFAULT_EXCLUDED_EXPORT_ARCHIVES:
                    continue
                vuid = db.resolve_or_register_volume(
                    archiv_text=arch,
                    svazek_text=v["title"] or v["signature"] or "",
                    url=v["url"] or "",
                    signature=v["signature"] or "",
                    places=json.loads(v["places_json"] or "[]"),
                    records=json.loads(v["records_json"] or "{}"),
                    scan_count=v["scan_count"],
                    order_type=v["order_type"] or "",
                    explicit_volume_uid=v["volume_uid"],
                    is_public_eligible=1,
                )
                vol_map[v["volume_uid"]] = vuid
                volumes_merged += 1

            for a in src_conn.execute("SELECT alias_key, volume_uid FROM volume_aliases").fetchall():
                target_vuid = vol_map.get(a["volume_uid"], a["volume_uid"])
                if target_vuid in vol_map.values():
                    db.conn.execute(
                        "INSERT OR IGNORE INTO volume_aliases (alias_key, volume_uid) VALUES (?, ?)",
                        (a["alias_key"], target_vuid),
                    )

            for s in src_conn.execute("SELECT * FROM scans").fetchall():
                if s["volume_uid"] not in vol_map:
                    continue
                db.upsert_scan(
                    volume_uid=vol_map[s["volume_uid"]],
                    scan_index=s["scan_index"],
                    scan_label=s["scan_label"] or "",
                    scan_uuid=s["scan_uuid"] or "",
                    permalink=s["permalink"] or "",
                    image_width=s["image_width"],
                    image_height=s["image_height"],
                    image_sha256=s["image_sha256"] or "",
                )

            for lm in src_conn.execute("SELECT * FROM landmarks WHERE is_public_eligible = 1").fetchall():
                if lm["volume_uid"] not in vol_map:
                    continue
                db.upsert_landmark(
                    volume_uid=vol_map[lm["volume_uid"]],
                    scan_index=lm["scan_index"],
                    scan_end=lm["scan_end"],
                    landmark_type=lm["landmark_type"],
                    record_type=lm["record_type"] or "",
                    year_from=lm["year_from"],
                    year_to=lm["year_to"],
                    place=lm["place"] or "",
                    house_number=lm["house_number"] or "",
                    letters=lm["letters"] or "",
                    page_label=lm["page_label"] or "",
                    note=lm["note"] or "",
                    source_project=lm["source_project"] or "czarch-commons",
                    is_public_eligible=1,
                )
                landmarks_merged += 1

            for r in src_conn.execute("SELECT * FROM readings WHERE is_public_eligible = 1").fetchall():
                if r["volume_uid"] not in vol_map:
                    continue
                if db.conn.execute("SELECT 1 FROM readings WHERE reading_id = ?", (r["reading_id"],)).fetchone():
                    continue
                target_vuid = vol_map[r["volume_uid"]]
                arch = target_vuid.split(":")[1] if ":" in target_vuid else ""
                if arch in DEFAULT_EXCLUDED_EXPORT_ARCHIVES:
                    continue
                priv = evaluate_public_eligibility(
                    r["record_type"],
                    r["event_year"],
                    url=r["permalink"] or "",
                    source_status=r["source_status"] or "doc",
                    archiv_text=arch,
                    svazek_text=target_vuid,
                )
                if not priv.eligible:
                    continue
                db.upsert_reading(
                    {
                        "reading_id": r["reading_id"],
                        "entry_uid": r["entry_uid"],
                        "volume_uid": target_vuid,
                        "scan_uid": r["scan_uid"],
                        "scan_index": r["scan_index"],
                        "source_project": r["source_project"],
                        "source_adapter": r["source_adapter"],
                        "source_record_key": r["source_record_key"],
                        "model_id": r["model_id"] or "",
                        "read_method": r["read_method"] or "",
                        "record_type": r["record_type"],
                        "event_date_raw": r["event_date_raw"] or "",
                        "event_date_iso": r["event_date_iso"],
                        "event_year": r["event_year"],
                        "settlement": r["settlement"] or "",
                        "house_number": r["house_number"] or "",
                        "title": r["title"] or "",
                        "orig_text": r["orig_text"] or "",
                        "cs_text": r["cs_text"] or "",
                        "summary_text": r["summary_text"] or "",
                        "structured": json.loads(r["structured_json"] or "{}"),
                        "crop_box": json.loads(r["crop_box_json"]) if r["crop_box_json"] else None,
                        "row_boxes": json.loads(r["row_boxes_json"]) if r["row_boxes_json"] else None,
                        "source_status": r["source_status"] or "doc",
                        "uncertainty_flags": json.loads(r["uncertainty_flags_json"] or "[]"),
                        "q_score": r["q_score"],
                        "tier": r["tier"],
                        "local_preview_path": "",
                        "permalink": r["permalink"] or "",
                        "is_public_eligible": 1,
                        "privacy_reason": priv.reason,
                        "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
                        "created_at": r["created_at"],
                    }
                )
                readings_added += 1

            for v in src_conn.execute("SELECT * FROM verifications").fetchall():
                if v["volume_uid"] not in vol_map:
                    continue
                cur_v = db.conn.execute(
                    """INSERT OR IGNORE INTO verifications (
                        verification_id, entry_uid, volume_uid, scan_uid, target_tier, reviewer,
                        chosen_orig, chosen_cs, chosen_summary, note, verified_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        v["verification_id"],
                        v["entry_uid"],
                        vol_map[v["volume_uid"]],
                        v["scan_uid"],
                        v["target_tier"],
                        v["reviewer"],
                        v["chosen_orig"] or "",
                        v["chosen_cs"] or "",
                        v["chosen_summary"] or "",
                        v["note"] or "",
                        v["verified_at"],
                    ),
                )
                verifications_added += max(0, cur_v.rowcount)
            db.conn.commit()
        finally:
            src_conn.close()

    cons = recompute_consensus(db)
    return {
        "source": str(source),
        "sha256": actual_sha256,
        "volumes_merged": volumes_merged,
        "landmarks_merged": landmarks_merged,
        "readings_added": readings_added,
        "verifications_added": verifications_added,
        "consensus": cons,
    }
