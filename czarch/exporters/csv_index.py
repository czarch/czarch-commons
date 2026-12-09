"""Export CSV rejstříků (SOA Třeboň / matriky.online) a upstream výstupů (mapa-matrik, matriky-index)."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any

from ..citations import format_archival_citation
from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from ..quality import TIER_ORDER
from ..uri import PORTAL_BY_ARCHIVE, SDILENI_INDEX_ARCHIVE, SDILENI_MAPA_ARCHIVE
from ..util import safe_write_text


def export_archive_csv(
    db: CzarchDB,
    out_dir: str | Path,
    min_tier: str = "T1",
    *,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje čisté CSV rejstříky pro matriky a domovní/sčítací operáty (`is_public_eligible = 1`)."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    base = Path(out_dir)
    base.mkdir(parents=True, exist_ok=True)
    min_rank = TIER_ORDER.get(min_tier, 1)

    rows = [
        dict(r)
        for r in db.conn.execute(
            """SELECT c.*, v.archive_code, v.signature, v.title AS vol_title,
                      v.archive_branch, v.fund_name, v.fund_abbr, v.nad_number,
                      v.inv_no, v.ref_no, v.box_no, v.book_signature, v.places_json
               FROM consensus_entries c
               JOIN volumes v ON c.volume_uid = v.volume_uid
               WHERE c.is_public_eligible = 1
               ORDER BY v.archive_code, c.settlement, COALESCE(c.event_year, 9999), COALESCE(c.scan_index, 999999)"""
        ).fetchall()
        if TIER_ORDER.get(r["final_tier"], 1) >= min_rank and (r["archive_code"] or "local") not in excl
    ]

    headers = [
        "entry_uid",
        "canonical_scan_uri",
        "archive_code",
        "volume_signature",
        "archival_citation",
        "scan_index",
        "record_type",
        "event_date_iso",
        "event_year",
        "settlement",
        "house_number",
        "persons",
        "summary",
        "tier",
        "q_score",
        "has_dispute",
        "permalink",
    ]

    matriky_rows: list[list[Any]] = []
    domy_rows: list[list[Any]] = []

    for r in rows:
        persons = json.loads(r["persons_json"] or "[]")
        persons_str = "; ".join(
            f"{p.get('name', '')}" + (f" (* {p['birth_date']})" if p.get("birth_date") else "")
            for p in persons
        )
        vol_dict = {
            "volume_uid": r["volume_uid"],
            "archive_code": r["archive_code"],
            "signature": r["signature"],
            "title": r["vol_title"],
            "archive_branch": r["archive_branch"],
            "fund_name": r["fund_name"],
            "fund_abbr": r["fund_abbr"],
            "nad_number": r["nad_number"],
            "inv_no": r["inv_no"],
            "ref_no": r["ref_no"],
            "box_no": r["box_no"],
            "book_signature": r["book_signature"],
            "places_json": r["places_json"],
        }
        row_vals = [
            r["entry_uid"],
            r["scan_uid"],
            r["archive_code"],
            r["signature"] or r["vol_title"],
            format_archival_citation(vol_dict, scan_index=r["scan_index"]),
            r["scan_index"] if r["scan_index"] is not None else "",
            r["record_type"],
            r["event_date_iso"] or "",
            r["event_year"] or "",
            r["settlement"],
            r["house_number"],
            persons_str,
            (r["merged_summary"] or r["merged_cs"] or "")[:500],
            r["final_tier"],
            f"{float(r['final_q_score']):.3f}",
            int(r["has_dispute"]),
            r["permalink"],
        ]
        if r["record_type"] in ("N", "O", "Z", "I"):
            matriky_rows.append(row_vals)
        else:
            domy_rows.append(row_vals)

    def _write_csv(path: Path, data_rows: list[list[Any]]) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        writer.writerows(data_rows)
        safe_write_text(path, buf.getvalue())

    _write_csv(base / "rejstrik_matriky.csv", matriky_rows)
    _write_csv(base / "rejstrik_domy_scitani.csv", domy_rows)
    return {"matriky_rows": len(matriky_rows), "domy_scitani_rows": len(domy_rows)}


def _safe_fs_name(raw: str) -> str:
    """Nahradí znaky zakázané v názvech souborů na Windows (zejména dvojtečky u Vademecum ID)."""
    return re.sub(r'[<>:"/\\|?*]+', "_", raw or "neznamy").strip("_.") or "neznamy"


def export_upstream_sdileni(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    excluded_archives: set[str] | None = None,
) -> dict[str, int]:
    """Vygeneruje výstupní balíčky kompatibilní s `ondrnovy/mapa-matrik` a `pe-pan/matriky-index`."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    base = Path(out_dir)
    mapa_dir = base / "mapa-matrik" / "data"
    index_dir = base / "matriky-index" / "knihy"
    index_ext_dir = base / "matriky-index-extended" / "knihy"
    mapa_dir.mkdir(parents=True, exist_ok=True)
    index_dir.mkdir(parents=True, exist_ok=True)
    index_ext_dir.mkdir(parents=True, exist_ok=True)

    cur = db.conn.cursor()
    vols = [
        dict(v)
        for v in cur.execute("SELECT * FROM volumes WHERE is_public_eligible = 1 ORDER BY archive_code, volume_uid").fetchall()
        if (v["archive_code"] or "local") not in excl
    ]

    mapa_files = 0
    index_books = 0
    index_rows_total = 0

    for vol in vols:
        arch = vol["archive_code"]
        pid = vol["portal_id"] or vol["volume_uid"].split(":")[-1]
        if arch in SDILENI_MAPA_ARCHIVE and vol.get("url"):
            landmarks = [
                dict(l)
                for l in cur.execute(
                    """SELECT * FROM landmarks
                       WHERE volume_uid = ? AND is_public_eligible = 1
                       AND scan_index IS NOT NULL AND landmark_type != 'negative_search'
                       ORDER BY scan_index""",
                    (vol["volume_uid"],),
                ).fetchall()
            ]
            points = []
            for l in landmarks:
                pt: dict[str, Any] = {"scan": int(l["scan_index"])}
                if l.get("record_type"):
                    pt["type"] = l["record_type"]
                if l.get("year_from"):
                    pt["year"] = int(l["year_from"])
                if l.get("year_to") and l["year_to"] != l.get("year_from"):
                    pt["year_to"] = int(l["year_to"])
                if l.get("place"):
                    pt["place"] = l["place"]
                if l.get("letters"):
                    pt["letters"] = l["letters"]
                if l.get("note"):
                    pt["note"] = l["note"]
                pt["by"] = "czarch"
                points.append(pt)

            if points:
                mapa_payload = {
                    "schema": 1,
                    "archive": SDILENI_MAPA_ARCHIVE[arch],
                    "portal": PORTAL_BY_ARCHIVE.get(arch, vol.get("portal") or arch),
                    "portal_id": pid,
                    "url": vol["url"],
                    "signature": vol["signature"] or vol["title"],
                    "places": json.loads(vol["places_json"] or "[]"),
                    "records": json.loads(vol["records_json"] or "{}"),
                    "points": points,
                }
                safe_write_text(
                    mapa_dir / SDILENI_MAPA_ARCHIVE[arch] / f"{_safe_fs_name(pid)}.json",
                    json.dumps(mapa_payload, ensure_ascii=False, indent=1) + "\n",
                )
                mapa_files += 1

        # Matriky-index export (`N` >= 100, `O` >= 75, `Z` >= 75, má URL portálu)
        entries = [
            dict(e)
            for e in cur.execute(
                """SELECT * FROM consensus_entries
                   WHERE volume_uid = ? AND matriky_index_eligible = 1 AND scan_index IS NOT NULL
                   ORDER BY scan_index, entry_uid""",
                (vol["volume_uid"],),
            ).fetchall()
        ]
        if not entries:
            continue

        idx_arch = SDILENI_INDEX_ARCHIVE.get(arch)
        target_root = index_dir / idx_arch if idx_arch else index_ext_dir / arch
        kniha_id = pid[:8].lower() if arch == "ahmp" else pid
        book_dir = target_root / _safe_fs_name(kniha_id)
        book_dir.mkdir(parents=True, exist_ok=True)

        nazev = (vol["signature"] or vol["title"] or kniha_id).replace('"', "'")
        kniha_yaml = (
            f'archiv: "{idx_arch or arch}"\n'
            f'kniha: "{kniha_id}"\n'
            f'nazev: "{nazev}"\n'
            f'url: "{vol["url"]}"\n'
            f'obsah: "Exportováno z czarch (konsenzus T1–T4 s kontrolou lhůt)"\n'
        )
        safe_write_text(book_dir / "kniha.yaml", kniha_yaml)

        tsv_lines = ["\t".join(["snimek", "datum", "typ", "obec", "osoby", "ostatni", "jistota", "cetl", "odkaz"])]
        for e in entries:
            persons = json.loads(e["persons_json"] or "[]")
            osoby_str = "; ".join(p.get("name", "") for p in persons if p.get("name"))
            jistota = "vysoká" if e["final_tier"] in ("T2", "T3", "T4") else ("střední" if float(e["final_q_score"]) >= 0.6 else "nízká")
            cetl = f"czarch {e['final_tier']} (Q={e['final_q_score']:.2f})"
            vals = [
                str(e["scan_index"]),
                e["event_date_iso"] or str(e["event_year"] or ""),
                e["record_type"],
                e["settlement"] + (f" čp. {e['house_number']}" if e["house_number"] else ""),
                osoby_str,
                (e["merged_summary"] or e["merged_cs"] or "")[:240],
                jistota,
                cetl,
                e["permalink"] or vol["url"],
            ]
            tsv_lines.append("\t".join(re.sub(r"[\t\r\n]+", " ", v) for v in vals))
            index_rows_total += 1
        safe_write_text(book_dir / "precteno.tsv", "\n".join(tsv_lines) + "\n")
        index_books += 1

    return {"mapa_files": mapa_files, "index_books": index_books, "index_rows": index_rows_total}
