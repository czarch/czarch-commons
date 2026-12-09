"""Export ověřeného HTR Ground-Truth datasetu pro Transkribus a Kraken (bez binárních obrázků v Gitu)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from PIL import Image

from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from ..quality import TIER_ORDER
from ..util import safe_write_text, slugify
from .alto_page import export_page_xml


def _infer_lang(text: str) -> str:
    low = (text or "").lower()
    if any(w in low for w in ("filius", "filia", "baptiz", "sepult", "testes")):
        return "lat"
    if any(w in low for w in ("sohn", "tochter", "ehegattin", "geboren", "getauft", "häusler")):
        return "de"
    return "cs"


def export_htr_dataset(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    min_tier: str = "T3",
    include_t2: bool = False,
    extract_local_crops: bool = False,
    local_crops_dir: str | Path | None = None,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje trénovací HTR dataset (Kraken manifest.jsonl + .gt.txt a Transkribus PAGE-XML)."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    effective_tier = "T2" if include_t2 and TIER_ORDER.get(min_tier, 3) > 2 else min_tier
    min_rank = TIER_ORDER.get(effective_tier, 3)

    base = Path(out_dir)
    kraken_dir = base / "kraken"
    transkribus_dir = base / "transkribus"
    kraken_dir.mkdir(parents=True, exist_ok=True)
    transkribus_dir.mkdir(parents=True, exist_ok=True)

    rows = [
        dict(r)
        for r in db.conn.execute(
            """SELECT c.*, v.archive_code, v.signature, v.url AS vol_url
               FROM consensus_entries c
               JOIN volumes v ON c.volume_uid = v.volume_uid
               WHERE c.is_public_eligible = 1 AND c.has_dispute = 0 AND length(trim(c.merged_orig)) > 0
                 AND NOT EXISTS (
                     SELECT 1 FROM readings r
                     WHERE r.entry_uid = c.entry_uid
                       AND (COALESCE(r.data_license, 'CC0-1.0') != 'CC0-1.0' OR r.source_adapter = 'matriky_index')
                 )
               ORDER BY c.final_tier DESC, c.final_q_score DESC, c.entry_uid"""
        ).fetchall()
        if TIER_ORDER.get(r["final_tier"], 1) >= min_rank and (r["archive_code"] or "local") not in excl
    ]

    manifest_lines: list[str] = []
    crops_copied = 0
    crops_target = Path(local_crops_dir) if local_crops_dir else (base.parent.parent / "pracovni" / "htr_crops")

    for r in rows:
        sid = r["entry_uid"]
        gt_rel = f"gt/{sid}.gt.txt"
        safe_write_text(kraken_dir / gt_rel, r["merged_orig"].strip() + "\n")
        lang = _infer_lang(r["merged_orig"])
        crop_box = json.loads(r["crop_box_json"]) if r.get("crop_box_json") else None

        sample = {
            "sample_id": sid,
            "volume_uid": r["volume_uid"],
            "scan_uid": r["scan_uid"],
            "scan_index": r["scan_index"],
            "permalink": r["permalink"] or r["vol_url"],
            "crop_box": crop_box,
            "language": lang,
            "tier": r["final_tier"],
            "q_score": r["final_q_score"],
            "gt_text_file": gt_rel,
            "text": r["merged_orig"].strip(),
        }

        if extract_local_crops:
            # Z lokální DB zkus dohledat lokální náhled (výhradně do gitignorované pracovní složky!)
            preview = db.conn.execute(
                "SELECT local_preview_path FROM readings WHERE entry_uid = ? AND length(local_preview_path) > 0 LIMIT 1",
                (sid,),
            ).fetchone()
            if preview and Path(preview["local_preview_path"]).exists():
                crops_target.mkdir(parents=True, exist_ok=True)
                dst = crops_target / f"{sid}.jpg"
                with Image.open(preview["local_preview_path"]) as im:
                    im.convert("RGB").save(dst, quality=92)
                sample["local_crop_path"] = str(dst)
                crops_copied += 1

        manifest_lines.append(json.dumps(sample, ensure_ascii=False))

    safe_write_text(kraken_dir / "manifest.jsonl", ("\n".join(manifest_lines) + "\n") if manifest_lines else "")

    # Transkribus PAGE-XML vrstva + metadata.json
    page_res = export_page_xml(db, transkribus_dir, min_tier=effective_tier, excluded_archives=excl)
    safe_write_text(
        transkribus_dir / "metadata.json",
        json.dumps(
            {
                "dataset": "czarch HTR Ground-Truth",
                "min_tier": effective_tier,
                "samples": len(rows),
                "page_xml_files": page_res["files"],
                "license": "CC0-1.0",
                "contains_images": False,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )

    return {
        "samples": len(rows),
        "transkribus_files": page_res["files"],
        "local_crops_extracted": crops_copied,
    }
