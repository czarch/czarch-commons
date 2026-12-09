"""Export a validace balíčku RO-Crate 1.1 + metadat pro Národní repozitářovou platformu (NRP)."""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import mimetypes
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from ..citations import CITATION_FIELDS, format_archival_citation
from ..commons import _public_contributor, export_to_commons
from ..contributions import FORBIDDEN_EXTENSIONS, LEAKED_PATH_RE
from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES, evaluate_public_eligibility, sanitize_public_text
from ..quality import recompute_consensus
from ..util import safe_write_text, slugify
from .alto_page import export_alto_xml, export_page_xml
from .csv_index import export_archive_csv
from .iiif_userscript import export_iiif_annotations

ROCRATE_CONTEXT = "https://w3id.org/ro/crate/1.1/context"
ROCRATE_SPEC = "https://w3id.org/ro/crate/1.1"
CC0_URL = "https://creativecommons.org/publicdomain/zero/1.0/"
REPO_URL = "https://github.com/czarch/czarch-commons"
DATA_REPO_URL = "https://github.com/czarch/czarch-data"
BINARY_SCAN_EXTS = FORBIDDEN_EXTENSIONS - {".zip"}


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _today_iso() -> str:
    return datetime.date.today().isoformat()


def _guess_mime(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".jsonl"):
        return "application/x-ndjson"
    if name.endswith(".json"):
        return "application/json"
    if name.endswith(".xml"):
        return "application/xml"
    if name.endswith(".csv"):
        return "text/csv"
    if name.endswith(".tsv"):
        return "text/tab-separated-values"
    if name.endswith(".yaml") or name.endswith(".yml"):
        return "application/yaml"
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_filtered_db(
    source_db: CzarchDB,
    target_path: Path,
    *,
    volume_uid: str = "",
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
) -> tuple[CzarchDB, dict[str, Any]]:
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    target_vuid = ""
    if volume_uid:
        target_vuid = source_db.resolve_volume_uid(volume_uid) or volume_uid

    cur = source_db.conn.cursor()
    locked_entries = {
        r["entry_uid"]
        for r in cur.execute("SELECT entry_uid FROM privacy_overrides WHERE force_private = 1").fetchall()
    }
    filtered = CzarchDB(target_path)

    vols = [
        dict(r)
        for r in cur.execute(
            "SELECT * FROM volumes WHERE is_public_eligible = 1 ORDER BY archive_code, volume_uid"
        ).fetchall()
        if (r["archive_code"] or "local") not in excl
        and (r["volume_uid"].split(":")[1] if ":" in r["volume_uid"] else "local") not in excl
        and (not target_vuid or r["volume_uid"] == target_vuid)
    ]

    contributors: set[str] = set()
    models: set[str] = set()
    vol_summaries: list[dict[str, Any]] = []

    for v in vols:
        vuid = v["volume_uid"]
        filtered.resolve_or_register_volume(
            archiv_text=v["archive_code"] or "",
            svazek_text=v["title"] or v["signature"] or "",
            url=v["url"] or "",
            signature=v["signature"] or "",
            places=json.loads(v["places_json"] or "[]"),
            records=json.loads(v["records_json"] or "{}"),
            scan_count=v["scan_count"],
            order_type=v["order_type"] or "",
            explicit_volume_uid=vuid,
            is_public_eligible=1,
            **{k: (v.get(k) or "") for k in CITATION_FIELDS},
        )
        for a in cur.execute("SELECT alias_key FROM volume_aliases WHERE volume_uid = ?", (vuid,)).fetchall():
            filtered.conn.execute(
                "INSERT OR IGNORE INTO volume_aliases (alias_key, volume_uid) VALUES (?, ?)",
                (a["alias_key"], vuid),
            )
        for s in cur.execute("SELECT * FROM scans WHERE volume_uid = ?", (vuid,)).fetchall():
            filtered.upsert_scan(
                volume_uid=vuid,
                scan_index=s["scan_index"],
                scan_label=s["scan_label"] or "",
                scan_uuid=s["scan_uuid"] or "",
                permalink=s["permalink"] or v["url"] or "",
                image_width=s["image_width"],
                image_height=s["image_height"],
                image_sha256=s["image_sha256"] or "",
            )

        lm_count = 0
        for lm in cur.execute(
            """SELECT * FROM landmarks
               WHERE volume_uid = ? AND is_public_eligible = 1
                 AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
                 AND source_project != 'mapa-matrik'
                 AND source_project NOT LIKE 'mapa-matrik:%'""",
            (vuid,),
        ).fetchall():
            contrib = _public_contributor(lm["source_project"] or "czarch", alias_map)
            contributors.add(contrib)
            filtered.upsert_landmark(
                volume_uid=vuid,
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
                note=sanitize_public_text(lm["note"] or ""),
                source_project=contrib,
                is_public_eligible=1,
            )
            lm_count += 1

        r_count = 0
        for r in cur.execute(
            """SELECT * FROM readings
               WHERE volume_uid = ? AND is_public_eligible = 1
                 AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
                 AND source_adapter NOT IN ('mapa_matrik', 'matriky_index')""",
            (vuid,),
        ).fetchall():
            if r["entry_uid"] in locked_entries:
                continue
            priv = evaluate_public_eligibility(
                r["record_type"],
                r["event_year"],
                url=r["permalink"] or v["url"] or "",
                source_status=r["source_status"] or "doc",
                archiv_text=v["archive_code"] or "",
                svazek_text=v["title"] or vuid,
            )
            if not priv.eligible:
                continue
            contrib = _public_contributor(r["source_project"], alias_map)
            contributors.add(contrib)
            if r["model_id"]:
                models.add(r["model_id"])
            filtered.upsert_reading(
                {
                    "reading_id": r["reading_id"],
                    "entry_uid": r["entry_uid"],
                    "volume_uid": vuid,
                    "scan_uid": r["scan_uid"],
                    "scan_index": r["scan_index"],
                    "source_project": contrib,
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
                    "permalink": r["permalink"] or v["url"] or "",
                    "is_public_eligible": 1,
                    "privacy_reason": priv.reason,
                    "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
                    "created_at": r["created_at"],
                }
            )
            r_count += 1

        if lm_count == 0 and r_count == 0:
            filtered.conn.execute("DELETE FROM scans WHERE volume_uid = ?", (vuid,))
            filtered.conn.execute("DELETE FROM volume_aliases WHERE volume_uid = ?", (vuid,))
            filtered.conn.execute("DELETE FROM volumes WHERE volume_uid = ?", (vuid,))
            continue

        for vf in cur.execute(
            """SELECT v.* FROM verifications v
               JOIN consensus_entries c ON v.entry_uid = c.entry_uid
               WHERE v.volume_uid = ? AND c.is_public_eligible = 1
                 AND EXISTS (
                     SELECT 1 FROM readings r
                     WHERE r.entry_uid = v.entry_uid
                       AND COALESCE(r.data_license, 'CC0-1.0') = 'CC0-1.0'
                       AND r.source_adapter NOT IN ('mapa_matrik', 'matriky_index')
                 )""",
            (vuid,),
        ).fetchall():
            if vf["entry_uid"] in locked_entries:
                continue
            filtered.conn.execute(
                """INSERT OR REPLACE INTO verifications (
                    verification_id, entry_uid, volume_uid, scan_uid, target_tier, reviewer,
                    chosen_orig, chosen_cs, chosen_summary, note, verified_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    vf["verification_id"],
                    vf["entry_uid"],
                    vuid,
                    vf["scan_uid"],
                    vf["target_tier"],
                    vf["reviewer"],
                    vf["chosen_orig"] or "",
                    vf["chosen_cs"] or "",
                    vf["chosen_summary"] or "",
                    vf["note"] or "",
                    vf["verified_at"],
                ),
            )
        vol_summaries.append(
            {
                "volume_uid": vuid,
                "archive_code": v["archive_code"],
                "signature": v["signature"] or v["title"] or vuid,
                "title": v["title"] or v["signature"] or vuid,
                "archival_citation": format_archival_citation(v),
                "url": v["url"] or "",
                "landmarks": lm_count,
                "readings": r_count,
            }
        )

    filtered.conn.commit()
    cons = recompute_consensus(filtered)
    tier_counts = {
        row["final_tier"]: row["cnt"]
        for row in filtered.conn.execute(
            "SELECT final_tier, COUNT(*) AS cnt FROM consensus_entries WHERE is_public_eligible = 1 GROUP BY final_tier"
        ).fetchall()
    }
    return filtered, {
        "volumes": vol_summaries,
        "contributors": sorted(contributors),
        "models": sorted(models),
        "consensus": cons,
        "tiers": tier_counts,
    }


def _render_preview_html(
    *,
    title: str,
    version: str,
    description: str,
    creator_name: str,
    community_slug: str,
    meta: dict[str, Any],
    file_records: list[dict[str, Any]],
) -> str:
    vol_rows_list: list[str] = []
    for v in meta["volumes"][:250]:
        url_cell = (
            f'<a href="{html.escape(v["url"])}" target="_blank" rel="noopener">Odkaz do archivu</a>'
            if v["url"]
            else "–"
        )
        vol_rows_list.append(
            f"<tr><td>{html.escape(v['archive_code'])}</td>"
            f"<td>{html.escape(v.get('archival_citation') or v['signature'])}</td>"
            f"<td><code>{html.escape(v['volume_uid'])}</code></td>"
            f"<td>{v['landmarks']}</td>"
            f"<td>{v['readings']}</td>"
            f"<td>{url_cell}</td></tr>"
        )
    vol_rows = "\n".join(vol_rows_list)
    file_rows = "\n".join(
        f"<tr><td><code>{html.escape(f['path'])}</code></td>"
        f"<td>{html.escape(f['mime'])}</td>"
        f"<td>{f['size']:,} B</td>"
        f"<td><code>{html.escape(f['sha256'][:16])}…</code></td></tr>"
        for f in file_records[:250]
    )
    tiers_txt = ", ".join(f"{k}: {v}" for k, v in sorted(meta["tiers"].items())) or "žádné"
    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)} – RO-Crate 1.1 Preview</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 2rem auto; max-width: 1080px; padding: 0 1rem; color: #0f172a; line-height: 1.5; }}
    header {{ border-bottom: 2px solid #e2e8f0; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
    .badges span {{ display: inline-block; background: #e2e8f0; border-radius: 6px; padding: 0.2rem 0.6rem; margin-right: 0.4rem; font-size: 0.85rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 0.8rem; margin: 1.2rem 0; }}
    .card {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 0.8rem 1rem; }}
    .card b {{ display: block; font-size: 1.4rem; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; margin-top: 0.8rem; }}
    th, td {{ border-bottom: 1px solid #e2e8f0; padding: 0.45rem 0.6rem; text-align: left; vertical-align: top; }}
    th {{ background: #f1f5f9; }}
    code {{ background: #f1f5f9; padding: 0.1rem 0.3rem; border-radius: 4px; }}
  </style>
</head>
<body>
  <header>
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(description)}</p>
    <div class="badges">
      <span>RO-Crate 1.1</span>
      <span>Licence: CC0-1.0</span>
      <span>Verze: {html.escape(version)}</span>
      <span>NRP Komunita: {html.escape(community_slug)}</span>
      <span>Kurátor: {html.escape(creator_name)}</span>
    </div>
  </header>

  <section class="grid">
    <div class="card"><b>{len(meta['volumes'])}</b>Veřejných archivních svazků</div>
    <div class="card"><b>{meta['consensus'].get('entries', 0)}</b>Konsenzuálních zápisů ({html.escape(tiers_txt)})</div>
    <div class="card"><b>{len(file_records)}</b>Datových souborů (0 binárních skenů)</div>
    <div class="card"><b>{len(meta['contributors'])}</b>Přispěvatelských projektů</div>
  </section>

  <h2>Provenience a ochrana soukromí</h2>
  <ul>
    <li>Software: <a href="{REPO_URL}" target="_blank" rel="noopener">czarch 0.2.0</a> (MIT)</li>
    <li>Všechny zápisy prošly zákonnou kontrolou lhůt (<code>N &gt;= 100</code>, <code>O &gt;= 75</code>, <code>Z &gt;= 30</code>, sčítání <code>&lt;= 1921</code>) bez binárních skenů a bez údajů o žijících osobách.</li>
    <li>Přispěvatelé: {html.escape(', '.join(meta['contributors']) or '–')}</li>
    <li>Modely použité při čtení: {html.escape(', '.join(meta['models']) or '–')}</li>
  </ul>

  <h2>Archivní svazky ({len(meta['volumes'])})</h2>
  <table>
    <thead><tr><th>Archiv</th><th>Signatura</th><th>Kanonické URI</th><th>T0</th><th>Čtení</th><th>Originál</th></tr></thead>
    <tbody>{vol_rows}</tbody>
  </table>

  <h2>Obsažené datové soubory ({len(file_records)})</h2>
  <table>
    <thead><tr><th>Cesta</th><th>MIME</th><th>Velikost</th><th>SHA-256</th></tr></thead>
    <tbody>{file_rows}</tbody>
  </table>
</body>
</html>
"""


def export_rocrate(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    release_version: str = "",
    title: str = "",
    description: str = "",
    creator_name: str = "Karel Berka",
    creator_orcid: str = "",
    min_tier: str = "T1",
    volume_uid: str = "",
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
    community_slug: str = "czarch-commons",
    make_zip: bool = True,
) -> dict[str, Any]:
    """Vyexportuje veřejnou sadu v balíčku RO-Crate 1.1 včetně `nrp-metadata.json` pro EOSC CZ / NRP."""
    crate_dir = Path(out_dir)
    data_dir = crate_dir / "data"
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    ver = release_version.strip() or datetime.date.today().strftime("%Y.%m")
    crate_title = title.strip() or f"czarch-commons: Otevřené přepisy českých archiválií ({ver})"
    crate_desc = description.strip() or (
        "Kurátorovaná sada přepisů, normalizovaných souřadnic a T0 orientačních bodů českých historických "
        "matrik a sčítacích operátů (ALTO-XML v4.2, PAGE-XML 2019, IIIF v3, CSV, JSONL) pod licencí CC0-1.0, "
        "bez binárních skenů a bez údajů o žijících osobách."
    )

    with tempfile.TemporaryDirectory() as tmp:
        filtered_db, meta = _build_filtered_db(
            db,
            Path(tmp) / "filtered.db",
            volume_uid=volume_uid,
            alias_map=alias_map,
            excluded_archives=excluded_archives,
        )
        try:
            export_to_commons(filtered_db, data_dir / "commons", alias_map=alias_map, excluded_archives=excluded_archives)
            export_alto_xml(filtered_db, data_dir / "alto", min_tier=min_tier, excluded_archives=excluded_archives)
            export_page_xml(filtered_db, data_dir / "page_xml", min_tier=min_tier, excluded_archives=excluded_archives)
            export_iiif_annotations(filtered_db, data_dir / "iiif", excluded_archives=excluded_archives)
            export_archive_csv(filtered_db, data_dir / "indexes", min_tier=min_tier, excluded_archives=excluded_archives)
        finally:
            filtered_db.close()

    file_records: list[dict[str, Any]] = []
    for p in sorted(data_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(crate_dir).as_posix()
        file_records.append(
            {
                "path": rel,
                "mime": _guess_mime(p),
                "size": p.stat().st_size,
                "sha256": _sha256_file(p),
            }
        )

    now_iso = _utcnow()
    today_iso = _today_iso()
    creator_id = creator_orcid.strip() if creator_orcid.strip().startswith("http") else (
        f"https://orcid.org/{creator_orcid.strip()}" if creator_orcid.strip() else f"#creator-{slugify(creator_name)}"
    )

    based_on_nodes: list[dict[str, Any]] = []
    based_on_refs: list[dict[str, str]] = []
    seen_based_ids: set[str] = set()
    for v in meta["volumes"]:
        ref_id = v["url"] or f"urn:{v['volume_uid']}"
        if ref_id in seen_based_ids:
            continue
        seen_based_ids.add(ref_id)
        based_on_refs.append({"@id": ref_id})
        based_on_nodes.append(
            {
                "@id": ref_id,
                "@type": "CreativeWork",
                "name": v.get("archival_citation") or v["title"] or v["signature"],
                "identifier": v["volume_uid"],
            }
        )

    graph: list[dict[str, Any]] = [
        {
            "@id": "ro-crate-metadata.json",
            "@type": "CreativeWork",
            "conformsTo": {"@id": ROCRATE_SPEC},
            "about": {"@id": "./"},
        },
        {
            "@id": "./",
            "@type": "Dataset",
            "name": crate_title,
            "description": crate_desc,
            "version": ver,
            "datePublished": today_iso,
            "license": {"@id": CC0_URL},
            "author": {"@id": creator_id},
            "hasPart": [{"@id": f["path"]} for f in file_records],
            "isBasedOn": based_on_refs,
            "keywords": ["Czech archives", "genealogy", "ALTO-XML", "PAGE-XML", "IIIF", "HTR", "RO-Crate", "czarch"],
        },
        {
            "@id": CC0_URL,
            "@type": "CreativeWork",
            "name": "CC0 1.0 Universal (Public Domain Dedication)",
            "identifier": "CC0-1.0",
        },
        {
            "@id": creator_id,
            "@type": "Person",
            "name": creator_name,
        },
        {
            "@id": "#czarch-software",
            "@type": "SoftwareApplication",
            "name": "czarch",
            "url": REPO_URL,
            "softwareVersion": "0.2.0",
            "license": "https://opensource.org/licenses/MIT",
        },
        {
            "@id": "#action-czarch-export",
            "@type": "CreateAction",
            "name": f"czarch export-rocrate ({ver})",
            "description": (
                f"Export {len(meta['volumes'])} svazků a {meta['consensus'].get('entries', 0)} konsenzuálních zápisů "
                f"po kontrole zákonných lhůt; přispěvatelé: {', '.join(meta['contributors']) or 'komunita'}; "
                f"modely: {', '.join(meta['models']) or 'neuvedeno'}."
            ),
            "endTime": now_iso,
            "agent": {"@id": creator_id},
            "instrument": {"@id": "#czarch-software"},
            "object": based_on_refs[:100],
            "result": {"@id": "./"},
        },
        *based_on_nodes,
        *[
            {
                "@id": f["path"],
                "@type": "File",
                "name": Path(f["path"]).name,
                "encodingFormat": f["mime"],
                "contentSize": str(f["size"]),
                "sha256": f["sha256"],
            }
            for f in file_records
        ],
    ]

    crate_meta = {"@context": ROCRATE_CONTEXT, "@graph": graph}
    safe_write_text(crate_dir / "ro-crate-metadata.json", json.dumps(crate_meta, ensure_ascii=False, indent=2) + "\n")

    preview_html = _render_preview_html(
        title=crate_title,
        version=ver,
        description=crate_desc,
        creator_name=creator_name,
        community_slug=community_slug,
        meta=meta,
        file_records=file_records,
    )
    safe_write_text(crate_dir / "ro-crate-preview.html", preview_html)

    creator_entry: dict[str, Any] = {"person_or_org": {"type": "personal", "family_name": creator_name.split()[-1], "given_name": " ".join(creator_name.split()[:-1]) or creator_name, "name": creator_name}}
    if creator_orcid.strip():
        creator_entry["person_or_org"]["identifiers"] = [{"scheme": "orcid", "identifier": creator_orcid.strip()}]

    nrp_metadata = {
        "schema": "nrp-inveniordm-v1",
        "community": community_slug,
        "access": {"record": "public", "files": "public"},
        "files": {"enabled": True},
        "metadata": {
            "resource_type": {"id": "dataset"},
            "title": crate_title,
            "publication_date": today_iso,
            "creators": [creator_entry],
            "description": crate_desc,
            "rights": [{"id": "cc0-1.0"}],
            "version": ver,
            "languages": [{"id": "ces"}],
            "subjects": [
                {"subject": "Historické matriky a sčítací operáty"},
                {"subject": "ALTO-XML"},
                {"subject": "PAGE-XML"},
                {"subject": "IIIF"},
                {"subject": "RO-Crate"},
            ],
            "related_identifiers": [
                {
                    "identifier": REPO_URL,
                    "scheme": "url",
                    "relation_type": {"id": "issupplementedby"},
                    "resource_type": {"id": "software"},
                },
                {
                    "identifier": DATA_REPO_URL,
                    "scheme": "url",
                    "relation_type": {"id": "isderivedfrom"},
                    "resource_type": {"id": "dataset"},
                },
            ],
        },
        "czarch_summary": {
            "volumes": len(meta["volumes"]),
            "consensus_entries": meta["consensus"].get("entries", 0),
            "tiers": meta["tiers"],
            "contributors": meta["contributors"],
            "files": len(file_records),
            "binary_images_included": False,
        },
    }
    safe_write_text(crate_dir / "nrp-metadata.json", json.dumps(nrp_metadata, ensure_ascii=False, indent=2) + "\n")

    zip_path: Path | None = None
    if make_zip:
        zip_path = crate_dir / "czarch-rocrate.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for top_name in ("ro-crate-metadata.json", "ro-crate-preview.html", "nrp-metadata.json"):
                zf.write(crate_dir / top_name, arcname=top_name)
            for f in file_records:
                zf.write(crate_dir / f["path"], arcname=f["path"])

    return {
        "crate_dir": str(crate_dir),
        "zip_path": str(zip_path) if zip_path else None,
        "version": ver,
        "community": community_slug,
        "volumes": len(meta["volumes"]),
        "consensus_entries": meta["consensus"].get("entries", 0),
        "files": len(file_records),
    }


def validate_rocrate(crate_dir: str | Path) -> dict[str, Any]:
    """Ověří integritu RO-Crate 1.1 balíčku, přítomnost NRP metadat, absenci skenů a soukromých cest."""
    root = Path(crate_dir)
    errors: list[str] = []
    warnings: list[str] = []
    stats = {"files_in_crate": 0, "graph_nodes": 0, "volumes": 0}

    meta_file = root / "ro-crate-metadata.json"
    preview_file = root / "ro-crate-preview.html"
    nrp_file = root / "nrp-metadata.json"

    for req in (meta_file, preview_file, nrp_file):
        if not req.exists():
            errors.append(f"Chybí povinný soubor balíčku: {req.name}")

    if not meta_file.exists():
        return {"ok": False, "errors": errors, "warnings": warnings, "stats": stats}

    try:
        meta_json = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"Neplatný JSON v ro-crate-metadata.json: {exc}")
        return {"ok": False, "errors": errors, "warnings": warnings, "stats": stats}

    if meta_json.get("@context") != ROCRATE_CONTEXT:
        errors.append(f"Neočekávaný @context: {meta_json.get('@context')} (očekáváno {ROCRATE_CONTEXT})")

    graph = meta_json.get("@graph")
    if not isinstance(graph, list):
        errors.append("ro-crate-metadata.json neobsahuje pole @graph")
        return {"ok": False, "errors": errors, "warnings": warnings, "stats": stats}

    stats["graph_nodes"] = len(graph)
    by_id = {node.get("@id"): node for node in graph if isinstance(node, dict) and node.get("@id")}

    desc = by_id.get("ro-crate-metadata.json")
    if not desc or (desc.get("conformsTo") or {}).get("@id") != ROCRATE_SPEC:
        errors.append("Chybí deskriptor ro-crate-metadata.json s conformsTo RO-Crate 1.1")

    root_ds = by_id.get("./")
    if not root_ds or root_ds.get("@type") != "Dataset":
        errors.append("Chybí kořenová entita Dataset '@id: \"./\"'")
    else:
        if (root_ds.get("license") or {}).get("@id") != CC0_URL:
            errors.append("Kořenový Dataset nemá licenci CC0-1.0")
        has_parts = root_ds.get("hasPart") or []
        stats["files_in_crate"] = len(has_parts)
        for part in has_parts:
            rel_id = part.get("@id") if isinstance(part, dict) else None
            if not rel_id or not (root / rel_id).exists():
                errors.append(f"hasPart odkazuje na chybějící soubor: {rel_id}")
        stats["volumes"] = len(root_ds.get("isBasedOn") or [])

    if not any(isinstance(n, dict) and n.get("@type") == "CreateAction" for n in graph):
        errors.append("Chybí záznam provenience CreateAction")

    if nrp_file.exists():
        try:
            nrp_json = json.loads(nrp_file.read_text(encoding="utf-8"))
            rights = (nrp_json.get("metadata") or {}).get("rights") or []
            if not any(r.get("id") == "cc0-1.0" for r in rights if isinstance(r, dict)):
                errors.append("nrp-metadata.json nemá nastavenou licenci cc0-1.0")
        except Exception as exc:
            errors.append(f"Neplatný JSON v nrp-metadata.json: {exc}")

    # Kontrola všech souborů v balíčku na zakázané binární skeny a únik lokálních cest
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if p.suffix.lower() in BINARY_SCAN_EXTS:
            errors.append(f"Zakázaný binární sken v RO-Crate: {rel}")
        elif p.suffix.lower() in (".json", ".jsonl", ".xml", ".csv", ".tsv", ".yaml", ".yml", ".html"):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if "local_preview_path" in txt or LEAKED_PATH_RE.search(txt):
                errors.append(f"Detekována lokální/privátní cesta v {rel}")

    zip_path = root / "czarch-rocrate.zip"
    if zip_path.exists():
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            for req_name in ("ro-crate-metadata.json", "ro-crate-preview.html", "nrp-metadata.json"):
                if req_name not in names:
                    errors.append(f"V archivu {zip_path.name} chybí {req_name}")
            for member in names:
                if Path(member).suffix.lower() in BINARY_SCAN_EXTS:
                    errors.append(f"Zakázaný binární sken v archivu {zip_path.name}: {member}")
    else:
        warnings.append("Balíček neobsahuje czarch-rocrate.zip (pouze rozbalená složka).")

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "stats": stats}
