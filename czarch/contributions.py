"""Append-only příspěvky komunity (`contributions/`), jejich CI validace a bezpečný import."""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .commons import _public_contributor
from .db import CzarchDB
from .privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES, evaluate_public_eligibility, sanitize_public_text
from .quality import recompute_consensus
from .util import normalize_ascii, safe_write_text, slugify

FORBIDDEN_EXTENSIONS: set[str] = {
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
    ".pdf",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".zip",
}

LEAKED_PATH_RE = re.compile(
    r"(?:file:///[A-Za-z]:|[A-Za-z]:\\\\[^\s\"']|[A-Za-z]:/(?:Dropbox|Users|Antigravity)|/(?:Users|home)/|Dropbox)",
    re.IGNORECASE,
)
VALID_KINDS: set[str] = {"volume", "landmark", "reading", "verification"}


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _matches_project_filter(
    raw_project: str,
    project_filter: set[str] | None,
    alias_map: dict[str, str] | None,
) -> bool:
    if not project_filter:
        return True
    norm_filter = {normalize_ascii(p) for p in project_filter if p}
    pub = _public_contributor(raw_project, alias_map)
    return normalize_ascii(raw_project) in norm_filter or normalize_ascii(pub) in norm_filter


def export_contribution(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    contributor: str,
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
    source_projects: set[str] | None = None,
    reference_year: int | None = None,
    clean: bool = True,
) -> dict[str, Any]:
    """Vyexportuje veřejně způsobilé záznamy jako append-only balíček přispěvatele (`CC0-1.0`) rozdělený do podsložek podle archivů."""
    contrib_slug = slugify(contributor)
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    root = Path(out_dir)
    contrib_dir = root / contrib_slug
    contrib_dir.mkdir(parents=True, exist_ok=True)

    cur = db.conn.cursor()
    locked_entries = {
        r["entry_uid"]
        for r in cur.execute("SELECT entry_uid FROM privacy_overrides WHERE force_private = 1").fetchall()
    }
    vols = [
        dict(r)
        for r in cur.execute(
            "SELECT * FROM volumes WHERE is_public_eligible = 1 ORDER BY archive_code, volume_uid"
        ).fetchall()
        if (r["archive_code"] or "local") not in excl
        and (r["volume_uid"].split(":")[1] if ":" in r["volume_uid"] else "local") not in excl
    ]

    files_meta: list[dict[str, Any]] = []
    archives_meta: dict[str, dict[str, int]] = {}
    written_files: set[Path] = set()
    counts = {"volumes": 0, "landmarks": 0, "readings": 0, "verifications": 0, "skipped_privacy": 0}

    for vol in vols:
        vuid = vol["volume_uid"]
        uid_arch = vuid.split(":")[1] if vuid.startswith("czarch:") and len(vuid.split(":")) >= 3 else ""
        arch = uid_arch or vol["archive_code"] or "local"

        landmarks_out: list[dict[str, Any]] = []
        for r in cur.execute(
            "SELECT * FROM landmarks WHERE volume_uid = ? AND is_public_eligible = 1 ORDER BY COALESCE(scan_index, 999999), landmark_id",
            (vuid,),
        ).fetchall():
            if not _matches_project_filter(r["source_project"] or "", source_projects, alias_map):
                continue
            landmarks_out.append(
                {
                    "schema": 1,
                    "license": "CC0-1.0",
                    "contributor": contrib_slug,
                    "kind": "landmark",
                    "volume_uid": vuid,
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
                    "source_project": _public_contributor(r["source_project"] or contrib_slug, alias_map),
                    "tier": "T0",
                }
            )

        readings_out: list[dict[str, Any]] = []
        exported_entry_uids: set[str] = set()
        for r in cur.execute(
            """SELECT * FROM readings
               WHERE volume_uid = ? AND is_public_eligible = 1
               ORDER BY COALESCE(scan_index, 999999), entry_uid, reading_id""",
            (vuid,),
        ).fetchall():
            if r["entry_uid"] in locked_entries:
                counts["skipped_privacy"] += 1
                continue
            if not _matches_project_filter(r["source_project"] or "", source_projects, alias_map):
                continue
            priv = evaluate_public_eligibility(
                r["record_type"],
                r["event_year"],
                url=r["permalink"] or vol["url"] or "",
                source_status=r["source_status"] or "doc",
                archiv_text=arch,
                svazek_text=vol["title"] or vuid,
                reference_year=reference_year,
            )
            if not priv.eligible:
                counts["skipped_privacy"] += 1
                continue
            exported_entry_uids.add(r["entry_uid"])
            readings_out.append(
                {
                    "schema": 1,
                    "license": "CC0-1.0",
                    "contributor": contrib_slug,
                    "kind": "reading",
                    "reading_id": r["reading_id"],
                    "entry_uid": r["entry_uid"],
                    "volume_uid": vuid,
                    "scan_uid": r["scan_uid"],
                    "scan_index": r["scan_index"],
                    "source_project": _public_contributor(r["source_project"] or contrib_slug, alias_map),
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
                    "permalink": r["permalink"] or vol["url"] or "",
                    "matriky_index_eligible": bool(priv.matriky_index_eligible),
                    "created_at": r["created_at"],
                }
            )

        verifs_out: list[dict[str, Any]] = []
        for v in cur.execute(
            """SELECT v.* FROM verifications v
               JOIN consensus_entries c ON v.entry_uid = c.entry_uid
               WHERE v.volume_uid = ? AND c.is_public_eligible = 1
               ORDER BY v.verified_at, v.verification_id""",
            (vuid,),
        ).fetchall():
            if v["entry_uid"] in locked_entries:
                continue
            if source_projects and v["entry_uid"] not in exported_entry_uids:
                continue
            verifs_out.append(
                {
                    "schema": 1,
                    "license": "CC0-1.0",
                    "contributor": contrib_slug,
                    "kind": "verification",
                    "verification_id": v["verification_id"],
                    "entry_uid": v["entry_uid"],
                    "volume_uid": vuid,
                    "scan_uid": v["scan_uid"],
                    "target_tier": v["target_tier"],
                    "reviewer": v["reviewer"],
                    "chosen_orig": v["chosen_orig"] or "",
                    "chosen_cs": v["chosen_cs"] or "",
                    "chosen_summary": v["chosen_summary"] or "",
                    "note": v["note"] or "",
                    "verified_at": v["verified_at"],
                }
            )

        if not (landmarks_out or readings_out or verifs_out):
            continue

        aliases = [
            a["alias_key"]
            for a in cur.execute("SELECT alias_key FROM volume_aliases WHERE volume_uid = ? ORDER BY alias_key", (vuid,)).fetchall()
        ]
        scans = {
            s["scan_uid"]: {
                "scan_index": s["scan_index"],
                "scan_label": s["scan_label"],
                "permalink": s["permalink"] or vol["url"] or "",
                "image_width": s["image_width"],
                "image_height": s["image_height"],
                "image_sha256": s["image_sha256"],
            }
            for s in cur.execute(
                "SELECT * FROM scans WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 999999), scan_uid",
                (vuid,),
            ).fetchall()
        }
        vol_record = {
            "schema": 1,
            "license": "CC0-1.0",
            "contributor": contrib_slug,
            "kind": "volume",
            "volume_uid": vuid,
            "archive_code": arch,
            "portal": vol["portal"],
            "portal_id": vol["portal_id"],
            "url": vol["url"],
            "signature": vol["signature"],
            "title": vol["title"],
            "places": json.loads(vol["places_json"] or "[]"),
            "records": json.loads(vol["records_json"] or "{}"),
            "scan_count": vol["scan_count"],
            "order_type": vol["order_type"],
            "aliases": aliases,
            "scans": scans,
        }

        records_for_file = [vol_record, *landmarks_out, *readings_out, *verifs_out]
        arch_slug = slugify(arch)
        vol_slug = slugify(vol["signature"] or vol["portal_id"] or vuid.split(":")[-1])[:48]
        v_hash = hashlib.sha256(vuid.encode("utf-8")).hexdigest()[:8]
        fname = f"{vol_slug}__{v_hash}.jsonl"
        rel_path = f"{arch_slug}/{fname}"
        target = contrib_dir / arch_slug / fname
        safe_write_text(
            target,
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records_for_file) + "\n",
        )
        written_files.add(target.resolve())
        files_meta.append(
            {
                "path": rel_path,
                "archive_code": arch_slug,
                "sha256": _sha256_file(target),
                "records": len(records_for_file),
                "volume_uid": vuid,
            }
        )
        arch_bucket = archives_meta.setdefault(
            arch_slug,
            {"volumes": 0, "landmarks": 0, "readings": 0, "verifications": 0},
        )
        arch_bucket["volumes"] += 1
        arch_bucket["landmarks"] += len(landmarks_out)
        arch_bucket["readings"] += len(readings_out)
        arch_bucket["verifications"] += len(verifs_out)
        counts["volumes"] += 1
        counts["landmarks"] += len(landmarks_out)
        counts["readings"] += len(readings_out)
        counts["verifications"] += len(verifs_out)

    if clean:
        for old_jf in list(contrib_dir.rglob("*.jsonl")):
            if old_jf.resolve() not in written_files:
                try:
                    old_jf.unlink()
                except OSError:
                    pass
        for sub_dir in sorted(
            (p for p in contrib_dir.rglob("*") if p.is_dir()),
            key=lambda x: len(x.parts),
            reverse=True,
        ):
            try:
                if not any(sub_dir.iterdir()):
                    sub_dir.rmdir()
            except OSError:
                pass

    manifest = {
        "schema": 1,
        "license": "CC0-1.0",
        "contributor": contrib_slug,
        "generated_at": _utcnow(),
        "counts": counts,
        "archives": dict(sorted(archives_meta.items())),
        "files": files_meta,
    }
    safe_write_text(contrib_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {
        "contributor": contrib_slug,
        "output_dir": str(contrib_dir),
        "files": len(files_meta),
        "archives": dict(sorted(archives_meta.items())),
        **counts,
    }


def _validate_crop_box(box: Any) -> str | None:
    if box is None:
        return None
    if not isinstance(box, list) or len(box) != 4:
        return "crop_box musí být 4prvkový seznam [x0, y0, x1, y1]"
    try:
        vals = [float(v) for v in box]
    except (TypeError, ValueError):
        return "crop_box obsahuje nečíselné souřadnice"
    if any(v < 0.0 or v > 1.0 for v in vals) or vals[0] >= vals[2] or vals[1] >= vals[3]:
        return f"crop_box mimo interval [0, 1] nebo neplatný obdélník: {vals}"
    return None


def validate_contributions(
    contrib_root: str | Path,
    *,
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Zkontroluje celou složku `contributions/` (Privacy Gate, zákaz binárních skenů, schémata)."""
    root = Path(contrib_root)
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {"contributors": 0, "archives": [], "files": 0, "jsonl_files": 0, "records": 0}

    if not root.exists():
        warnings.append(f"Složka {root} neexistuje — nic k validaci.")
        return {"ok": True, "errors": errors, "warnings": warnings, "stats": stats}

    all_files = [p for p in sorted(root.rglob("*")) if p.is_file()]
    if not all_files:
        warnings.append(f"Složka {root} neobsahuje žádné soubory.")
        return {"ok": True, "errors": errors, "warnings": warnings, "stats": stats}

    contrib_dirs: set[str] = set()
    seen_archives: set[str] = set()
    for p in all_files:
        rel = p.relative_to(root)
        stats["files"] += 1
        if p.suffix.lower() in FORBIDDEN_EXTENSIONS:
            errors.append(f"Zakázaný typ souboru ({p.suffix}): {rel}")
            continue
        if len(rel.parts) < 2:
            if p.name.lower() in ("readme.md", ".gitkeep"):
                continue
            errors.append(f"Soubor mimo podadresář přispěvatele (<contributor>/...): {rel}")
            continue
        if len(rel.parts) > 3:
            errors.append(f"Příliš hluboké zanoření souboru (povoleno max <contributor>/<archive>/<file>): {rel}")
            continue

        contrib_slug = rel.parts[0]
        archive_subdir = rel.parts[1] if len(rel.parts) == 3 else None
        contrib_dirs.add(contrib_slug)

        if p.name == "manifest.json":
            if len(rel.parts) != 2:
                errors.append(f"manifest.json musí být přímo v <contributor>/manifest.json: {rel}")
                continue
            try:
                manifest = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"Neplatný JSON manifest {rel}: {exc}")
                continue
            if manifest.get("license") != "CC0-1.0":
                errors.append(f"Manifest {rel} nemá licenci CC0-1.0")
            contrib_base = (root / contrib_slug).resolve()
            for fitem in manifest.get("files") or []:
                rel_item = str(fitem.get("path") or "")
                item_path = Path(rel_item)
                if not rel_item or item_path.is_absolute() or ".." in item_path.parts:
                    errors.append(f"Manifest {rel} obsahuje neplatnou cestu {rel_item!r}")
                    continue
                fpath = (root / contrib_slug / item_path).resolve()
                try:
                    fpath.relative_to(contrib_base)
                except ValueError:
                    errors.append(f"Manifest {rel} odkazuje mimo složku přispěvatele: {rel_item}")
                    continue
                if not fpath.exists():
                    errors.append(f"Manifest {rel} odkazuje na chybějící soubor {rel_item}")
                elif fitem.get("sha256") and _sha256_file(fpath) != fitem["sha256"]:
                    errors.append(f"Nesouhlasí SHA-256 pro {contrib_slug}/{rel_item}")
            continue

        if p.suffix.lower() != ".jsonl":
            if p.suffix.lower() in (".md", ".txt", ".json"):
                continue
            errors.append(f"Nepovolená přípona souboru v contributions: {rel}")
            continue

        stats["jsonl_files"] += 1
        for lineno, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw_line.strip():
                continue
            if "local_preview_path" in raw_line or LEAKED_PATH_RE.search(raw_line):
                errors.append(f"{rel}:{lineno}: zjištěna zakázaná lokální cesta nebo klíč local_preview_path")
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                errors.append(f"{rel}:{lineno}: neplatný JSON ({exc})")
                continue

            stats["records"] += 1
            if rec.get("schema") != 1:
                errors.append(f"{rel}:{lineno}: nepodporovaná verze schématu ({rec.get('schema')})")
            if rec.get("license") != "CC0-1.0":
                errors.append(f"{rel}:{lineno}: chybí licence CC0-1.0")
            if rec.get("contributor") != contrib_slug:
                errors.append(f"{rel}:{lineno}: contributor '{rec.get('contributor')}' neodpovídá složce '{contrib_slug}'")

            kind = rec.get("kind")
            if kind not in VALID_KINDS:
                errors.append(f"{rel}:{lineno}: neznámý typ záznamu kind='{kind}'")
                continue

            vuid = str(rec.get("volume_uid") or "")
            if not vuid.startswith("czarch:") or len(vuid.split(":")) < 3:
                errors.append(f"{rel}:{lineno}: neplatné kanonické URI svazku '{vuid}'")
                continue
            arch = vuid.split(":")[1]
            if arch in DEFAULT_EXCLUDED_EXPORT_ARCHIVES:
                errors.append(f"{rel}:{lineno}: zakázaný nearchivní/soukromý zdroj '{arch}'")
                continue
            arch_slug = slugify(arch)
            seen_archives.add(arch_slug)
            if archive_subdir and archive_subdir != arch_slug:
                errors.append(
                    f"{rel}:{lineno}: podsložka archivu '{archive_subdir}' neodpovídá archivu '{arch_slug}' ve volume_uid"
                )
                continue

            if kind == "reading":
                priv = evaluate_public_eligibility(
                    rec.get("record_type"),
                    rec.get("event_year"),
                    url=rec.get("permalink") or "",
                    source_status=rec.get("source_status") or "doc",
                    archiv_text=arch,
                    svazek_text=vuid,
                    reference_year=reference_year,
                )
                if not priv.eligible:
                    errors.append(f"{rel}:{lineno}: záznam nesplňuje Privacy Gate ({priv.reason})")
                box_err = _validate_crop_box(rec.get("crop_box"))
                if box_err:
                    errors.append(f"{rel}:{lineno}: {box_err}")

    stats["contributors"] = len(contrib_dirs)
    stats["archives"] = sorted(seen_archives)
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "stats": stats}


def import_contributions(
    db: CzarchDB,
    contrib_root: str | Path,
    *,
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Zvaliduje a bezpečně načte všechny příspěvky z `contributions/` do databáze czarch."""
    val = validate_contributions(contrib_root, reference_year=reference_year)
    if not val["ok"]:
        raise ValueError("Validace contributions selhala:\n- " + "\n- ".join(val["errors"][:20]))

    root = Path(contrib_root)
    if not root.exists():
        return {"volumes": 0, "landmarks": 0, "readings": 0, "verifications": 0, "validation": val}

    records_by_kind: dict[str, list[dict[str, Any]]] = {
        "volume": [],
        "landmark": [],
        "reading": [],
        "verification": [],
    }
    for jf in sorted(root.rglob("*.jsonl")):
        for raw_line in jf.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            rec = json.loads(raw_line)
            records_by_kind[rec["kind"]].append(rec)

    vol_map: dict[str, str] = {}
    vols_imported = 0
    for data in records_by_kind["volume"]:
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
        )
        vol_map[data["volume_uid"]] = vuid
        for ak in data.get("aliases") or []:
            db.conn.execute("INSERT OR IGNORE INTO volume_aliases (alias_key, volume_uid) VALUES (?, ?)", (ak, vuid))
        for _suid, sdata in (data.get("scans") or {}).items():
            db.upsert_scan(
                volume_uid=vuid,
                scan_index=sdata.get("scan_index"),
                scan_label=sdata.get("scan_label") or "",
                permalink=sdata.get("permalink") or data.get("url") or "",
                image_width=sdata.get("image_width"),
                image_height=sdata.get("image_height"),
                image_sha256=sdata.get("image_sha256") or "",
            )
        vols_imported += 1

    landmarks_imported = 0
    for lm in records_by_kind["landmark"]:
        vuid = vol_map.get(lm["volume_uid"], lm["volume_uid"])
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
            source_project=lm.get("source_project") or lm.get("contributor") or "contributions",
            is_public_eligible=1,
        )
        landmarks_imported += 1

    readings_imported = 0
    for r in records_by_kind["reading"]:
        vuid = vol_map.get(r["volume_uid"], r["volume_uid"])
        arch = vuid.split(":")[1] if ":" in vuid else ""
        priv = evaluate_public_eligibility(
            r.get("record_type"),
            r.get("event_year"),
            url=r.get("permalink") or "",
            source_status=r.get("source_status") or "doc",
            archiv_text=arch,
            svazek_text=vuid,
            reference_year=reference_year,
        )
        r_copy = dict(r)
        r_copy["volume_uid"] = vuid
        r_copy["is_public_eligible"] = 1 if priv.eligible else 0
        r_copy["privacy_reason"] = priv.reason
        r_copy["matriky_index_eligible"] = 1 if priv.matriky_index_eligible else 0
        r_copy["local_preview_path"] = ""
        db.upsert_scan(
            volume_uid=vuid,
            scan_index=r_copy.get("scan_index"),
            scan_label=str(r_copy.get("scan_index") or r_copy["scan_uid"]),
            permalink=r_copy.get("permalink") or "",
        )
        db.upsert_reading(r_copy)
        readings_imported += 1

    verifs_imported = 0
    for v in records_by_kind["verification"]:
        vuid = vol_map.get(v["volume_uid"], v["volume_uid"])
        db.conn.execute(
            """INSERT OR IGNORE INTO verifications (
                verification_id, entry_uid, volume_uid, scan_uid, target_tier, reviewer,
                chosen_orig, chosen_cs, chosen_summary, note, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                v["verification_id"],
                v["entry_uid"],
                vuid,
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

    cons = recompute_consensus(db)
    return {
        "volumes": vols_imported,
        "landmarks": landmarks_imported,
        "readings": readings_imported,
        "verifications": verifs_imported,
        "consensus": cons,
        "validation": val,
    }
