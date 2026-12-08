"""Read-only adaptéry pro načítání dat z `ondrnovy/mapa-matrik` (CC0-1.0) a `pe-pan/matriky-index` (CC BY 4.0)."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..db import CzarchDB
from ..privacy import evaluate_public_eligibility
from ..util import slugify, stable_hash

_INDEX_ARCHIVE_TEXT: dict[str, str] = {
    "vca": "SOA Zámrsk",
    "zaopava": "ZAO Opava",
    "portafontium": "SOA Plzeň",
    "soapraha": "SOA Praha",
    "mza": "MZA Brno",
    "soatrebon": "SOA Třeboň",
    "ahmp": "AHMP Praha",
    "nacr": "Národní archiv",
    "zayt": "Národní archiv",
    "cuzk": "ČÚZK",
}

_MAPA_ARCHIVE_TEXT: dict[str, str] = {
    "na": "Národní archiv",
    "za-opava": "ZAO Opava",
    "soa-zamrsk": "SOA Zámrsk",
    "soa-plzen": "SOA Plzeň",
    "soa-praha": "SOA Praha",
    "soa-trebon": "SOA Třeboň",
    "soa-litomerice": "SOA Litoměřice",
    "mza-brno": "MZA Brno",
    "ahmp": "AHMP Praha",
}

_MODEL_EFFORT_RE = re.compile(
    r"\b(?=[a-z0-9.-]*[0-9-])[a-z][a-z0-9.]*(?:-[a-z0-9.]+)*/([a-z]+|[0-9]+)\b", re.I
)
_PRODUKT_RE = re.compile(r"\b(chatgpt|copilot|perplexity)\b", re.I)
_POZNAMKA_RE = re.compile(r"\bvýřez\w*", re.I)
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _extract_reader_id(cetl: str) -> str:
    """Určí nezávislého čtenáře ze sloupce `cetl` (obdoba `kdo_cetl` v `matriky-index/tools/cteni.py`)."""
    first_part = re.split(r"\bověřil", cetl or "")[0]
    t = re.sub(r"\([^)]*(?:\)|$)", " ", _MODEL_EFFORT_RE.sub(" ", first_part))
    datum = r"\d{4}(?:-\d{2}){0,2}"
    t = re.sub(rf"{datum}(?:\s*(?:až|–|—|-)\s*{datum})?", " ", t)
    t = _PRODUKT_RE.sub(" ", _POZNAMKA_RE.sub(" ", t))
    kdo = " ".join(t.replace("+", " ").replace(",", " ").replace(")", " ").split()).strip(" ;")
    return "pe-pan" if (not kdo or kdo == "pe-pan") else kdo


def _load_kniha_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    out: dict[str, Any] = {}
    for line in text.splitlines():
        m = re.match(r'^([a-zA-Z0-9_]+)\s*:\s*(.+)$', line.strip())
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        elif v.isdigit():
            out[k] = int(v)
            continue
        out[k] = v
    return out


def _parse_obec(obec: str) -> tuple[str, str]:
    s = (obec or "").strip()
    if not s:
        return "", ""
    m = re.match(r"^(.+?)\s+(?:čp\.?\s*)?(\d+[a-z]?)$", s, re.I)
    if m and not re.search(r"\d", m.group(1)):
        return m.group(1).strip(), m.group(2).strip()
    return s, ""


def _parse_osoby(osoby: str) -> list[dict[str, Any]]:
    persons: list[dict[str, Any]] = []
    for raw_part in (osoby or "").split(";"):
        part = raw_part.strip()
        if not part:
            continue
        if ":" in part:
            role, name = part.split(":", 1)
            role = role.strip()
            name = name.strip()
        else:
            role = ""
            name = part
        # Odstraň popis za čárkou („Vit Bumba, sedlák z Roušína“) a nejistotní značky z jména
        name = name.split(",", 1)[0]
        name = re.sub(r"\[[^\]]*\]|\(\?\)|\(\+\)|[†+]", " ", name)
        name = re.sub(r"\s+", " ", name).strip(" ,;.")
        if name:
            persons.append({"name": name, "role": role})
    return persons


def _parse_index_date(datum: str) -> tuple[str | None, int | None]:
    s = (datum or "").strip()
    if not s:
        return None, None
    iso = s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else None
    yrs = [int(y) for y in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", s)]
    return iso, (max(yrs) if yrs else None)


def ingest_mapa_matrik(
    db: CzarchDB,
    source_dir: str | Path,
    *,
    archives: list[str] | None = None,
    limit_volumes: int | None = None,
) -> dict[str, Any]:
    """Read-only načtení navigačních bodů `T0` z lokálního klonu `ondrnovy/mapa-matrik` (`CC0-1.0`)."""
    root = Path(source_dir)
    data_root = root / "data" if (root / "data").is_dir() else root
    if not data_root.exists():
        raise FileNotFoundError(f"Složka dat mapa-matrik neexistuje: {data_root}")

    arch_filter = {a.strip().lower() for a in archives if a and a.strip()} if archives else None
    volumes_ingested = 0
    landmarks_ingested = 0
    skipped = 0

    for jf in sorted(p for p in data_root.glob("*/*.json") if p.is_file()):
        if arch_filter and jf.parent.name.lower() not in arch_filter:
            continue
        if limit_volumes is not None and volumes_ingested >= limit_volumes:
            break
        try:
            vol = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            skipped += 1
            continue
        if not isinstance(vol, dict) or not vol.get("points"):
            skipped += 1
            continue

        arch_raw = str(vol.get("archive") or jf.parent.name).strip()
        arch_text = _MAPA_ARCHIVE_TEXT.get(arch_raw, arch_raw)
        sig = str(vol.get("signature") or vol.get("portal_id") or jf.stem).strip()
        url = str(vol.get("url") or "").strip()
        places = [str(p).strip() for p in (vol.get("places") or []) if str(p).strip()]
        if vol.get("parish") and str(vol["parish"]).strip() not in places:
            places = [str(vol["parish"]).strip(), *places]
        records = vol.get("records") if isinstance(vol.get("records"), dict) else {}
        if not records and vol.get("years"):
            kind = str(vol.get("kind") or "")
            rec_key = "S" if kind == "census" else ("G" if kind == "land_book" else ("C" if kind == "chronicle" else "J"))
            records = {rec_key: str(vol["years"])}

        vuid = db.resolve_or_register_volume(
            archiv_text=arch_text,
            svazek_text=sig,
            url=url,
            signature=sig,
            places=places,
            records=records,
            scan_count=int(vol["scans"]) if vol.get("scans") else None,
            order_type=str(vol.get("order") or ""),
            notes=[str(n) for n in (vol.get("notes") or []) if n],
            is_public_eligible=1,
        )

        default_by = str(((vol.get("sources") or [{}])[0] or {}).get("by") or "komunita")
        for pt in vol.get("points") or []:
            if not isinstance(pt, dict) or not isinstance(pt.get("scan"), int):
                continue
            pt_type = str(pt.get("type") or "").strip()
            if pt_type == "title":
                lm_type = "title_page"
            elif pt_type == "blank":
                lm_type = "blank_page"
            elif pt_type in ("iN", "iO", "iZ"):
                lm_type = "index"
            elif pt.get("house"):
                lm_type = "house_start"
            else:
                lm_type = "year_start"

            rec_type = pt_type if pt_type in ("N", "O", "Z", "iN", "iO", "iZ") else ""
            year_from = int(pt["year"]) if pt.get("year") else None
            year_to = int(pt["year_to"]) if pt.get("year_to") else year_from
            note_bits = [str(pt.get(k)).strip() for k in ("months", "topic", "note") if pt.get(k)]
            by = str(pt.get("by") or default_by).strip() or "komunita"
            db.upsert_landmark(
                volume_uid=vuid,
                scan_index=int(pt["scan"]),
                landmark_type=lm_type,
                record_type=rec_type,
                year_from=year_from,
                year_to=year_to,
                place=str(pt.get("place") or ""),
                house_number=str(pt.get("house") or ""),
                letters=str(pt.get("letters") or ""),
                page_label=str(pt.get("page") or ""),
                note="; ".join(note_bits),
                source_project="mapa-matrik",
                is_public_eligible=1,
                data_license="CC0-1.0",
                attribution=f"ondrnovy/mapa-matrik ({by}), CC0-1.0",
            )
            landmarks_ingested += 1
        volumes_ingested += 1

    return {
        "volumes": volumes_ingested,
        "landmarks": landmarks_ingested,
        "skipped": skipped,
        "license": "CC0-1.0",
    }


def ingest_matriky_index(
    db: CzarchDB,
    source_dir: str | Path,
    *,
    archives: list[str] | None = None,
    limit_books: int | None = None,
    only_disputes: bool = False,
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Read-only načtení čtení z lokálního klonu `pe-pan/matriky-index` (`CC-BY-4.0`) bez přelicencování na CC0."""
    root = Path(source_dir)
    knihy_root = root / "knihy" if (root / "knihy").is_dir() else root
    if not knihy_root.exists():
        raise FileNotFoundError(f"Složka knih matriky-index neexistuje: {knihy_root}")

    arch_filter = {a.strip().lower() for a in archives if a and a.strip()} if archives else None
    books_ingested = 0
    readings_ingested = 0
    skipped_books = 0

    for book_dir in sorted(p for p in knihy_root.glob("*/*") if p.is_dir() and p.parent.name != "testy"):
        arch_dir = book_dir.parent.name
        if arch_filter and arch_dir.lower() not in arch_filter:
            continue
        if limit_books is not None and books_ingested >= limit_books:
            break

        tsv_path = book_dir / "precteno.tsv"
        if not tsv_path.exists():
            skipped_books += 1
            continue

        with tsv_path.open("r", encoding="utf-8", newline="") as fh:
            raw_rows = list(csv.reader(fh, delimiter="\t"))
        if len(raw_rows) <= 1:
            skipped_books += 1
            continue

        header = [h.strip() for h in raw_rows[0]]
        col_idx = {name: i for i, name in enumerate(header)}
        if not {"snimek", "datum", "typ", "osoby", "cetl"}.issubset(col_idx):
            skipped_books += 1
            continue

        parsed_rows: list[tuple[int, dict[str, str], str]] = []
        grouped_readers: dict[tuple[str, str, str], set[str]] = defaultdict(set)

        for rnum, row in enumerate(raw_rows[1:], start=2):
            if not any(row) or len(row) < 8:
                continue
            rec_map = {col: (row[idx].strip() if idx < len(row) else "") for col, idx in col_idx.items()}
            if not rec_map.get("snimek") or not rec_map.get("cetl"):
                continue
            reader_id = _extract_reader_id(rec_map["cetl"])
            gkey = (rec_map["snimek"], rec_map["datum"], rec_map["typ"])
            grouped_readers[gkey].add(reader_id)
            parsed_rows.append((rnum, rec_map, reader_id))

        if only_disputes:
            dispute_keys = {k for k, readers in grouped_readers.items() if len(readers) >= 2}
            selected_rows = [
                item for item in parsed_rows if (item[1]["snimek"], item[1]["datum"], item[1]["typ"]) in dispute_keys
            ]
        else:
            selected_rows = parsed_rows

        if not selected_rows:
            continue

        meta = _load_kniha_yaml(book_dir / "kniha.yaml")
        vol_url = str(meta.get("url") or "").strip()
        nazev = str(meta.get("nazev") or f"{arch_dir}/{book_dir.name}").strip()
        farnost = str(meta.get("farnost") or "").strip()
        snimku_val = meta.get("snimku")
        scan_count = int(snimku_val) if isinstance(snimku_val, int) and snimku_val > 0 else None
        arch_text = _INDEX_ARCHIVE_TEXT.get(arch_dir.lower(), arch_dir)

        vuid = db.resolve_or_register_volume(
            archiv_text=arch_text,
            svazek_text=nazev,
            url=vol_url,
            signature=nazev,
            places=[farnost] if farnost else [],
            scan_count=scan_count,
            is_public_eligible=1,
        )

        for rnum, row_d, reader_id in selected_rows:
            snimek_raw = row_d["snimek"]
            scan_index: int | None = None
            scan_label = ""
            scan_uuid = ""
            if re.fullmatch(r"\d+", snimek_raw):
                scan_index = int(snimek_raw)
            elif m_side := re.fullmatch(r"(\d+)[LRlr]", snimek_raw):
                scan_index = int(m_side.group(1))
                scan_label = snimek_raw
            else:
                scan_label = snimek_raw
                if _UUID_RE.match(snimek_raw):
                    scan_uuid = snimek_raw

            permalink = row_d.get("odkaz") or vol_url
            scan_uid = db.upsert_scan(
                volume_uid=vuid,
                scan_index=scan_index,
                scan_label=scan_label,
                scan_uuid=scan_uuid,
                permalink=permalink,
            )

            datum_raw = row_d["datum"]
            event_date_iso, event_year = _parse_index_date(datum_raw)
            typ_raw = (row_d.get("typ") or "J").strip().upper()[:1] or "J"
            settlement, house_number = _parse_obec(row_d.get("obec") or "")
            osoby_raw = row_d.get("osoby") or ""
            ostatni_raw = row_d.get("ostatni") or ""
            persons = _parse_osoby(osoby_raw)
            cetl_raw = row_d["cetl"]
            m_model = _MODEL_EFFORT_RE.search(cetl_raw)
            model_id = m_model.group(0) if m_model else ""

            jistota = (row_d.get("jistota") or "").strip().lower()
            if jistota.startswith("vysok"):
                q_score = 0.78
            elif jistota.startswith("střed"):
                q_score = 0.65
            else:
                q_score = 0.42

            priv = evaluate_public_eligibility(
                typ_raw,
                event_year,
                url=permalink or vol_url,
                source_status="doc",
                archiv_text=arch_text,
                svazek_text=nazev,
                reference_year=reference_year,
            )
            src_proj = f"matriky-index:{slugify(reader_id)}"
            src_key = f"{arch_dir}/{book_dir.name}:{rnum}:{stable_hash(snimek_raw, datum_raw, typ_raw, cetl_raw, length=8)}"
            orig_text = f"{osoby_raw} | {ostatni_raw}".strip(" |")
            title_loc = f"{settlement} {house_number}".strip()
            title = f"{typ_raw} {datum_raw} – {title_loc}".strip(" –")

            db.upsert_reading(
                {
                    "volume_uid": vuid,
                    "scan_uid": scan_uid,
                    "scan_index": scan_index,
                    "source_project": src_proj,
                    "source_adapter": "matriky_index",
                    "source_record_key": src_key,
                    "model_id": model_id,
                    "read_method": "matriky_index_import",
                    "record_type": typ_raw,
                    "event_date_raw": datum_raw,
                    "event_date_iso": event_date_iso,
                    "event_year": event_year,
                    "settlement": settlement,
                    "house_number": house_number,
                    "title": title,
                    "orig_text": orig_text,
                    "cs_text": ostatni_raw,
                    "summary_text": ostatni_raw,
                    "structured": {"persons": persons, "house_numbers": [house_number] if house_number else []},
                    "source_status": "doc",
                    "q_score": q_score,
                    "tier": "T1",
                    "permalink": permalink,
                    "is_public_eligible": 1 if priv.eligible else 0,
                    "privacy_reason": priv.reason,
                    "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
                    "data_license": "CC-BY-4.0",
                    "attribution": f"matriky-index ({cetl_raw}), Petr Panuška, https://github.com/pe-pan/matriky-index, CC BY 4.0",
                }
            )
            readings_ingested += 1
        books_ingested += 1

    return {
        "books": books_ingested,
        "readings": readings_ingested,
        "skipped_books": skipped_books,
        "only_disputes": only_disputes,
        "license": "CC-BY-4.0",
    }
