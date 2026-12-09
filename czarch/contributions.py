"""Otevřená datová vrstva `czarch-data` (`<archiv>/<typ>/<lokace>/<svazek>__<hash>.jsonl`), CI validace a bezpečný import."""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from .citations import CITATION_FIELDS, format_archival_citation
from .commons import _public_contributor
from .db import CzarchDB
from .privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES, evaluate_public_eligibility, sanitize_public_text
from .quality import recompute_consensus
from .uri import ARCHIVE_LABELS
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
VALID_SOURCE_TYPES: tuple[str, ...] = ("matriky", "scitani", "gruntovni", "katastr", "kroniky", "ostatni")
KNOWN_ARCHIVE_CODES: set[str] = set(ARCHIVE_LABELS.keys()) - DEFAULT_EXCLUDED_EXPORT_ARCHIVES
IGNORED_ROOT_DIRS: set[str] = {".git", ".github", ".czarch_tool", ".pytest_cache", "__pycache__"}
IGNORED_ROOT_FILES: set[str] = {
    "readme.md",
    "license",
    "license.md",
    "contributing.md",
    ".gitignore",
    ".gitattributes",
    ".gitkeep",
}

_LOCATIVE_TO_NOMINATIVE: dict[str, str] = {
    "bucovicich": "bucovice",
    "bratrusine": "bratrusin",
    "konici": "konice",
    "lesonovicich": "lesonovice",
    "dolni-vsi": "dolni-ves",
    "dlouhomilove": "dlouhomilov",
    "benkove": "benkov",
    "medelskem": "medelske",
    "spalove": "spalov",
    "kolsove": "kolsov",
    "lestine": "lestina",
    "brnicku": "brnicko",
    "bludove": "bludov",
    "bustehrade": "bustehrad",
    "neurazech": "neurazy",
    "polance": "polanka",
    "stipoklasech": "stipoklasy",
    "myti": "myt",
    "srbech": "srby",
    "zhuri": "zhur",
    "pohori": "pohori",
    "vrceni": "vrcen",
    "myslive": "mysliv",
    "nepomuku": "nepomuk",
    "blovicich": "blovice",
    "ceskych-petrovicich": "ceske-petrovice",
    "lomigsdorf": "dlouhomilov",
    "bencka": "benkov",
    "benke": "benkov",
    "bohmisch-petersdorf": "ceske-petrovice",
    "bernhau": "barnov",
    "bodenstadt": "potstat",
    "klein-glockersdorf": "klokocuvek",
    "waltersdorf": "valterovice",
    "frystak-vsi": "frystak",
}


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_ignored_path(rel: Path) -> bool:
    if any(part in IGNORED_ROOT_DIRS for part in rel.parts):
        return True
    if len(rel.parts) == 1 and rel.name.lower() in IGNORED_ROOT_FILES:
        return True
    return False


def anonymize_source_id(
    raw_project: str,
    alias_map: dict[str, str] | None = None,
) -> str:
    """Převede zdrojový projekt na anonymní deterministický token `src-<8hex>` (bez názvu rodokmenu, zachovává T2 konsenzus)."""
    pub = _public_contributor(raw_project or "komunita", alias_map).strip() or "komunita"
    if re.fullmatch(r"src-[0-9a-f]{8}", pub):
        return pub
    digest = hashlib.sha256(f"czarch-source:{normalize_ascii(pub)}".encode("utf-8")).hexdigest()[:8]
    return f"src-{digest}"


def _canon_location_slug(raw: str) -> str:
    s = slugify(raw or "")
    s = re.sub(
        r"^(?:farnost|fara|farni-urad|obec|mesto|osada|k-u|ou|okresni-urad|soudni-okres|politicky-okres|civilni-matrika-ou|civilni-matrika)-",
        "",
        s,
    )
    s = re.sub(r"-(?:fara|farnost|cp-\d+.*|vsi)$", "", s)
    s = _LOCATIVE_TO_NOMINATIVE.get(s, s)
    return s[:48].strip("-")


def infer_volume_type(
    vol: dict[str, Any],
    reading_types: list[str] | None = None,
    landmark_types: list[str] | None = None,
) -> str:
    """Určí kanonický typ archiválie pro adresář `<typ>` (`matriky`, `scitani`, `gruntovni`, `katastr`, `kroniky`, `ostatni`)."""
    sig = normalize_ascii(vol.get("signature") or "")
    title = normalize_ascii(vol.get("title") or "")
    both = f"{sig} {title}"
    vuid = str(vol.get("volume_uid") or "")
    arch = vuid.split(":")[1] if vuid.startswith("czarch:") and len(vuid.split(":")) >= 3 else (vol.get("archive_code") or "")
    raw_recs = vol.get("records_json")
    recs = json.loads(raw_recs or "{}") if isinstance(raw_recs, str) else (vol.get("records") or {})

    if arch == "cuzk" or any(
        k in both
        for k in (
            "cisarsky otisk",
            "stabilni katastr",
            "indikacni skic",
            "lanove rejstriky",
            "rektifikacni akta",
            "fond d 1",
            "fond d 2",
        )
    ):
        return "katastr"
    if any(k in both for k in ("zemske desky", "stavovske rukopisy", "fond a 3", "ako sign")):
        return "ostatni"
    if any(
        k in both
        for k in (
            "gruntovni",
            "grundt und waisen",
            "pozemkova kniha",
            "kniha pozemkova",
            "hlavni kniha pozemkova",
            "urbar",
        )
    ):
        if not re.search(r"\b(?:matrika|sbirka matrik|sign\.?\s*(?:za|zu|od|su|hr|bu|fr|cv)\s+[ivx]+)", sig):
            return "gruntovni"
    if "pisemnosti panstvi" in both or ("velkostatek" in both and "grunt" not in both and "urbar" not in both):
        return "ostatni"
    if "census" in vuid or any(k in sig for k in ("scitani", "scitaci")):
        return "scitani"
    if re.search(
        r"\b(?:sbirka matrik|civilni matrika|matrika|farni urad|farnost|sign\.?\s*(?:za|zu|od|su|hr|bu|fr|cv)\s+[ivx]+)\b",
        both,
    ):
        return "matriky"
    if re.search(r"(?:^|:\s*)(?:[nozi](?:(?:\s*[,/]\s*|\s+)(?:[nozi]|i-[noz]))*)\s+[a-z]", both):
        return "matriky"
    if any(k in title for k in ("scitani", "scitaci")) and not any(k in recs for k in ("N", "O", "Z")):
        return "scitani"
    if any(k in recs for k in ("N", "O", "Z", "I")):
        return "matriky"

    all_t = Counter([*(reading_types or []), *(landmark_types or [])])
    if all_t:
        top = all_t.most_common(1)[0][0]
        if top in ("N", "O", "Z", "I"):
            return "matriky"
        if top == "S":
            return "scitani"
        if top == "G":
            return "gruntovni"
        if top in ("K", "M"):
            return "katastr"
        if top == "C":
            return "kroniky"
    if any(k in both for k in ("fara ", "farni ", "krest", "oddan", "zemrel", "kniha ", "kn. ")):
        return "matriky"
    return "ostatni"


def infer_volume_location(
    vol: dict[str, Any],
    reading_settlements: list[str] | None = None,
    landmark_places: list[str] | None = None,
) -> str:
    """Určí normalizovaný slug lokace (obce / farnosti / katastru) pro adresář `<lokace>`."""
    vuid = str(vol.get("volume_uid") or "")
    parts = vuid.split(":", 2)
    arch = parts[1] if vuid.startswith("czarch:") and len(parts) >= 3 else (vol.get("archive_code") or "")
    pid = parts[2] if vuid.startswith("czarch:") and len(parts) >= 3 else ""
    sig = str(vol.get("signature") or "")
    title = str(vol.get("title") or "")
    comb = f"{sig} ; {title}"
    up = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"
    lo = "A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž"

    # 1) SOA Plzeň (Porta fontium) má obec/farnost přímo v portal_id
    if arch == "soa-plzen":
        if m := re.match(r"^census-soap-[a-z]+-\d{4}-([a-z0-9-]+)$", pid):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.match(r"^([a-z][a-z-]+?)-\d+$", pid):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(r"s[čc][ií]t[aá]n[ií](?:\s+lidu)?\s+\d{4}[,\s]+([^\(,;]+)", comb, re.I):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc

    # 2) SOA Praha (eBadatelna): "Buštěhrad 17, O ..."
    if arch == "soa-praha":
        if m := re.match(rf"^([{up}][^\d,;]+?)\s+\d+", sig.strip() or title.strip()):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc

    # 3) Explicitní vzory obce / farnosti / k.ú. / sčítání / matrik v signatuře a názvu
    for txt in (sig, title):
        if m := re.search(rf"\bobec\s+([{up}][{lo}\s-]+?)(?=[,:\(\d;.]|$)", txt):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(rf"\bk\.?\s*[uú]\.?\s+([{up}][{lo}\s-]+?)(?=[,:\(\d;.]|$)", txt):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(rf"\bpro\s+ves\s+([{up}][{lo}\s-]+?)(?=[,:\(\d;.]|$)", txt):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(r"\bdess\s+Dorffs\s+([A-Za-z]+)", txt, re.I):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(rf"(?:Farn[ií]\s+[uú][rř]ad|Civiln[ií]\s+matrika\s+O[UÚ])\s+([^,:\(\d;]+)", txt, re.I):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(rf"\b(?:farnost[i]?|far[ay])\s+([{up}][{lo}\s-]+?)(?=[,:\(\d;]|$)", txt):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc
        if m := re.search(
            rf"\bS[čc][ií]t[aá]n[ií](?:\s+lidu)?\s+\d{{4}}[,:\s]+(?:Okresn[ií]\s+[uú][rř]ad\s+[^,]+,\s*)?([{up}][{lo}\s-]+?)(?=\s*(?:[,:\(\d;]|čp\.|–|-|$))",
            txt,
        ):
            loc = _canon_location_slug(m.group(1))
            if loc and loc not in ("politicky-okres", "soudni-okres", "okresni-urad"):
                return loc
        if m := re.search(
            rf"(?:^|:\s*)(?:(?:[NOZI]|I-[NOZ])(?:\s*[,/]\s*(?:[NOZI]|I-[NOZ]))*)\s+([{up}][{lo}\s]+?)(?=\s+(?:a\s+obce|vsi\b)|\s*[,:\(\d;–-]|$)",
            txt.strip(),
        ):
            loc = _canon_location_slug(m.group(1))
            if loc and loc not in ("a-obce-farnosti", "obce-farnosti"):
                return loc
        if m := re.search(rf"\bMatrika\s+(?:narozen[yý]ch|oddan[yý]ch|zem[rř]el[yý]ch)\s+([{up}][{lo}]+)", txt):
            loc = _canon_location_slug(m.group(1))
            if loc:
                return loc

    # 4) Syntetický klíč sčítání / gruntovnice
    if m := re.match(r"^census-\d{4}-([a-z0-9-]+)$", pid):
        loc = _canon_location_slug(m.group(1))
        if loc:
            return loc
    if m := re.match(r"^grunt-([a-z0-9-]+)-\d{4}", pid):
        loc = _canon_location_slug(m.group(1))
        if loc:
            return loc

    # 5) Nejčastější lokalita v záznamech / orientačních bodech
    for lst in (reading_settlements or [], landmark_places or []):
        if lst:
            loc = _canon_location_slug(lst[0])
            if loc:
                return loc

    # 6) Čistý název obce v places_json
    raw_places = vol.get("places_json")
    places = json.loads(raw_places or "[]") if isinstance(raw_places, str) else (vol.get("places") or [])
    for p in places:
        if not re.search(r"\d|sn\.|pag\.|fol\.|odd[ií]l|chronolog", str(p), re.I) and len(str(p)) < 35:
            loc = _canon_location_slug(str(p))
            if loc:
                return loc

    # 7) Název za uvedením archivu ("ZA Opava, Borová (Malenovice)")
    for txt in (sig, title):
        if m := re.search(
            rf"(?:ZA\s+Opava|MZA\s+Brno(?:\s*\([^)]+\))?)[,:\s]+(?:O[UÚ]\s+)?([{up}][{lo}\s]+?)(?=[,:\(\d;]|$)",
            txt,
        ):
            loc = _canon_location_slug(m.group(1))
            if loc and loc not in ("sbirka-matrik", "fond-velkostatek-zabreh"):
                return loc

    return "ostatni"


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


def _collect_volume_records(
    db: CzarchDB,
    vol: dict[str, Any],
    *,
    locked_entries: set[str],
    alias_map: dict[str, str] | None,
    source_projects: set[str] | None,
    reference_year: int | None,
    contributor_slug: str | None,
    anonymize_sources: bool,
    schema_version: int,
    exclude_upstream_mirrors: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int, dict[str, Any]]:
    cur = db.conn.cursor()
    vuid = vol["volume_uid"]
    uid_arch = vuid.split(":")[1] if vuid.startswith("czarch:") and len(vuid.split(":")) >= 3 else ""
    arch = uid_arch or vol["archive_code"] or "local"

    def _fmt_source(raw: str) -> str:
        if anonymize_sources:
            return anonymize_source_id(raw, alias_map)
        return _public_contributor(raw or contributor_slug or "komunita", alias_map)

    skipped_privacy = 0
    landmarks_out: list[dict[str, Any]] = []
    landmark_types: list[str] = []
    landmark_places: list[str] = []
    for r in cur.execute(
        """SELECT * FROM landmarks
           WHERE volume_uid = ? AND is_public_eligible = 1
             AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
           ORDER BY COALESCE(scan_index, 999999), landmark_id""",
        (vuid,),
    ).fetchall():
        if exclude_upstream_mirrors and (
            (r["source_project"] or "") == "mapa-matrik"
            or str(r["source_project"] or "").startswith("mapa-matrik:")
        ):
            continue
        if not _matches_project_filter(r["source_project"] or "", source_projects, alias_map):
            continue
        if r["record_type"]:
            landmark_types.append(r["record_type"])
        if r["place"]:
            landmark_places.append(r["place"])
        rec: dict[str, Any] = {
            "schema": schema_version,
            "license": "CC0-1.0",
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
            "source_project": _fmt_source(r["source_project"] or ""),
            "tier": "T0",
        }
        if contributor_slug:
            rec["contributor"] = contributor_slug
        landmarks_out.append(rec)

    readings_out: list[dict[str, Any]] = []
    exported_entry_uids: set[str] = set()
    reading_types: list[str] = []
    reading_setts: list[str] = []
    for r in cur.execute(
        """SELECT * FROM readings
           WHERE volume_uid = ? AND is_public_eligible = 1
             AND COALESCE(data_license, 'CC0-1.0') = 'CC0-1.0'
           ORDER BY COALESCE(scan_index, 999999), entry_uid, reading_id""",
        (vuid,),
    ).fetchall():
        if exclude_upstream_mirrors and (r["source_adapter"] or "") in ("mapa_matrik", "matriky_index"):
            continue
        if r["entry_uid"] in locked_entries:
            skipped_privacy += 1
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
            skipped_privacy += 1
            continue
        exported_entry_uids.add(r["entry_uid"])
        if r["record_type"]:
            reading_types.append(r["record_type"])
        if r["settlement"]:
            reading_setts.append(r["settlement"])
        rec = {
            "schema": schema_version,
            "license": "CC0-1.0",
            "kind": "reading",
            "reading_id": r["reading_id"],
            "entry_uid": r["entry_uid"],
            "volume_uid": vuid,
            "scan_uid": r["scan_uid"],
            "scan_index": r["scan_index"],
            "source_project": _fmt_source(r["source_project"] or ""),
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
        if contributor_slug:
            rec["contributor"] = contributor_slug
        readings_out.append(rec)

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
        vrec: dict[str, Any] = {
            "schema": schema_version,
            "license": "CC0-1.0",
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
        if contributor_slug:
            vrec["contributor"] = contributor_slug
        verifs_out.append(vrec)

    top_r_setts = [k for k, _ in Counter(reading_setts).most_common()]
    top_l_places = [k for k, _ in Counter(landmark_places).most_common()]
    location_slug = infer_volume_location(vol, top_r_setts, top_l_places)
    source_type = infer_volume_type(vol, reading_types, landmark_types)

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
    vol_record: dict[str, Any] = {
        "schema": schema_version,
        "license": "CC0-1.0",
        "kind": "volume",
        "volume_uid": vuid,
        "archive_code": arch,
        "location": location_slug,
        "source_type": source_type,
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
        "scans": scans,
    }
    if contributor_slug:
        vol_record["contributor"] = contributor_slug

    taxonomy = {"archive_code": slugify(arch), "location": location_slug, "source_type": source_type}
    return vol_record, landmarks_out, readings_out, verifs_out, skipped_privacy, taxonomy


def _retry_unlink_or_rmdir(fn: Any, retries: int = 8, delay: float = 0.15) -> bool:
    """Spustí smazání souboru/složky s opakováním při přechodném zámku Dropboxu na Windows."""
    for attempt in range(retries):
        try:
            fn()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 >= retries:
                return False
            time.sleep(delay * (attempt + 1))
    return False


def export_archive_tree(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    alias_map: dict[str, str] | None = None,
    excluded_archives: set[str] | None = None,
    excluded_types: set[str] | None = None,
    source_projects: set[str] | None = None,
    reference_year: int | None = None,
    clean: bool = True,
    anonymize_sources: bool = True,
) -> dict[str, Any]:
    """Vyexportuje veřejná data přímo do stromu `<archiv>/<typ>/<lokace>/<svazek>__<hash>.jsonl` (bez jmen rodokmenů)."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    excl_types = {str(t).strip().lower() for t in (excluded_types or ()) if str(t).strip()}
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)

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
    archives_meta: dict[str, dict[str, Any]] = {}
    locations_seen: set[tuple[str, str]] = set()
    types_seen: Counter[str] = Counter()
    written_files: set[Path] = set()
    counts = {
        "volumes": 0,
        "landmarks": 0,
        "readings": 0,
        "verifications": 0,
        "skipped_privacy": 0,
        "skipped_excluded_types": 0,
    }

    for vol in vols:
        vol_record, landmarks_out, readings_out, verifs_out, skipped_priv, tax = _collect_volume_records(
            db,
            vol,
            locked_entries=locked_entries,
            alias_map=alias_map,
            source_projects=source_projects,
            reference_year=reference_year,
            contributor_slug=None,
            anonymize_sources=anonymize_sources,
            schema_version=2,
        )
        counts["skipped_privacy"] += skipped_priv
        if not (landmarks_out or readings_out or verifs_out):
            continue

        vuid = vol["volume_uid"]
        arch_slug = tax["archive_code"]
        loc_slug = tax["location"]
        src_type = tax["source_type"]
        if src_type in excl_types:
            counts["skipped_excluded_types"] += 1
            continue
        records_for_file = [vol_record, *landmarks_out, *readings_out, *verifs_out]
        vol_slug = slugify(vol["signature"] or vol["portal_id"] or vuid.split(":")[-1])[:48]
        v_hash = hashlib.sha256(vuid.encode("utf-8")).hexdigest()[:8]
        fname = f"{vol_slug}__{v_hash}.jsonl"
        rel_path = f"{arch_slug}/{src_type}/{loc_slug}/{fname}"
        target = root / arch_slug / src_type / loc_slug / fname
        safe_write_text(
            target,
            "\n".join(json.dumps(item, ensure_ascii=False) for item in records_for_file) + "\n",
        )
        written_files.add(target.resolve())
        files_meta.append(
            {
                "path": rel_path,
                "archive_code": arch_slug,
                "location": loc_slug,
                "source_type": src_type,
                "sha256": _sha256_file(target),
                "records": len(records_for_file),
                "volume_uid": vuid,
            }
        )
        locations_seen.add((arch_slug, loc_slug))
        types_seen[src_type] += 1

        arch_bucket = archives_meta.setdefault(
            arch_slug,
            {"volumes": 0, "landmarks": 0, "readings": 0, "verifications": 0, "types": {}},
        )
        arch_bucket["volumes"] += 1
        arch_bucket["landmarks"] += len(landmarks_out)
        arch_bucket["readings"] += len(readings_out)
        arch_bucket["verifications"] += len(verifs_out)
        arch_bucket["types"][src_type] = arch_bucket["types"].get(src_type, 0) + 1

        counts["volumes"] += 1
        counts["landmarks"] += len(landmarks_out)
        counts["readings"] += len(readings_out)
        counts["verifications"] += len(verifs_out)

    if clean:
        for arch_dir_name in KNOWN_ARCHIVE_CODES:
            adir = root / arch_dir_name
            if not adir.exists():
                continue
            for old_jf in list(adir.rglob("*.jsonl")):
                if old_jf.resolve() not in written_files:
                    _retry_unlink_or_rmdir(old_jf.unlink)
            for sub_dir in sorted(
                (p for p in [adir, *adir.rglob("*")] if p.is_dir()),
                key=lambda x: len(x.parts),
                reverse=True,
            ):
                try:
                    if not any(sub_dir.iterdir()):
                        _retry_unlink_or_rmdir(sub_dir.rmdir)
                except OSError:
                    pass

    files_meta.sort(key=lambda x: x["path"])
    for a_val in archives_meta.values():
        a_val["types"] = dict(sorted(a_val["types"].items()))

    manifest: dict[str, Any] = {
        "schema": 2,
        "layout": "archive-type-location",
        "license": "CC0-1.0",
        "generated_at": _utcnow(),
        "counts": {
            **counts,
            "locations": len(locations_seen),
            "types": dict(sorted(types_seen.items())),
        },
        "archives": dict(sorted(archives_meta.items())),
        "files": files_meta,
    }
    if excl_types:
        manifest["excluded_types"] = sorted(excl_types)
    safe_write_text(root / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    out_summary: dict[str, Any] = {
        "layout": "archive-type-location",
        "output_dir": str(root),
        "files": len(files_meta),
        "locations": len(locations_seen),
        "types": dict(sorted(types_seen.items())),
        "archives": dict(sorted(archives_meta.items())),
        **counts,
    }
    if excl_types:
        out_summary["excluded_types"] = sorted(excl_types)
    return out_summary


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
    """Vyexportuje balíček jednoho přispěvatele (`<přispěvatel>/<archiv>/<svazek>__<hash>.jsonl`, zpětně kompatibilní)."""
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
        vol_record, landmarks_out, readings_out, verifs_out, skipped_priv, tax = _collect_volume_records(
            db,
            vol,
            locked_entries=locked_entries,
            alias_map=alias_map,
            source_projects=source_projects,
            reference_year=reference_year,
            contributor_slug=contrib_slug,
            anonymize_sources=False,
            schema_version=1,
        )
        counts["skipped_privacy"] += skipped_priv
        if not (landmarks_out or readings_out or verifs_out):
            continue

        vuid = vol["volume_uid"]
        arch_slug = tax["archive_code"]
        records_for_file = [vol_record, *landmarks_out, *readings_out, *verifs_out]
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


def _validate_manifest_file(
    manifest_path: Path,
    base_dir: Path,
    rel_display: Path,
    errors: list[str],
) -> None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"Neplatný JSON manifest {rel_display}: {exc}")
        return
    if manifest.get("license") != "CC0-1.0":
        errors.append(f"Manifest {rel_display} nemá licenci CC0-1.0")
    base_resolved = base_dir.resolve()
    for fitem in manifest.get("files") or []:
        rel_item = str(fitem.get("path") or "")
        item_path = Path(rel_item)
        if not rel_item or item_path.is_absolute() or ".." in item_path.parts:
            errors.append(f"Manifest {rel_display} obsahuje neplatnou cestu {rel_item!r}")
            continue
        fpath = (base_dir / item_path).resolve()
        try:
            fpath.relative_to(base_resolved)
        except ValueError:
            errors.append(f"Manifest {rel_display} odkazuje mimo povolený kořen: {rel_item}")
            continue
        if not fpath.exists():
            errors.append(f"Manifest {rel_display} odkazuje na chybějící soubor {rel_item}")
        elif fitem.get("sha256") and _sha256_file(fpath) != fitem["sha256"]:
            errors.append(f"Nesouhlasí SHA-256 pro {rel_item}")


def validate_contributions(
    contrib_root: str | Path,
    *,
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Zkontroluje datový strom (`<archiv>/<typ>/<lokace>/*.jsonl` i starší `<přispěvatel>/...`): Privacy Gate, 0 skenů, schémata."""
    root = Path(contrib_root)
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {
        "layout": "empty",
        "contributors": 0,
        "archives": [],
        "locations": 0,
        "types": [],
        "files": 0,
        "jsonl_files": 0,
        "records": 0,
    }

    if not root.exists():
        warnings.append(f"Složka {root} neexistuje — nic k validaci.")
        return {"ok": True, "errors": errors, "warnings": warnings, "stats": stats}

    all_files = [
        p
        for p in sorted(root.rglob("*"))
        if p.is_file() and not _is_ignored_path(p.relative_to(root))
    ]
    if not all_files:
        warnings.append(f"Složka {root} neobsahuje žádné soubory.")
        return {"ok": True, "errors": errors, "warnings": warnings, "stats": stats}

    contrib_dirs: set[str] = set()
    seen_archives: set[str] = set()
    seen_locations: set[tuple[str, str]] = set()
    seen_types: set[str] = set()
    saw_archive_layout = False
    saw_legacy_layout = False

    for p in all_files:
        rel = p.relative_to(root)
        stats["files"] += 1
        if p.suffix.lower() in FORBIDDEN_EXTENSIONS:
            errors.append(f"Zakázaný typ souboru ({p.suffix}): {rel}")
            continue

        # Kořenový manifest.json (archive-type-location layout)
        if len(rel.parts) == 1:
            if p.name == "manifest.json":
                saw_archive_layout = True
                _validate_manifest_file(p, root, rel, errors)
                continue
            errors.append(f"Neočekávaný soubor v kořenu dat: {rel}")
            continue

        top_dir = rel.parts[0]
        is_archive_first = top_dir in KNOWN_ARCHIVE_CODES

        if is_archive_first:
            saw_archive_layout = True
            if len(rel.parts) != 4:
                errors.append(
                    f"Soubor v archivním stromu musí mít strukturu <archiv>/<typ>/<lokace>/<soubor>.jsonl: {rel}"
                )
                continue
            arch_dir, type_dir, loc_dir, _fname = rel.parts
            if type_dir not in VALID_SOURCE_TYPES:
                errors.append(
                    f"Neznámý typ pramene '{type_dir}' (povolené: {', '.join(VALID_SOURCE_TYPES)}): {rel}"
                )
                continue
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", loc_dir):
                errors.append(f"Neplatný název složky lokace '{loc_dir}': {rel}")
                continue
            if p.suffix.lower() != ".jsonl":
                errors.append(f"Nepovolená přípona souboru v archivním stromu (očekáváno .jsonl): {rel}")
                continue
            seen_locations.add((arch_dir, loc_dir))
            seen_types.add(type_dir)
            contrib_slug = None
            archive_subdir = arch_dir
        else:
            # Zpětně kompatibilní rozložení <contributor>/<archiv>/<file>.jsonl nebo <contributor>/<file>.jsonl
            saw_legacy_layout = True
            if len(rel.parts) > 3:
                errors.append(f"Příliš hluboké zanoření souboru: {rel}")
                continue
            contrib_slug = top_dir
            archive_subdir = rel.parts[1] if len(rel.parts) == 3 else None
            contrib_dirs.add(contrib_slug)

            if p.name == "manifest.json":
                if len(rel.parts) != 2:
                    errors.append(f"manifest.json musí být přímo v <contributor>/manifest.json: {rel}")
                    continue
                _validate_manifest_file(p, root / contrib_slug, rel, errors)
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
            if rec.get("schema") not in (1, 2):
                errors.append(f"{rel}:{lineno}: nepodporovaná verze schématu ({rec.get('schema')})")
            if rec.get("license") != "CC0-1.0":
                errors.append(f"{rel}:{lineno}: chybí licence CC0-1.0")
            if contrib_slug and rec.get("contributor") != contrib_slug:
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

            if kind == "volume" and "archival_citation" in rec and not isinstance(rec["archival_citation"], str):
                errors.append(f"{rel}:{lineno}: archival_citation musí být řetězec")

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

    stats["layout"] = (
        "archive-type-location"
        if saw_archive_layout and not saw_legacy_layout
        else ("contributor" if saw_legacy_layout and not saw_archive_layout else "mixed")
    )
    stats["contributors"] = len(contrib_dirs)
    stats["archives"] = sorted(seen_archives)
    stats["locations"] = len(seen_locations)
    stats["types"] = sorted(seen_types)
    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "stats": stats}


def import_contributions(
    db: CzarchDB,
    contrib_root: str | Path,
    *,
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Zvaliduje a bezpečně načte všechny JSONL záznamy (z `<archiv>/<typ>/<lokace>/` i ze starší `contributions/`) do DB."""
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
        if _is_ignored_path(jf.relative_to(root)):
            continue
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
            **{k: (data.get(k) or "") for k in CITATION_FIELDS},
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
            source_project=lm.get("source_project") or lm.get("contributor") or "czarch-data",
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
