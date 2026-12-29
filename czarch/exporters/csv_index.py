"""Export CSV rejstříků (SOA Třeboň / matriky.online) a upstream výstupů (mapa-matrik, matriky-index)."""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..adapters.common import extract_settlement_from_texts
from ..citations import format_archival_citation
from ..contributions import infer_volume_type
from ..db import CzarchDB
from ..privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from ..quality import TIER_ORDER
from ..uri import PORTAL_BY_ARCHIVE, SDILENI_INDEX_ARCHIVE, SDILENI_MAPA_ARCHIVE
from ..util import normalize_ascii, parse_historical_date, safe_write_text

# Pravidla převzatá z ondrnovy/mapa-matrik (tools/mapa.py, tools/kontrola.py)
_MAPA_TYPES = {"N", "O", "Z", "iN", "iO", "iZ", "title", "blank"}
_MAPA_KINDS = {"matriky": "register", "scitani": "census", "gruntovni": "land_book", "kroniky": "chronicle"}
_MAPA_VOLUME_KEYS = {
    "schema",
    "kind",
    "archive",
    "portal",
    "portal_id",
    "url",
    "scan_url",
    "signature",
    "parish",
    "district",
    "places",
    "place_codes",
    "aliases",
    "records",
    "years",
    "scans",
    "language",
    "order",
    "index",
    "points",
    "sections",
    "notes",
    "sources",
}
_MAPA_POINT_KEYS = {"scan", "type", "year", "year_to", "months", "page", "place", "letters", "house", "topic", "note", "by"}
_MAPA_REQUIRED = ("schema", "archive", "portal", "portal_id", "url", "signature", "parish", "points", "sources")

# Pravidla převzatá z pe-pan/matriky-index (tools/kontrola.py, tools/cteni.py)
_INDEX_TYPY = {"N", "O", "Z", "P", "S", "K", "J"}
_INDEX_LHUTA = {"N": 100, "S": 100, "O": 75, "Z": 75}
_INDEX_DRUH_BY_TYPE = {
    "matriky": "matrika",
    "scitani": "sčítání lidu",
    "gruntovni": "pozemková kniha",
    "kroniky": "kronika",
    "katastr": "katastr",
    "ostatni": "jiné",
}
_INDEX_DEN = r"~?\d{4}(?:-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)?"
_INDEX_DATUM_RE = re.compile(rf"^{_INDEX_DEN}(?:[–/]{_INDEX_DEN})?$")
_INDEX_OBEC_OSOBY_RE = re.compile(
    r"^\s*(ženich|nevěsta|dítě|zemřel[áý]?|otec|matka|kmot[rř]\w*|svěd\w*)\s*:", re.I
)
_INDEX_OSOBNI_RE = re.compile(
    r"[\w.+-]+@[\w-]+\.[a-z]{2,}|\+42[01] ?\d{3} ?\d{3} ?\d{3}|\b[67]\d{2} \d{3} \d{3}\b|"
    r"(?<![a-z])[a-z]:[\\/](?![\\/])|/Users/|/home/",
    re.I,
)
_INDEX_MODEL_EFFORT_RE = re.compile(
    r"\b(?=[a-z0-9.-]*[0-9-])[a-z][a-z0-9.]*(?:-[a-z0-9.]+)*/([a-z]+|[0-9]+)\b", re.I
)
_INDEX_EFFORT_VALUES = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "neuvedeno"}
_INDEX_JAZYKOVY_MODEL_RE = re.compile(
    r"\b(claude|agent|opus|sonnet|haiku|gpt|chatgpt|codex|o[1-9]|gemini|grok|copilot|deepseek|"
    r"mistral|llama|qwen|kimi|perplexity|llm)\b",
    re.I,
)
_INDEX_PRODUKT_RE = re.compile(r"\b(chatgpt|copilot|perplexity)\b", re.I)
_INDEX_VYKLAD_RE = re.compile(
    r"\b(sestr(?:a|y|u|o|ou|ám|ách|ami)|sester|sestř(?:e|in\w*)|"
    r"bratr(?:a|u|ovi|e|em|ů|ům|y|ech|ův|ov[aoyéuě]\w*)?|bratř[ií]|švagr\w*|tch[áy]n\w*|zeť\w*|snach\w*|vnu[kč]\w*|strýc\w*|teta|tety|"
    r"neteř\w*|synov[ec]\w*|sestřenic\w*|bratran\w*|totožn\w*|ztotožn\w*|před(?:ek|k\w+)|"
    r"praděd\w*|prabab\w*|prapra\w*|rodokmen\w*|pravděpodobně|nejspíš|tentýž|tatáž|náš|naše\w*|"
    r"můj|moje\w*)\b",
    re.I,
)
_INDEX_ODKAZ_ZAPIS_RE = re.compile(
    r"\bčast(?:ý|á|é)\s+(?:svěd\w*|kmot\w*)|"
    r"\bté[žz]e\s+(?:matky|rodiny)\b[^;|]{0,20}?\b1\d{3}\b|\b1\d{3}\s+u\s+té[žz]e\s+matky|"
    r"(?-i:\brodin(?:a|y|u|ou)\s+[A-ZČŘŠŽ][a-zá-ž]+)|=\s*rodin\w*|\(rodin(?:a|y)\b|"
    r"\b(?:jiná|naše|celá|stejná|tatáž|téže)\s+rodin\w*|\brodin\w*\s+(?:\w+\s+)?vymřel\w*|"
    r"\b(?:zemřel\w*|pohřben\w*)\s+(?:týž|téhož)\s+dne?\s+jako\b|\bnespojovat\b|"
    r"\b(?:možn\w*|asi|snad|patrně|nejspíš)\s+(?:\w+/)?příbuzn\w*|\bpříbuzn\w*\s*\?|"
    r"\b(?:ženich|nevěsta|otec|matka|kmotr\w*|svěd\w*|zemřel\w*)\s+(?:je\s+)?(?:asi|snad|patrně|nejspíš)\s+"
    r"(?:otec|matka|syn|dcera|bratr|sestra|manžel\w*|vdov\w*|(?-i:[A-ZČŘŠŽ][a-zá-ž]+))\b|"
    r"\b(?:ženich|nevěsta)\s+(?:je\s+)?(?:otec|matka)\s+(?-i:[A-ZČŘŠŽ])|"
    r"\bze?\s+sňatku\s+\d|\b1\.\s+sňatek\s+\d|"
    r"\b(?:bratr|sestr|syn|dcer|otec|matk|manžel|vdov)\w*\s+(?:z\s+)?předchozího\b|"
    r"\bsprávně\s+(?:asi|snad|patrně|nejspíš)\b",
    re.I,
)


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


_SAFE_MD_LOCAL_LINK_RE = re.compile(r"\[([^\]]+)\]\(file:///[^)]*\)?")
_SAFE_LOCAL_PATH_RE = re.compile(r"(?:file:///[^\s)\"']+|(?<![a-zA-Z])[A-Za-z]:[\\/](?![\\/])[^\s)\"']*)")
_PREPOSITIONS = {
    "na", "ve", "v", "z", "ze", "u", "od", "do", "po", "k", "ke",
    "s", "se", "pro", "za", "nad", "pod", "pred", "pri", "mezi",
}
_NON_PERSON_TERMS = {
    "hitziges fieber",
    "hitziges nervenfieber",
    "militair spital",
    "granz cordons",
    "schwarzer husten",
}


def _clean_public_text(raw: str | None) -> str:
    """Odstraní diskové cesty a případné e-maily/telefony pro veřejné upstream repozitáře (bez poškození https://)."""
    if not raw:
        return ""
    txt = _SAFE_MD_LOCAL_LINK_RE.sub(r"\1", str(raw))
    txt = _SAFE_LOCAL_PATH_RE.sub("", txt)
    txt = _INDEX_OSOBNI_RE.sub("", txt)
    txt = re.sub(r"\(\s*\)", "", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _clean_portal_url(url: str) -> str:
    """Normalizuje archivní URL (odstraní UI parametry a sjednotí ZA Opava na trvalý odkaz `permalink`)."""
    u = str(url or "").strip()
    if not u or "digi.archives.cz" not in u.lower():
        return u
    parts = urlsplit(u)
    q_items = parse_qsl(parts.query, keep_blank_values=True)
    # ZA Opava: `entityDetail/<id>`, `vysledekDetail/<id>`, nebo `permalink/<id_s_dvojteckou>` -> kanonický `permalink`
    if m := re.search(r"/da/(?:permalink|vysledekdetail|entitydetail)/([^/?#]+)", parts.path, re.I):
        raw_id = m.group(1).replace("%3A", ":").replace("%3a", ":")
        if ":" in raw_id:
            extra_q = [(k, v) for k, v in q_items if k.lower() not in ("actualdetailtab", "xid")]
            return urlunsplit((parts.scheme or "https", parts.netloc, "/da/permalink", urlencode([("xid", raw_id), *extra_q], safe=":"), ""))
        extra_q = [(k, v) for k, v in q_items if k.lower() != "actualdetailtab"]
        return urlunsplit((parts.scheme or "https", parts.netloc, f"/da/permalink/{raw_id}", urlencode(extra_q, safe=":"), ""))
    filtered = [(k, v) for k, v in q_items if k.lower() != "actualdetailtab"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered, safe=":"), parts.fragment))


def _is_valid_place_name(place: str | None) -> bool:
    s = _clean_public_text(place)
    if len(s) < 2:
        return False
    if normalize_ascii(s) in _PREPOSITIONS:
        return False
    if re.search(r"[\d=()]|\bsn\.|\bpag\.|\bfol\.", s, re.I):
        return False
    return True


def _extract_places_from_signature(text: str) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    if m := re.search(
        r"(?:^|[:\s])(?:[NOZI]|I-[NOZ])(?:\s*[,/]\s*(?:[NOZI]|I-[NOZ]))*\s+([^0-9;()]+?)(?=\s+\d{4}|\s*;|\s*\(|$)",
        text.strip(),
    ):
        for part in m.group(1).split(","):
            cand = part.strip(" –-")
            if _is_valid_place_name(cand):
                out.append(cand)
    return out


def _clean_mapa_places(
    raw_places: list[str],
    vol: dict[str, Any],
    points: list[dict[str, Any]],
    extra_places: list[str],
) -> list[str]:
    cleaned = [p.strip() for p in raw_places if _is_valid_place_name(p)]
    if not cleaned:
        cleaned = _extract_places_from_signature(vol.get("signature") or vol.get("title") or "")
    for cand in [*(pt.get("place") or "" for pt in points), *extra_places]:
        c = str(cand).strip()
        if _is_valid_place_name(c) and c not in cleaned:
            cleaned.append(c)
    return cleaned


def _normalize_year_span(val: str) -> str:
    yrs = [int(y) for y in re.findall(r"\b(1[4-9]\d{2}|20[0-2]\d)\b", val or "")]
    if not yrs:
        return val.strip()
    lo, hi = min(yrs), max(yrs)
    return str(lo) if lo == hi else f"{lo}–{hi}"


def _is_redundant_mapa_note(note: str) -> bool:
    if not note:
        return True
    if note.startswith("Doloženo zápisem"):
        return True
    if re.fullmatch(r"\d{4}\s*=?\s*~?sn\.\s*\d+(?:[–-]\d+)?", note, re.I):
        return True
    if re.fullmatch(r"[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^0-9]{1,30}\s+sn\.\s*\d+(?:[–-]\d+)?", note, re.I):
        return True
    return False


def _merge_bare_mapa_points(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rich_keys = {
        (pt.get("scan"), pt.get("year"), pt.get("by"))
        for pt in points
        if any(pt.get(k) for k in ("type", "place", "page"))
    }
    out: list[dict[str, Any]] = []
    for pt in points:
        is_bare = not any(pt.get(k) for k in ("type", "place", "page", "letters", "house", "topic", "note"))
        if is_bare and (pt.get("scan"), pt.get("year"), pt.get("by")) in rich_keys:
            continue
        out.append(pt)
    return out


def _truncate_word_boundary(txt: str, max_len: int = 450) -> str:
    s = (txt or "").strip()
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    sp = cut.rfind(" ")
    if sp > max_len // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;")


def _strip_genealogy_ids(txt: str) -> str:
    s = re.sub(r"\(\d{1,5},\s*", "(", txt or "")
    s = re.sub(r"\s*\(\d{1,5}\)", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def _matches_volume_filter(vol: dict[str, Any], filters: list[str] | None) -> bool:
    if not filters:
        return True
    haystack = " ".join(
        str(vol.get(k) or "") for k in ("volume_uid", "portal_id", "signature", "title", "url")
    ).lower()
    return any(f.strip().lower() in haystack for f in filters if f and f.strip())


def _infer_parish(vol: dict[str, Any], places: list[str]) -> str:
    """Odhadne název farnosti/původce pro povinné pole `parish` v mapa-matrik a `farnost` v matriky-index."""
    notes_list: list[str] = []
    try:
        parsed_notes = json.loads(vol.get("notes_json") or "[]")
        if isinstance(parsed_notes, list):
            notes_list = [str(n) for n in parsed_notes if n]
    except Exception:
        notes_list = []

    meta_texts = [vol.get("title") or "", vol.get("signature") or "", *notes_list]
    comb_all = " ".join(meta_texts)
    if re.search(r"Helt[ií]nov,\s*Lubom[eě][rř],\s*Sp[aá]lov", comb_all, re.I):
        return "Spálov"
    if re.search(r"Chrome[čc],.*Le[šs]tina,.*Post[řr]elmov", comb_all, re.I):
        return "Postřelmov"
    for txt in meta_texts:
        if m := re.search(
            r"(?:Farn[íi]\s+[uú][rř]ad|farnost\w*|fary|fara)\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^,:;\(\)\d\.]+)",
            txt,
            re.I,
        ):
            cand = re.sub(r"\s+(?:od\s+let|do\s+let|a\s+obce\s+farnosti).*$", "", m.group(1), flags=re.I).strip(" –-.")
            if cand and not re.match(r"^(?:archivu|sub)\b", cand, re.I):
                return cand

    for txt in (vol.get("title") or "", vol.get("signature") or ""):
        if m := re.search(
            r"(?:^|[:\s])(?:[NOZI]|I-[NOZ])(?:\s*[,/]\s*(?:[NOZI]|I-[NOZ]))*\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^,:\(\d]{1,40}?)(?:\s+\d{4}|[,;\(\d]|$)",
            txt.strip(),
        ):
            cand = re.sub(r"^(?:fary|farnosti?)\s+", "", m.group(1), flags=re.I)
            cand = re.sub(r"\s+(?:od\s+let|do\s+let|a\s+obce\s+farnosti).*$", "", cand, flags=re.I).strip(" –-")
            if cand:
                return cand
        if m := re.match(r"^([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^,:\(\d]{1,40}?)\s+\d+", txt.strip()):
            cand = re.sub(r"^(?:fary|farnosti?)\s+", "", m.group(1), flags=re.I)
            cand = re.sub(r"\s+(?:od\s+let|do\s+let|a\s+obce\s+farnosti).*$", "", cand, flags=re.I).strip(" –-")
            if cand and not re.match(r"^(?:[NOZI]|sign|inv|kn|sv|čp)\.?$", cand, re.I):
                return cand
    if places:
        first_place = re.sub(r"\s*\([^)]*\)$", "", str(places[0])).strip()
        if first_place:
            return first_place
    sig = re.sub(r"\b(?:sign|inv|č|sv)\.?\s*[^\s,;]+", "", vol.get("signature") or "", flags=re.I)
    sig = re.sub(r"\d{4}.*", "", sig).strip(" ,;:-–")
    return sig or "neznámá"


def _extract_years_span(raw_texts: list[str], points: list[dict[str, Any]]) -> str | None:
    yrs: list[int] = []
    for txt in raw_texts:
        yrs.extend(int(y) for y in re.findall(r"\b(1[4-9]\d{2}|20[0-2]\d)\b", txt or ""))
    for pt in points:
        if pt.get("year"):
            yrs.append(int(pt["year"]))
        if pt.get("year_to"):
            yrs.append(int(pt["year_to"]))
    if not yrs:
        return None
    lo, hi = min(yrs), max(yrs)
    return str(lo) if lo == hi else f"{lo}–{hi}"


def _build_mapa_records(
    vol: dict[str, Any],
    points: list[dict[str, Any]],
) -> dict[str, str]:
    """Vytvoří platné pole `records` pro matriky v mapa-matrik (`N`, `O`, `Z`, `iN`, `iO`, `iZ` se 4cifernými roky)."""
    raw_recs = json.loads(vol.get("records_json") or "{}")
    records: dict[str, str] = {}
    has_index_marker = False
    for k, v in raw_recs.items():
        key = str(k).strip()
        val = str(v or "").strip()
        if key == "I":
            has_index_marker = True
            continue
        if key in ("N", "O", "Z", "iN", "iO", "iZ") and re.search(r"\d{4}", val):
            records[key] = _normalize_year_span(val)

    # Doplň ze značek bodů, pokud chybí nebo potřebují rozsah
    by_type_years: dict[str, list[int]] = {}
    for pt in points:
        t = pt.get("type")
        if t in ("N", "O", "Z", "iN", "iO", "iZ") and pt.get("year"):
            by_type_years.setdefault(t, []).append(int(pt["year"]))
            if pt.get("year_to"):
                by_type_years[t].append(int(pt["year_to"]))
    for t, yrs in by_type_years.items():
        if t not in records and yrs:
            lo, hi = min(yrs), max(yrs)
            records[t] = str(lo) if lo == hi else f"{lo}–{hi}"

    # Pokud bylo v metadatech `I` bez konkrétního typu, rozviň podle přítomných N/O/Z
    if has_index_marker:
        span_i = _normalize_year_span(str(raw_recs.get("I") or ""))
        if re.search(r"\d{4}", span_i):
            for base_t in ("N", "O", "Z"):
                if base_t in records and f"i{base_t}" not in records:
                    records[f"i{base_t}"] = span_i

    if not records:
        span = _extract_years_span([vol.get("signature") or "", vol.get("title") or ""], points)
        if span:
            combined = f"{vol.get('signature') or ''} {vol.get('title') or ''}"
            inferred: list[str] = []
            for code in ("N", "O", "Z"):
                if re.search(rf"(?:^|[\s,;/]){code}(?:[\s,;/]|$)", combined):
                    inferred.append(code)
            if not inferred:
                low = normalize_ascii(combined)
                if "narozen" in low or "krest" in low:
                    inferred.append("N")
                if "oddan" in low or "snatk" in low:
                    inferred.append("O")
                if "zemrel" in low or "pohrb" in low:
                    inferred.append("Z")
            for code in inferred:
                records[code] = span
    return records


_INDEX_STARSI_ID_RE = re.compile(r"^-?[0-9a-f]+:-?[0-9a-f]+:([0-9a-f]+):(-?[0-9a-f]+)$", re.I)


def _resolve_index_book_id(idx_arch: str, pid: str, vol: dict[str, Any]) -> str:
    """Určí kanonický název složky knihy pro `pe-pan/matriky-index/knihy/<archiv>/<kniha>` (shodně s `tools/kontrola.py`)."""
    url = vol.get("url") or ""
    if idx_arch == "mza":
        if m := re.search(r"/detail/(\d+)", url):
            return m.group(1)
    if idx_arch in ("ahmp", "vca", "zaopava", "soalitomerice"):
        pid_clean = pid.strip().replace("%3A", ":").replace("%3a", ":")
        hex_only = re.sub(r"[^0-9a-fA-F]", "", pid_clean)
        if ":" not in pid_clean and len(hex_only) >= 8 and re.fullmatch(r"[0-9a-fA-F-]{8,36}", pid_clean):
            return hex_only[:8].lower()
        if ":" in pid_clean:
            if ms := _INDEX_STARSI_ID_RE.fullmatch(pid_clean):
                return f"{ms.group(1)}-{ms.group(2)}".lower()
            return hashlib.sha256(pid_clean.encode("utf-8")).hexdigest()[:8]
    return _safe_fs_name(pid.lower())


def _is_valid_model_effort(token: str) -> bool:
    m = _INDEX_MODEL_EFFORT_RE.search(token or "")
    if not m:
        return False
    eff = m.group(1).lower()
    return eff in _INDEX_EFFORT_VALUES or eff.isdigit()


def _format_cetl_value(
    reading_rows: list[dict[str, Any]],
    verif_row: dict[str, Any] | None,
    *,
    reader_name: str,
    default_model_effort: str,
) -> tuple[str, bool]:
    """Vytvoří hodnotu sloupce `cetl` plně vyhovující `pe-pan/matriky-index/tools/kontrola.py` a vrátí příznak neúplného modelu."""
    valid_models: list[str] = []
    seen_models: set[str] = set()
    best_date = ""
    saw_unqualified_model = False

    for rr in reading_rows:
        mid = (rr.get("model_id") or "").strip()
        created = str(rr.get("created_at") or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", created) and not best_date:
            best_date = created
        if not mid:
            continue
        if _is_valid_model_effort(mid):
            low_mid = mid.lower()
            if low_mid not in seen_models:
                seen_models.add(low_mid)
                valid_models.append(mid)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", created):
                best_date = created
        elif _INDEX_JAZYKOVY_MODEL_RE.search(mid):
            saw_unqualified_model = True

    unresolved_llm = False
    if saw_unqualified_model:
        if default_model_effort and _is_valid_model_effort(default_model_effort):
            dm = default_model_effort.strip()
            if dm.lower() not in seen_models:
                seen_models.add(dm.lower())
                valid_models.append(dm)
        elif not valid_models:
            unresolved_llm = True

    if not best_date:
        best_date = datetime.date.today().isoformat()

    models_part = " + ".join(valid_models)
    if reader_name.strip() and models_part:
        base_cetl = f"{reader_name.strip()} + {models_part} {best_date}"
    elif models_part:
        base_cetl = f"{models_part} {best_date}"
    elif reader_name.strip():
        base_cetl = f"{reader_name.strip()} {best_date}"
    else:
        base_cetl = f"czarch {best_date}"

    if verif_row and (verif_row.get("reviewer") or "").strip():
        rev = str(verif_row["reviewer"]).strip()
        vdate = str(verif_row.get("verified_at") or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", vdate):
            vdate = datetime.date.today().isoformat()
        base_cetl = f"{base_cetl}, ověřil {rev} {vdate}"

    # Finální pojistka proti zakázanému `model_bez_id` v `kontrola.py`
    cleaned = _INDEX_MODEL_EFFORT_RE.sub("", base_cetl)
    if cleaned != base_cetl:
        cleaned = _INDEX_PRODUKT_RE.sub("", cleaned)
    if _INDEX_JAZYKOVY_MODEL_RE.search(cleaned):
        base_cetl = _INDEX_JAZYKOVY_MODEL_RE.sub("czarch", base_cetl)
        unresolved_llm = True
    return base_cetl, unresolved_llm


def _yaml_quote(value: str) -> str:
    s = re.sub(r"[\r\n]+", " ", str(value or "")).replace("\\", "\\\\").replace('"', '\\"').strip()
    return f'"{s}"'


def _word_stems(text: str) -> tuple[str, ...]:
    words = re.findall(r"[a-z0-9]+", normalize_ascii(text))
    return tuple(w[:5] for w in words if len(w) >= 3)


def _format_persons_for_index(persons_json: str | None, place_names: list[str] | None = None) -> str:
    persons = json.loads(persons_json or "[]")
    place_stem_set = {st for pl in (place_names or []) if (st := _word_stems(pl))}
    items: list[str] = []
    seen: set[str] = set()
    for p in persons:
        name = str(p.get("name") or "").strip()
        role = str(p.get("role") or "").strip().rstrip(":")
        if role:
            name = re.sub(rf"^{re.escape(role)}[:\s]+", "", name, flags=re.I).strip()
        if not name:
            continue
        norm_name = normalize_ascii(name)
        if norm_name in _NON_PERSON_TERMS or norm_name in seen:
            continue
        name_stems = _word_stems(name)
        if name_stems and name_stems in place_stem_set:
            continue
        seen.add(norm_name)
        items.append(f"{role}: {name}" if role else name)
    return "; ".join(items)


def _index_obsah_for_archive(idx_arch: str) -> str:
    if idx_arch == "zaopava":
        return "snímek = pořadové číslo skenu v prohlížeči ZA Opava (parametr scan v odkazu na knihu); zatím jen jednotlivé zápisy"
    if idx_arch == "mza":
        return "snímek = pořadové číslo skenu v prohlížeči Acta Publica; zatím jen jednotlivé zápisy"
    if idx_arch == "portafontium":
        return "snímek = pořadí snímku v prohlížeči Porta fontium; zatím jen jednotlivé zápisy"
    if idx_arch == "vca":
        return "snímek = pořadí snímku v ARON; zatím jen jednotlivé zápisy"
    return "snímek = pořadí snímku v prohlížeči archivu; zatím jen jednotlivé zápisy"


_INDEX_PERSON_META_START_RE = re.compile(
    r"^(?:(?:ř(?:\.|ím\.?[- ]?)?)?(?:kat(?:\.|\b)|kath(?:\.|\b)|katholisch\b|katol(?:\.|[íi]k\w*|[íi]č\w*|ick\w*|\b)|římskokat(?:\.|ol\w*|\b))"
    r"|ev(?:\.|\b)|evang(?:\.|el\w*|\b)|evangelisch\b|izrael(?:\.|it\w*|\b)|žid(?:\.|ov\w*|\b)|bez\s+vyzn(?:\.|ání|\b)"
    r"|všichni\s+katol\w*"
    r"|nar(?:\.|\b)|narozen[aáýéí]?\b|geb(?:\.\s*(?:am\b|den\b|\d)|\s+(?:am\b|den\b|\d))|pokřt(?:\.\s*\d|ěn[aá]?\s+\d)|get\.\s*\d"
    r"|sezdán\w*|oddán\w*|copul(?:\.|at\w*|\b)|zemř\.|gest(?:\.\s*\d|\s+\d)"
    r"|věk\b|\d+\s*(?:let|r\.?|J\.?|rok\w*|měs\.?)|alt(?:\s*[:.]?\s*\d)"
    r"|(?:svob\.|(?:svobodn\w*|ženat\w*|vdan\w*|vdov\w*|ledig)\b|verh\.|verw\.)(?![\s,]+(?:syn|dcer|Sohn|Tocht|po\b|(?-i:[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])))"
    r"|(?:manž\.|nemanž\.|manželsk\w*|nemanželsk\w*|ehelich\b|unehelich\b)(?!\s+(?:syn|dcer|Sohn|Tocht))"
    r"|confirm\w*|přípis\b|pozn\.)",
    re.I,
)
_INDEX_PERSON_TRAILING_SENTENCE_RE = re.compile(
    r"(?<=[.\?!])\s+((?:Sezdán\w*|Oddán\w*|Copul\w*|Zemř\w*|Všichni\s+katol\w*|Confirm\w*|Nar\.\s*\d|Geb\.\s*\d).*)$",
    re.I,
)
_INDEX_PERSON_TRAILING_DASH_RE = re.compile(
    r"\s+[–—-]\s+((?:kat(?:\.|\b)|kath(?:\.|\b)|katol(?:\.|\b)|ev(?:\.|\b)|izrael(?:\.|\b)"
    r"|nar(?:\.|\b)|narozen[aáýéí]?\b|geb\.\s*(?:am\b|den\b|\d)|sezdán\w*|oddán\w*|copul(?:\.|\b)|zemř\.|věk\b"
    r"|svob(?:\.|\b)|svobodn\w*|ledig\b).*)$",
    re.I,
)
_INDEX_BARE_HOUSE_RE = re.compile(
    r"^(?:(?:[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž.\s-]{1,28}\s+)?"
    r"(?:Č\.\s*d\.?|čp\.?|čís\.?|č\.|Haus[-\s]*Nro?\.?|Nro?\.?)\s*\d+[a-z]?(?:\s*\(\?\))?"
    r"|\d+[a-z]?(?:\s*\(\?\))?)$",
    re.I,
)
_INDEX_LEADING_HOUSE_RE = re.compile(
    r"^((?:(?:[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž.\s-]{1,28}\s+)?"
    r"(?:Č\.\s*d\.?|čp\.?|čís\.?|č\.|Haus[-\s]*Nro?\.?|Nro?\.?)\s*\d+[a-z]?(?:\s*\(\?\))?))\s*(?:[;,]|\s+[–—-]\s+)\s*(.+)$",
    re.I,
)
_INDEX_SEPARATE_SCAN_LABEL_RE = re.compile(r"\b(?:na\s+)?sn(?:ímku|\.)?\s*(\d+)\b", re.I)
_INDEX_EDITORIAL_BRACKET_RE = re.compile(
    r"\s*\[(?:správně\b[^\]]*|dříve\s+čteno\b[^\]]*|chybný\s+údaj[^\]]*|[^\]]*–\s*omyl\s+faráře[^\]]*)\]",
    re.I,
)
_INDEX_INLINE_SECTION_SPLIT_RE = re.compile(
    r"\s*\|\s*(?=\[(?:Vater|Mutter|Otec|Matka|Pathen|Kmotři|Hebamme|Versehen|Begraben|Dies|Baptisans|Infans|Parentes|Patrini|Religio|Locus|Nrus\s+Domus|Sponsi|Copulans|Testes|Bräutigam|Braut|Ženich|Nevěsta)\b)",
    re.I,
)
_INDEX_SYNTHETIC_INLINE_TAG_RE = re.compile(
    r"^\[(?:Vater|Mutter|Otec|Matka|Pathen|Kmotři|Hebamme|Versehen|Begraben|Dies|Baptisans|Infans|Parentes|Patrini|Religio|Locus|Nrus\s+Domus|Sponsi|Copulans|Testes|Bräutigam|Braut|Ženich|Nevěsta|Annus\s+Mensis\s+Dies)\]\s*",
    re.I,
)


def _unescape_orig_newlines(raw: str) -> str:
    """Převede případné doslovné `\\n` na skutečné odřádkování (pokud text nemá pravé nové řádky a obsahuje `\\n[`)."""
    s = raw or ""
    if "\\n" in s and ("\n" not in s or "\\n[" in s):
        s = s.replace("\\r\\n", "\n").replace("\\n", "\n")
    return s


def _strip_editorial_brackets(text: str) -> str:
    """Odstraní výkladové/redakční vsuvky z rodokmenu (`[správně ...]`, `[dříve čteno ...]`, `[chybný údaj ...]`)."""
    if not text or "[" not in text:
        return text
    cleaned = _INDEX_EDITORIAL_BRACKET_RE.sub("", text)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _clean_index_person_role_body(body: str) -> tuple[str, str]:
    """Vyčistí popis osoby pro `osoby` v `matriky-index`: přesune čp., náboženství, data a stav do `ostatni` a odstraní vnitřní středníky."""
    clean = (body or "").strip()
    extras: list[str] = []
    if not clean:
        return "", ""

    # 1) Tabulkové sloupce oddělené `|` (včetně případného úvodního čísla domu `16 | Kateřina ... | kat. | 22 | svob.`)
    if "|" in clean:
        pipe_parts = [p.strip() for p in clean.split("|") if p.strip()]
        if len(pipe_parts) >= 2 and _INDEX_BARE_HOUSE_RE.fullmatch(pipe_parts[0]):
            extras.append(pipe_parts.pop(0))
        clean = pipe_parts[0] if pipe_parts else ""
        if len(pipe_parts) > 1:
            extras.extend(pipe_parts[1:])

    # 2) Úvodní adresa / číslo domu ("Spálov č. 65; ...", "Nr. 10; ...", "Bukov čís. 41 (?) – ...")
    if m := _INDEX_LEADING_HOUSE_RE.match(clean):
        extras.append(m.group(1).strip())
        clean = m.group(2).strip()

    # 3) Koncové části za `;` s náboženstvím, datem narození, sňatkem či stavem
    if ";" in clean:
        semi_parts = [p.strip() for p in clean.split(";") if p.strip()]
        kept: list[str] = []
        moved: list[str] = []
        moving = False
        for idx, part in enumerate(semi_parts):
            if idx > 0 and (moving or _INDEX_PERSON_META_START_RE.match(part)):
                moving = True
                moved.append(part)
            else:
                kept.append(part)
        if moved:
            extras.append(", ".join(moved))
        clean = ", ".join(kept)

    # 4) Koncové dodatky za pomlčkou ("– nar. 10/3 1873", "– nar. 9/5 1878. Sezdáni byli 19/9 1899.", "– kath., ...")
    if m := _INDEX_PERSON_TRAILING_DASH_RE.search(clean):
        extras.append(m.group(1).strip())
        clean = clean[: m.start()].strip()

    # 5) Samostatná závěrečná věta o sňatku / náboženství / úmrtí (". Sezdáni byli 19/9 1899.", ". Všichni katolíci.")
    if m := _INDEX_PERSON_TRAILING_SENTENCE_RE.search(clean):
        extras.append(m.group(1).strip())
        clean = clean[: m.start()].strip()

    # 5b) Koncový přípis úmrtí v závorce u dítěte ("Josef (+ 8. 9. 1938)", "Anna (+)")
    if m := re.search(r"\s*\(\s*[+†][^)]{0,30}\)\s*$", clean):
        extras.append(m.group(0).strip(" ()"))
        clean = clean[: m.start()].strip()

    # 6) Finální pojistka: uvnitř jedné role v `osoby` nesmí zůstat žádný středník (ten odděluje pouze role)
    clean = re.sub(r"\s*;\s*", ", ", clean).strip(" ,;–—-")
    extra_str = ", ".join(re.sub(r"\s*;\s*", ", ", x).strip(" ,;") for x in extras if x.strip())
    return clean, extra_str


def _strip_spouse_house_and_status(body: str) -> tuple[str, str]:
    """Zpětně kompatibilní alias pro `_clean_index_person_role_body`."""
    return _clean_index_person_role_body(body)


def _rewrite_scan_in_url(url: str, old_scan: int | None, new_scan: int, vol_url: str) -> str:
    """Přenastaví číslo snímku v odkazu na knihu (pokud je v URL obsaženo), jinak vrátí URL svazku."""
    u = _clean_portal_url(url)
    if not u:
        return _clean_portal_url(vol_url)
    parts = urlsplit(u)
    q = parse_qsl(parts.query, keep_blank_values=True)
    updated_q: list[tuple[str, str]] = []
    changed = False
    for k, v in q:
        if k.lower() in ("scan", "page", "imagenumberseparate") and (old_scan is None or v == str(old_scan)):
            updated_q.append((k, str(new_scan)))
            changed = True
        else:
            updated_q.append((k, v))
    if changed:
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(updated_q), parts.fragment))
    if old_scan is not None and re.search(rf"/{old_scan}(?:$|/)", parts.path):
        new_path = re.sub(rf"/{old_scan}(?=$|/)", f"/{new_scan}", parts.path, count=1)
        return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))
    return _clean_portal_url(vol_url) or u


def _format_verbatim_text_for_index(orig_text: str, scan_index: int | None = None) -> str:
    """Převede `orig_text` na povinný 10. sloupec `text` v `pe-pan/matriky-index` (doslovné znění, konce řádků/oddílů jako `|`)."""
    raw = _unescape_orig_newlines(orig_text or "").strip()
    if not raw:
        return ""
    parts: list[str] = []
    skip_section = False
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if m := re.match(r"^\[([^\]]+)\]\s*(.*)$", line):
            lbl = m.group(1).strip()
            body = m.group(2).strip()
            # Pokud nejde o značku nejistoty (`[?]`, `[…]`), jde o syntetickou rubriku `[Otec]` / `[Farní lístek na sn. 167]`
            if lbl not in ("?", "…", "...") and not re.fullmatch(r"\d{4}", lbl):
                if ms := _INDEX_SEPARATE_SCAN_LABEL_RE.search(lbl):
                    att_scan = int(ms.group(1))
                    if att_scan >= 1 and (scan_index is None or att_scan != int(scan_index)):
                        skip_section = True
                        continue
                skip_section = False
                line = body
                if not line:
                    continue
        if skip_section:
            continue
        for seg in line.split("|"):
            seg_clean = _INDEX_SYNTHETIC_INLINE_TAG_RE.sub("", seg.strip())
            seg_clean = _strip_editorial_brackets(seg_clean)
            cleaned = _clean_public_text(seg_clean)
            if cleaned:
                parts.append(cleaned)
    if len(parts) == 1 and len(parts[0]) > 100 and "; " in parts[0]:
        parts = [s.strip() for s in parts[0].split("; ") if s.strip()]
    return "|".join(parts)


_INDEX_SETTLEMENT_LOCATIVE_MAP: dict[str, str] = {
    "albrechticích": "Lesní Albrechtice",
    "barnově": "Barnov",
    "bratrušíně": "Bratrušín",
    "bratrušově": "Bratrušov",
    "bučovicích": "Bučovice",
    "bukově": "Bukov",
    "buštěhradě": "Buštěhrad",
    "dlouhomilově": "Dlouhomilov",
    "dolní vsi": "Dolní Ves",
    "kalech": "Kaly",
    "konici": "Konice",
    "lesnici": "Lesnice",
    "leštině": "Leština",
    "neurazech": "Neurazy",
    "polánce": "Polánka",
    "potštátě": "Potštát",
    "potštátu": "Potštát",
    "rožné": "Rožná",
    "spálově": "Spálov",
    "srbech": "Srby",
    "štipoklasech": "Štipoklasy",
    "zhůři": "Zhůř",
}


def _normalize_index_settlement_and_house(
    sett: str,
    orig_text: str,
    house: str,
    *,
    event_year: int | None = None,
) -> tuple[str, str]:
    """Převede lokál názvu obce do 1. pádu a upřesní obec i čp. podle hlavičky a explicitních rubrik v `orig_text`."""
    s = _clean_public_text(sett)
    h = _clean_public_text(house)
    orig_norm = _unescape_orig_newlines(orig_text or "")
    if orig_norm:
        # Hlavičkové řádky před rodiči / kmotry / přípisy (pro bezpečné ověření čp. v hlavičce)
        header_lines: list[str] = []
        for raw_line in orig_norm.splitlines():
            if re.match(
                r"^\s*\[(?:Otec|Vater|Des Vaters|Matka|Mutter|Der Mutter|Kmotři|Pathen|"
                r"Svědkové|Svědci|Beystände|Beistände|Přílohy|Doklady|Přípisy?|Okraj)\b",
                raw_line,
                re.I,
            ):
                break
            header_lines.append(raw_line)
        header_chunk = "\n".join(header_lines)

        # 0a) Sňatek se dvěma čísly domů v hlavičce (např. `Haus Numer 180 / 148`) a dvěma různými obcemi ženicha/nevěsty
        if m_dual := re.search(
            r"\bHaus[-\s]*(?:Nro?|Numer)\.?\s*(\d+[a-z]?)\s*/\s*(\d+[a-z]?)\b",
            header_chunk,
            re.I,
        ):
            h_g, h_b = m_dual.group(1).strip(), m_dual.group(2).strip()
            mg = re.search(r"^\s*\[(?:Bräutigam|Ženich)\]\s*(.+)$", orig_norm, re.I | re.M)
            mb = re.search(r"^\s*\[(?:Braut|Nevěsta)\]\s*(.+)$", orig_norm, re.I | re.M)
            g_lead = re.split(r"\b(?:Sohn\s+des|syn\s+po|syn)\b", mg.group(1), maxsplit=1, flags=re.I)[0] if mg else ""
            b_lead = mb.group(1) if mb else ""
            s_g = extract_settlement_from_texts(g_lead)
            s_b = extract_settlement_from_texts(b_lead)
            if s_g and s_b and s_g != s_b:
                return f"{s_g} {h_g} (ženich); {s_b} {h_b} (nevěsta)", ""
            if s_b and not s:
                s = s_b
                h = h_b
            elif s_g and not s:
                s = s_g
                h = h_g

        # 0b) Sňatek se samostatnými rubrikami `[Bräutigam - Haus Nro]` / `[Braut - Haus Nro]` nebo `[Bräutigam]`/`[Braut]` s vlastními čp. a dvěma různými obcemi
        m_gh = re.search(
            r"^\s*\[(?:Ženich\s*[-–]\s*číslo\s+domu|Bräutigam\s*[-–]\s*Haus[-\s]*Nro?\.?)\]\s*(.+)$",
            orig_norm,
            re.I | re.M,
        )
        m_bh = re.search(
            r"^\s*\[(?:Nevěsta\s*[-–]\s*číslo\s+domu|Braut\s*[-–]\s*Haus[-\s]*Nro?\.?)\]\s*(.+)$",
            orig_norm,
            re.I | re.M,
        )
        if m_gh and m_bh:
            gh_num = re.search(r"(\d+[a-z]?)", m_gh.group(1))
            bh_num = re.search(r"(\d+[a-z]?)", m_bh.group(1))
            sg = extract_settlement_from_texts(m_gh.group(1))
            sb = extract_settlement_from_texts(m_bh.group(1))
            if gh_num and bh_num and sg and sb and sg != sb:
                return f"{sg} {gh_num.group(1)} (ženich); {sb} {bh_num.group(1)} (nevěsta)", ""

        mg_line = re.search(r"^\s*\[(?:Bräutigam|Ženich)\]\s*(.+)$", orig_norm, re.I | re.M)
        mb_line = re.search(r"^\s*\[(?:Braut|Nevěsta)\]\s*(.+)$", orig_norm, re.I | re.M)
        if mg_line and mb_line:
            gh_m = re.match(r"^(?:[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^\d;\n]{1,24}\s+)?(?:Haus[-\s]*Nro?\.?|čp\.?|č\.\s*d\.?|č\.)\s*(\d+[a-z]?)\b", mg_line.group(1), re.I)
            bh_m = re.match(r"^(?:[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^\d;\n]{1,24}\s+)?(?:Haus[-\s]*Nro?\.?|čp\.?|č\.\s*d\.?|č\.)\s*(\d+[a-z]?)\b", mb_line.group(1), re.I)
            if gh_m and bh_m:
                g_lead = re.split(r"\b(?:Sohn\s+des|lediger\s+ehelicher\s+Sohn|syn\s+po|syn)\b", mg_line.group(1), maxsplit=1, flags=re.I)[0]
                b_lead = re.split(r"\b(?:Tochter\s+des|ledige\s+eheliche\s+Tochter|dcera)\b", mb_line.group(1), maxsplit=1, flags=re.I)[0]
                sg = extract_settlement_from_texts(g_lead)
                sb = extract_settlement_from_texts(b_lead)
                if sg and sb and sg != sb:
                    return f"{sg} {gh_m.group(1)} (ženich); {sb} {bh_m.group(1)} (nevěsta)", ""

        # 0c) Explicitní rubrika `[Ort]` / `[Locus]` (před `[Anmerkung] weggezogen nach ...`)
        if m_ort := re.search(r"^\s*\[(?:Ort|Locus|Obec)\]\s*([^\n]+)$", orig_norm, re.I | re.M):
            ort_first = re.split(r"\s+[–—-]\s+", m_ort.group(1), maxsplit=1)[0].strip()
            ort_norm = extract_settlement_from_texts(ort_first)
            if ort_norm:
                s = ort_norm

        if m := re.search(
            r"\[(?:Ženich\s*[-–]\s*číslo\s+domu|Bräutigam\s*[-–]\s*Haus[-\s]*Nro?\.?)\]\s*(\d+[a-z]?)\.?\s*(?:v|ve|in)?\s*([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž\s-]{2,28})?",
            orig_norm,
            re.I,
        ):
            h = m.group(1).strip()
            if m.group(2):
                cand_s = m.group(2).strip(" \r\n\t,;:-–.")
                if cand_s.lower() in _INDEX_SETTLEMENT_LOCATIVE_MAP:
                    s = _INDEX_SETTLEMENT_LOCATIVE_MAP[cand_s.lower()]
                elif cand_s:
                    s = extract_settlement_from_texts(cand_s) or cand_s
        elif m := re.search(
            r"\[(?:Číslo\s+domu|Místo)\]\s*([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][A-Za-zÁČĎÉĚÍŇÓŘŠŤÚŮÝŽáčďéěíňóřšťúůýž -]{2,28}?)(?:\s+(?:čp\.?|č\.|No\.?|Nr\.?)\s*(\d+[a-z]?)|\s*$|\n)",
            orig_norm,
        ):
            cand = m.group(1).strip(" \r\n\t,;:-–")
            if cand and not re.match(r"^(?:čp|č|haus|nro|nr|no)\b", cand, re.I):
                cand_norm = extract_settlement_from_texts(cand) or cand
                s = cand_norm
            if m.group(2):
                h = m.group(2).strip()
        elif m := re.search(
            r"^\s*\[(?:Číslo\s+domu|Čp\.?|Č\.\s*d\.?|Haus[-\s]*(?:Nro?|Numer)\.?)\]\s*(?:(?:čp\.?|č\.\s*d\.?|č\.)\s*)?(\d+[a-z]?)\.?\b",
            orig_norm,
            re.I | re.M,
        ):
            h = m.group(1).strip()
        else:
            # Explicitní číslo domu v hlavičce před `[Vater]`/`[Mutter]` (přebije chybně vytěžené čp. děda nebo jiné obce)
            for hl in header_lines:
                if re.match(r"^\s*\[(?:Ženich|Bräutigam|Nevěsta|Braut)\]", hl, re.I):
                    break
                body_hl = re.sub(r"^\s*\[[^\]]+\]\s*", "", hl)
                body_hl = re.sub(r"\b(?:hebamme|bába|babka)\b.*$", "", body_hl, flags=re.I)
                if mh := re.search(
                    r"(?:\bHaus[-\s]*(?:Nro?|Numer)\.?|\bčíslo\s+domovní|\bčp\.?)\s*(\d+[a-z]?)(?!\s*/\s*\d)\b",
                    body_hl,
                    re.I,
                ):
                    h = mh.group(1).strip()
                    break
                if mh := re.search(r"(?:^|[;|]\s*)(?:Nr\.?|Nro\.?|No\.?)\s*(\d+[a-z]?)\b", body_hl, re.I):
                    h = mh.group(1).strip()
                    break

        if h and (
            m := re.search(
                rf"\b(?:v|ve)\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][a-záčďéěíňóřšťúůýž]+)\s+(?:čp\.?|č\.\s*d\.?)\s*{re.escape(h)}\b",
                orig_norm,
            )
        ):
            cand = m.group(1).strip()
            if cand.lower() in _INDEX_SETTLEMENT_LOCATIVE_MAP:
                s = _INDEX_SETTLEMENT_LOCATIVE_MAP[cand.lower()]
        if not s:
            s = extract_settlement_from_texts(header_chunk, orig_norm)
        # Anachronická čp. před zavedením číslování domů (1770): pokud čp. není v `orig_text`, nevyplňuj ho
        if event_year is not None and event_year < 1770 and h and not re.search(rf"(?<!\d){re.escape(h)}(?!\d)", orig_norm):
            h = ""
    if s.lower() in _INDEX_SETTLEMENT_LOCATIVE_MAP:
        s = _INDEX_SETTLEMENT_LOCATIVE_MAP[s.lower()]
    return s, h


def _extract_attachment_osoby(body: str) -> str:
    """Z vloženého farního lístku (např. `A oo B 23. 11. 1897 ...`) vytáhne čistá jména bez dat a středníků uvnitř rolí."""
    first_seg = body.split("|", 1)[0].strip()
    if m := re.match(
        r"^([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^|;,\d]{2,50}?)\s+(?:oo|∞|×)\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^|;,\d]{2,50}?)(?:\s+\d|$)",
        first_seg,
    ):
        a = re.sub(r"\s*;\s*", ", ", m.group(1).strip(" ,;-–"))
        b = re.sub(r"\s*;\s*", ", ", m.group(2).strip(" ,;-–"))
        if a and b:
            return f"{a}; {b}"
    return ""


def _extract_index_entry_and_attachments(
    orig_text: str,
    record_type: str,
    scan_index: int | None,
    fallback_persons_json: str | None,
    fallback_text: str,
    place_names: list[str] | None,
    *,
    datum_col: str = "",
    house_col: str = "",
) -> tuple[str, str, list[dict[str, Any]]]:
    """Vytáhne `osoby`, neuseknuté `ostatni` a případné přílohy na jiných snímcích (např. farní lístek -> vlastní řádek `J`)."""
    raw = _unescape_orig_newlines(orig_text or "").strip()
    attachments: list[dict[str, Any]] = []
    if raw:
        sections: list[tuple[str, str]] = []
        expanded_lines: list[str] = []
        for raw_line in raw.splitlines():
            for piece in _INDEX_INLINE_SECTION_SPLIT_RE.split(raw_line):
                expanded_lines.append(piece)
        for raw_line in expanded_lines:
            line = raw_line.strip()
            if not line:
                continue
            if m := re.match(r"^\[([^\]]+)\]\s*(.*)$", line):
                sections.append((m.group(1).strip(), _strip_editorial_brackets(m.group(2).strip())))
            elif sections:
                prev_lbl, prev_body = sections[-1]
                clean_line = _strip_editorial_brackets(line)
                sections[-1] = (prev_lbl, f"{prev_body}; {clean_line}" if prev_body else clean_line)
            else:
                sections.append(("", _strip_editorial_brackets(line)))

        role_buckets: dict[str, list[str]] = {}
        ostatni_parts: list[str] = []
        has_structured_main_person = False

        for lbl, body in sections:
            # Sekce výslovně patřící k jinému snímku (např. `[Farní lístek na sn. 167]`) -> samostatný řádek typu `J`
            if lbl and body:
                if ms := _INDEX_SEPARATE_SCAN_LABEL_RE.search(lbl):
                    att_scan = int(ms.group(1))
                    if att_scan >= 1 and (scan_index is None or att_scan != int(scan_index)):
                        clean_lbl = _INDEX_SEPARATE_SCAN_LABEL_RE.sub("", lbl).strip(" ,;:-–") or lbl
                        attachments.append(
                            {
                                "scan_index": att_scan,
                                "osoby": _clean_public_text(_extract_attachment_osoby(body)),
                                "ostatni": _clean_public_text(f"{clean_lbl}: {body}"),
                                "text": _format_verbatim_text_for_index(body),
                            }
                        )
                        continue

            nl = normalize_ascii(lbl)
            if nl in ("jmeno", "krtenec", "jmeno krtence", "jmeno pokrtence", "dite", "jmeno ditete", "name", "namen", "name des kindes", "name des getauften", "pokrteny", "infans"):
                child_raw = body
                edge_note = ""
                if ";" in child_raw:
                    child_raw, edge_note = [x.strip() for x in child_raw.split(";", 1)]
                if m := re.match(r"^(.+?)\s+[–—-]\s+(.+)$", child_raw):
                    child_name, status_part = m.group(1).strip(), m.group(2).strip()
                else:
                    child_name, status_part = child_raw.strip(), ""
                child_clean, child_extra = _clean_index_person_role_body(child_name)
                if child_clean:
                    role_buckets.setdefault("dítě", []).append(child_clean)
                rem = "; ".join(p for p in (child_extra, status_part, edge_note) if p)
                if rem:
                    ostatni_parts.append(rem)
            elif nl in ("otec", "vater", "des vaters", "aeltern - vater", "des vaters name, stand und filiation"):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("otec", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"otec: {extra_p}")
            elif nl in ("matka", "mutter", "der mutter", "aeltern - mutter", "der mutter name, stand und filiation"):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("matka", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"matka: {extra_p}")
            elif (
                nl in ("zenich", "brautigam", "brautigamm")
                or (nl.startswith(("zenich - ", "brautigam - ", "brautigam – ")) and "cislo" not in nl and "haus" not in nl)
            ):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("ženich", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"ženich: {extra_p}")
            elif (
                nl in ("nevesta", "braut")
                or (nl.startswith(("nevesta - ", "braut - ", "braut – ")) and "cislo" not in nl and "haus" not in nl)
            ):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("nevěsta", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"nevěsta: {extra_p}")
            elif nl in (
                "jmeno zemreleho",
                "jmeno zemrele",
                "jmeno a stav zemreleho",
                "jmeno a stav zemrele",
                "zemrely",
                "zemrela",
                "verstorbener",
                "verstorbene",
            ) or (record_type == "Z" and nl in ("jmeno a stav",)):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("zemřelý", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"zemřelý: {extra_p}")
            elif nl in ("manzel", "manzelka", "ehemann", "ehefrau"):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                role_lbl = lbl.lower()
                if clean_p:
                    role_buckets.setdefault(role_lbl, []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"{role_lbl}: {extra_p}")
            elif nl in ("rodice", "parentes"):
                has_structured_main_person = True
                clean_p, extra_p = _clean_index_person_role_body(body)
                if clean_p:
                    role_buckets.setdefault("rodiče", []).append(clean_p)
                if extra_p:
                    ostatni_parts.append(f"rodiče: {extra_p}")
            elif nl in ("sponsi",):
                has_structured_main_person = True
                if m_sp := re.match(r"^(?:Sponsus\s+)?(.+?)\s+cum\s+(.+)$", body, re.I):
                    g_clean, g_ext = _clean_index_person_role_body(m_sp.group(1))
                    b_clean, b_ext = _clean_index_person_role_body(m_sp.group(2))
                    if g_clean:
                        role_buckets.setdefault("ženich", []).append(g_clean)
                    if b_clean:
                        role_buckets.setdefault("nevěsta", []).append(b_clean)
                    if g_ext:
                        ostatni_parts.append(f"ženich: {g_ext}")
                    if b_ext:
                        ostatni_parts.append(f"nevěsta: {b_ext}")
                else:
                    clean_p, _ = _clean_index_person_role_body(body)
                    if clean_p:
                        role_buckets.setdefault("snoubenci", []).append(clean_p)
            else:
                # Pokud u křtu není samostatné [Jméno], zkus vytáhnout jméno dítěte z hlavičky (za číslem domu, přeskoč kněze/bábu)
                if record_type == "N" and "dítě" not in role_buckets and body:
                    if m_ch := re.search(
                        r"(?:Haus[-\s]*Nro?\.?|číslo\s+domovní|číslo\s+domu|č\.\s*d\.?|Nro?\.?)\s*\d+[a-z]?\s*[;|]\s*(.+)$",
                        body,
                        re.I,
                    ):
                        for seg in (s.strip() for s in re.split(r"[;|]", m_ch.group(1)) if s.strip()):
                            if re.search(r"\b(?:pfarrer|cooperator|coop\.|kooperátor|kaplan|farář|kněz|hebamme|hebamm|bába|babka|kath\.|kat\.)\b", seg, re.I):
                                continue
                            ch_cand = re.split(r"\s+[–—-]\s+", seg, maxsplit=1)[0].strip()
                            ch_clean, _ = _clean_index_person_role_body(ch_cand)
                            if ch_clean:
                                role_buckets.setdefault("dítě", []).append(ch_clean)
                                break
                # Pokud u jednořádkového úmrtí není samostatné [Zemřelý], vytáhni osobu hned za číslem domu (přeskoč kněze/zaopatření)
                if record_type == "Z" and "zemřelý" not in role_buckets and body and "||" not in body:
                    if m_z := re.search(
                        r"(?:Haus[-\s]*(?:Nro?|No)\.?|číslo\s+domovní|číslo\s+domu|čp\.?|č\.\s*d\.?|Nro?\.?)\s*\d+[a-z]?\s*[;|]\s*(.+)$",
                        body,
                        re.I,
                    ):
                        for seg in (s.strip() for s in re.split(r"[;|]", m_z.group(1)) if s.strip()):
                            if re.search(r"\b(?:pfarrer|cooperator|coop\.|kooperátor|kaplan|farář|kněz|versehen|begraben|zaopatř|pochov|kath\.|kat\.)\b", seg, re.I):
                                continue
                            z_clean, _ = _clean_index_person_role_body(seg)
                            if z_clean and len(z_clean) >= 3:
                                has_structured_main_person = True
                                role_buckets.setdefault("zemřelý", []).append(z_clean)
                                break
                # Připomínka pe-pan (PR #185): neopakovat v `ostatni` holé [Datum] ani holé [Číslo domu], pokud už jsou ve sloupcích `datum` / `obec`
                if datum_col and nl == "datum" and (body.strip() == datum_col or parse_historical_date(body)[0] == datum_col):
                    continue
                if house_col and nl in ("cislo domu", "c. d.", "cp") and re.fullmatch(r"(?:čp\.?\s*)?" + re.escape(house_col), body.strip(), re.I):
                    continue
                # Kombinovaná rubrika křtitele a báby: normalizuj na `křtitel, bába:` se středníkem za knězem (prevence falešného `baba-muz`)
                if lbl and re.search(r"taufend|krtil|knez|priester", nl) and re.search(r"hebamme|baba", nl):
                    norm_body = re.sub(
                        r"\b(farář|pfarrer|kooperátor|cooperator|kaplan|kapellan)\.\s+",
                        r"\1; ",
                        body,
                        count=1,
                        flags=re.I,
                    )
                    part = f"křtitel, bába: {norm_body}".strip()
                else:
                    part = f"[{lbl}] {body}".strip() if lbl else body
                if part:
                    ostatni_parts.append(part)

        if has_structured_main_person:
            ordered_roles = ("dítě", "otec", "matka", "rodiče", "ženich", "nevěsta", "zemřelý")
            osoby_items: list[str] = []
            for rname in ordered_roles:
                for val in role_buckets.pop(rname, []):
                    osoby_items.append(f"{rname}: {val}")
            for rname, vals in role_buckets.items():
                for val in vals:
                    osoby_items.append(f"{rname}: {val}")
            return (
                _clean_public_text("; ".join(osoby_items)),
                _clean_public_text("; ".join(ostatni_parts)),
                attachments,
            )

        orig_flat = re.sub(r"\s*\r?\n\s*", "; ", raw)
        osoby_str = _clean_public_text(_format_persons_for_index(fallback_persons_json, place_names=place_names))
        return osoby_str, _clean_public_text(orig_flat), attachments

    osoby_str = _clean_public_text(_format_persons_for_index(fallback_persons_json, place_names=place_names))
    fallback_clean = _clean_public_text(_strip_genealogy_ids(fallback_text))
    return osoby_str, fallback_clean, attachments


def _extract_index_osoby_and_ostatni(
    orig_text: str,
    record_type: str,
    fallback_persons_json: str | None,
    fallback_text: str,
    place_names: list[str] | None,
) -> tuple[str, str]:
    """Vytáhne pro `matriky-index` strukturované `osoby` v původním znění zápisu a kompletní neuseknuté `ostatni`."""
    osoby_str, ostatni_str, _atts = _extract_index_entry_and_attachments(
        orig_text,
        record_type,
        None,
        fallback_persons_json,
        fallback_text,
        place_names,
    )
    return osoby_str, ostatni_str


_INDEX_UNCERTAINTY_RE = re.compile(
    r"\(\?\)|\[\?\]|\[…\]|…|(?<![\.\d])\.\.\.(?!\d)|nečiteln|pravděpodobn",
    re.I,
)


def _compute_index_jistota(entry: dict[str, Any], osoby_str: str, ostatni_str: str) -> str:
    if entry.get("final_tier") in ("T2", "T3", "T4"):
        return "vysoká"
    if _INDEX_UNCERTAINTY_RE.search(f"{osoby_str} {ostatni_str}"):
        return "nízká"
    return "střední" if float(entry.get("final_q_score") or 0.0) >= 0.6 else "nízká"


def export_upstream_sdileni(
    db: CzarchDB,
    out_dir: str | Path,
    *,
    excluded_archives: set[str] | None = None,
    volume_filters: list[str] | None = None,
    contributor_by: str = "czarch",
    reader_name: str = "",
    default_model_effort: str = "",
    reference_year: int | None = None,
) -> dict[str, Any]:
    """Vygeneruje výstupní balíčky kompatibilní s `ondrnovy/mapa-matrik` a `pe-pan/matriky-index`."""
    excl = DEFAULT_EXCLUDED_EXPORT_ARCHIVES if excluded_archives is None else excluded_archives
    ref_year = reference_year or datetime.date.today().year
    today_iso = datetime.date.today().isoformat()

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
        if (v["archive_code"] or "local") not in excl and _matches_volume_filter(dict(v), volume_filters)
    ]

    mapa_files = 0
    mapa_points = 0
    index_books = 0
    index_rows_total = 0
    skipped_invalid_rows = 0
    review_warnings: list[str] = []

    for vol in vols:
        arch = vol["archive_code"]
        pid = str(vol["portal_id"] or vol["volume_uid"].split(":")[-1]).strip()
        vol_url = _clean_portal_url(str(vol.get("url") or ""))
        is_zayt = "zayt.org" in vol_url.lower()
        vol_type_cz = infer_volume_type(vol)
        raw_places = [str(p).strip() for p in json.loads(vol.get("places_json") or "[]") if str(p).strip()]
        entry_rows_raw = [
            dict(e)
            for e in cur.execute(
                """SELECT * FROM consensus_entries
                   WHERE volume_uid = ? AND matriky_index_eligible = 1 AND scan_index IS NOT NULL
                     AND (
                         EXISTS (
                             SELECT 1 FROM readings r
                             WHERE r.entry_uid = consensus_entries.entry_uid
                               AND r.source_adapter != 'matriky_index'
                         )
                         OR EXISTS (
                             SELECT 1 FROM verifications v
                             WHERE v.entry_uid = consensus_entries.entry_uid
                         )
                     )
                   ORDER BY scan_index, entry_uid""",
                (vol["volume_uid"],),
            ).fetchall()
        ]
        entry_settlements = [str(e.get("settlement") or "").strip() for e in entry_rows_raw if str(e.get("settlement") or "").strip()]
        places = _clean_mapa_places(raw_places, vol, [], entry_settlements)

        # 1) Export do `ondrnovy/mapa-matrik`
        mapa_arch = SDILENI_MAPA_ARCHIVE.get(arch)
        has_invalid_win_chars = bool(re.search(r'[<>"/\\|?*]', pid))
        vkind = _MAPA_KINDS.get(vol_type_cz)
        if mapa_arch and vol_url.startswith(("https://", "http://")) and pid and not has_invalid_win_chars and vkind:
            landmarks = [
                dict(l)
                for l in cur.execute(
                    """SELECT * FROM landmarks
                       WHERE volume_uid = ? AND is_public_eligible = 1
                         AND source_project != 'mapa-matrik'
                         AND source_project NOT LIKE 'mapa-matrik:%'
                         AND scan_index IS NOT NULL AND landmark_type NOT IN ('negative_search', 'inspected_range')
                       ORDER BY scan_index""",
                    (vol["volume_uid"],),
                ).fetchall()
            ]
            points: list[dict[str, Any]] = []
            for l in landmarks:
                scan_num = int(l["scan_index"])
                if scan_num < 1:
                    continue
                ltype = str(l.get("landmark_type") or "")
                rtype = str(l.get("record_type") or "").strip()
                pt_type: str | None = None
                if vkind == "register":
                    if rtype in _MAPA_TYPES:
                        pt_type = rtype
                    elif ltype == "title_page":
                        pt_type = "title"
                    elif ltype == "blank_page":
                        pt_type = "blank"
                else:
                    if ltype == "title_page" or rtype == "title":
                        pt_type = "title"
                    elif ltype == "blank_page" or rtype == "blank":
                        pt_type = "blank"

                year_val = int(l["year_from"]) if l.get("year_from") else None
                year_to_val = int(l["year_to"]) if l.get("year_to") else None
                raw_place = _clean_public_text(l.get("place"))
                place_val = raw_place if _is_valid_place_name(raw_place) else ""
                house_val = _clean_public_text(l.get("house_number"))[:20] if vkind in ("census", "land_book") else ""
                letters_val = _clean_public_text(l.get("letters"))
                page_val = _clean_public_text(l.get("page_label"))
                raw_note = _clean_public_text(_strip_genealogy_ids(l.get("note")))
                note_val = "" if _is_redundant_mapa_note(raw_note) else raw_note

                if not any((pt_type, year_val, place_val, house_val, letters_val, page_val, note_val)):
                    continue

                pt: dict[str, Any] = {"scan": scan_num}
                if pt_type:
                    pt["type"] = pt_type
                if year_val:
                    pt["year"] = year_val
                    if year_to_val and year_to_val > year_val:
                        pt["year_to"] = year_to_val
                if page_val:
                    pt["page"] = page_val
                if place_val:
                    pt["place"] = place_val
                if letters_val:
                    pt["letters"] = letters_val
                if house_val:
                    pt["house"] = house_val
                if note_val:
                    pt["note"] = note_val
                pt["by"] = contributor_by
                points.append(pt)

            points = _merge_bare_mapa_points(points)
            deduped_points: list[dict[str, Any]] = []
            seen_point_keys: set[tuple[Any, ...]] = set()
            max_scan = 0
            for pt in points:
                dedup_key = (
                    pt.get("scan"),
                    pt.get("type"),
                    pt.get("year"),
                    pt.get("place"),
                    pt.get("house"),
                    pt.get("topic"),
                    pt.get("by"),
                )
                if dedup_key in seen_point_keys:
                    continue
                seen_point_keys.add(dedup_key)
                deduped_points.append(pt)
                max_scan = max(max_scan, int(pt["scan"]))
            points = deduped_points

            if points:
                places = _clean_mapa_places(raw_places, vol, points, entry_settlements)
                mapa_payload: dict[str, Any] = {
                    "schema": 1,
                    "archive": mapa_arch,
                    "portal": "zayt" if is_zayt else PORTAL_BY_ARCHIVE.get(arch, vol.get("portal") or arch),
                    "portal_id": pid,
                    "url": vol_url,
                    "signature": _clean_public_text(vol.get("signature") or vol.get("title") or pid),
                    "parish": _infer_parish(vol, places),
                }
                if places:
                    mapa_payload["places"] = places
                if vol.get("scan_count") and int(vol["scan_count"]) >= max_scan:
                    mapa_payload["scans"] = int(vol["scan_count"])

                valid_for_kind = True
                if vkind == "register":
                    recs = _build_mapa_records(vol, points)
                    if recs:
                        mapa_payload["records"] = recs
                    else:
                        valid_for_kind = False
                else:
                    mapa_payload["kind"] = vkind
                    span = _extract_years_span([vol.get("signature") or "", vol.get("title") or ""], points)
                    if span:
                        mapa_payload["years"] = span
                    else:
                        valid_for_kind = False

                if valid_for_kind:
                    mapa_payload["points"] = points
                    mapa_payload["sources"] = [{"by": contributor_by, "date": today_iso}]
                    file_stem = pid.replace(":", "_")
                    safe_write_text(
                        mapa_dir / mapa_arch / f"{file_stem}.json",
                        json.dumps(mapa_payload, ensure_ascii=False, indent=1) + "\n",
                    )
                    mapa_files += 1
                    mapa_points += len(points)

        # 2) Export do `pe-pan/matriky-index` (`N` >= 100, `O` >= 75, `Z` >= 75, `S` >= 100, platné URL)
        if not vol_url.startswith(("https://", "http://")):
            continue

        entries = entry_rows_raw
        if not entries:
            continue

        idx_arch = "zayt" if is_zayt else SDILENI_INDEX_ARCHIVE.get(arch)
        target_root = index_dir / idx_arch if idx_arch else index_ext_dir / arch
        kniha_id = _resolve_index_book_id(idx_arch or arch, pid, vol)

        tsv_header = "\t".join(["snimek", "datum", "typ", "obec", "osoby", "ostatni", "jistota", "cetl", "odkaz", "text"])
        tsv_entries_sortable: list[tuple[int, int, str]] = []
        seen_tsv_keys: set[tuple[str, str, str, str, str]] = set()
        book_rows = 0
        max_entry_scan = 0
        entry_years: list[int] = []

        for e in entries:
            snimek_str = str(e["scan_index"]).strip()
            if not snimek_str:
                skipped_invalid_rows += 1
                continue
            if idx_arch == "portafontium" and re.search(r"\d{4}-[a-z]", snimek_str):
                skipped_invalid_rows += 1
                continue

            raw_typ = str(e.get("record_type") or "J").strip().upper()[:1] or "J"
            typ = "P" if raw_typ == "G" else ("J" if raw_typ in ("I", "C") else raw_typ)
            if typ not in _INDEX_TYPY:
                typ = "J"

            datum = str(e.get("event_date_iso") or "").strip()
            if not (_INDEX_DATUM_RE.fullmatch(datum) or (typ == "J" and not datum)):
                yr = e.get("event_year")
                if yr and _INDEX_DATUM_RE.fullmatch(str(yr)):
                    datum = str(yr)
                elif typ == "J":
                    datum = ""
                else:
                    skipped_invalid_rows += 1
                    continue

            years_in_datum = [int(r) for r in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", datum)]
            rok = max(years_in_datum) if years_in_datum else None
            if typ in _INDEX_LHUTA and rok is not None and rok > ref_year - _INDEX_LHUTA[typ]:
                skipped_invalid_rows += 1
                continue
            if rok is not None:
                entry_years.append(rok)

            sett, house = _normalize_index_settlement_and_house(
                str(e.get("settlement") or ""),
                str(e.get("merged_orig") or ""),
                str(e.get("house_number") or ""),
                event_year=rok,
            )
            obec = f"{sett} {house}".strip() if sett and house else sett
            if _INDEX_OBEC_OSOBY_RE.match(obec):
                obec = ""

            all_place_names = [*places, *([sett] if sett else [])]
            scan_int = int(e["scan_index"]) if str(e["scan_index"]).strip().isdigit() else None
            osoby_str, ostatni_str, attachments = _extract_index_entry_and_attachments(
                str(e.get("merged_orig") or ""),
                typ,
                scan_int,
                e.get("persons_json"),
                e.get("merged_cs") or e.get("merged_summary") or "",
                all_place_names,
                datum_col=datum,
                house_col=house,
            )
            jistota = _compute_index_jistota(e, osoby_str, ostatni_str)

            reading_rows = [
                dict(r)
                for r in cur.execute(
                    "SELECT model_id, created_at FROM readings WHERE entry_uid = ? ORDER BY q_score DESC, created_at ASC",
                    (e["entry_uid"],),
                ).fetchall()
            ]
            verif_raw = cur.execute(
                "SELECT reviewer, verified_at FROM verifications WHERE entry_uid = ? ORDER BY verified_at DESC LIMIT 1",
                (e["entry_uid"],),
            ).fetchone()
            cetl, unresolved_llm = _format_cetl_value(
                reading_rows,
                dict(verif_raw) if verif_raw else None,
                reader_name=reader_name,
                default_model_effort=default_model_effort,
            )
            if unresolved_llm:
                review_warnings.append(
                    f"{idx_arch or arch}/{kniha_id} sn.{snimek_str}: neúplný model bez effortu (doplňte --default-model)"
                )

            text_col = _format_verbatim_text_for_index(str(e.get("merged_orig") or ""), scan_int)
            if not text_col and _INDEX_MODEL_EFFORT_RE.search(cetl):
                skipped_invalid_rows += 1
                continue

            row_key = (snimek_str, datum, typ, osoby_str, cetl)
            if row_key not in seen_tsv_keys:
                seen_tsv_keys.add(row_key)

                check_text = f"{osoby_str} {ostatni_str}"
                if m := _INDEX_VYKLAD_RE.search(check_text):
                    review_warnings.append(f"{idx_arch or arch}/{kniha_id} sn.{snimek_str}: výkladové slovo „{m[0]}“")
                if m := _INDEX_ODKAZ_ZAPIS_RE.search(check_text):
                    review_warnings.append(f"{idx_arch or arch}/{kniha_id} sn.{snimek_str}: odkaz na jiný zápis „{m[0]}“")

                entry_url = _clean_portal_url(_clean_public_text(e.get("permalink")) or vol_url)
                vals = [
                    snimek_str,
                    datum,
                    typ,
                    obec,
                    osoby_str,
                    ostatni_str,
                    jistota,
                    cetl,
                    entry_url,
                    text_col,
                ]
                tsv_entries_sortable.append(
                    (scan_int if scan_int is not None else 999999, book_rows, "\t".join(re.sub(r"[\t\r\n]+", " ", v) for v in vals))
                )
                book_rows += 1
                max_entry_scan = max(max_entry_scan, int(e["scan_index"]))

                # Samostatné řádky typu `J` pro přílohy/farní lístky na vlastním snímku
                for att in attachments:
                    att_scan = int(att["scan_index"])
                    att_sn_str = str(att_scan)
                    att_key = (att_sn_str, "", "J", att["osoby"], cetl)
                    if att_key in seen_tsv_keys:
                        continue
                    seen_tsv_keys.add(att_key)
                    att_url = _rewrite_scan_in_url(entry_url, scan_int, att_scan, vol_url)
                    att_vals = [
                        att_sn_str,
                        "",
                        "J",
                        "",
                        att["osoby"],
                        att["ostatni"],
                        jistota,
                        cetl,
                        att_url,
                        att.get("text") or "",
                    ]
                    tsv_entries_sortable.append(
                        (att_scan, book_rows, "\t".join(re.sub(r"[\t\r\n]+", " ", v) for v in att_vals))
                    )
                    book_rows += 1
                    max_entry_scan = max(max_entry_scan, att_scan)

        if book_rows == 0:
            continue

        tsv_entries_sortable.sort(key=lambda item: (item[0], item[1]))
        tsv_lines = [tsv_header, *(item[2] for item in tsv_entries_sortable)]

        book_dir = target_root / _safe_fs_name(kniha_id)
        book_dir.mkdir(parents=True, exist_ok=True)

        raw_sig = _clean_public_text(vol.get("signature"))
        raw_title = _clean_public_text(vol.get("title"))
        if raw_title and (
            not raw_sig
            or (
                len(raw_title) > len(raw_sig)
                and (raw_sig.lower() in raw_title.lower() or not re.search(r"\d{4}", raw_sig))
            )
        ):
            nazev = raw_title
        else:
            nazev = raw_sig or raw_title or kniha_id
        farnost = _infer_parish(vol, places)
        roky_str = _extract_years_span([nazev], []) or _extract_years_span([vol.get("signature") or "", vol.get("title") or ""], [])
        if not roky_str and entry_years:
            lo_y, hi_y = min(entry_years), max(entry_years)
            roky_str = str(lo_y) if lo_y == hi_y else f"{lo_y}–{hi_y}"

        yaml_lines = [
            f"archiv: {_yaml_quote(idx_arch or arch)}",
            f"kniha: {_yaml_quote(kniha_id)}",
            f"nazev: {_yaml_quote(nazev)}",
            f"druh: {_yaml_quote(_INDEX_DRUH_BY_TYPE.get(vol_type_cz, 'matrika'))}",
        ]
        if farnost and farnost != "neznámá":
            yaml_lines.append(f"farnost: {_yaml_quote(farnost)}")
        if roky_str:
            yaml_lines.append(f"roky: {_yaml_quote(roky_str)}")
        if vol.get("scan_count") and int(vol["scan_count"]) >= max_entry_scan:
            yaml_lines.append(f"snimku: {int(vol['scan_count'])}")
        yaml_lines.append(f"url: {_yaml_quote(vol_url)}")
        yaml_lines.append(f"obsah: {_yaml_quote(_index_obsah_for_archive(idx_arch or arch))}")
        yaml_lines.append('poznamka: "Exportováno z czarch; jen vybrané zápisy, ne celá kniha"')

        safe_write_text(book_dir / "kniha.yaml", "\n".join(yaml_lines) + "\n")
        safe_write_text(book_dir / "precteno.tsv", "\n".join(tsv_lines) + "\n")
        index_books += 1
        index_rows_total += book_rows

    return {
        "mapa_files": mapa_files,
        "mapa_points": mapa_points,
        "index_books": index_books,
        "index_rows": index_rows_total,
        "skipped_invalid_rows": skipped_invalid_rows,
        "review_warnings": review_warnings,
    }


def build_matriky_index_tsv_rows(
    db: CzarchDB,
    *,
    only_verified: bool = True,
    reference_year: int | None = None,
) -> list[dict[str, Any]]:
    """Vrátí řádky `precteno.tsv` (9 sloupců vč. `, ověřil ...`) pro záznamy způsobilé do `pe-pan/matriky-index`."""
    ref_year = reference_year or datetime.date.today().year
    cur = db.conn.cursor()
    where_verified = "AND (c.final_tier IN ('T3', 'T4') OR EXISTS (SELECT 1 FROM verifications v WHERE v.entry_uid = c.entry_uid))" if only_verified else ""
    rows = cur.execute(
        f"""SELECT c.*, v.archive_code, v.portal_id, v.url AS vol_url, v.signature, v.title AS vol_title, v.places_json
            FROM consensus_entries c
            JOIN volumes v ON c.volume_uid = v.volume_uid
            WHERE c.matriky_index_eligible = 1
              AND c.scan_index IS NOT NULL
              AND v.is_public_eligible = 1
              AND v.url LIKE 'http%'
              {where_verified}
            ORDER BY v.archive_code, c.volume_uid, c.scan_index, c.entry_uid"""
    ).fetchall()

    out: list[dict[str, Any]] = []
    for raw in rows:
        e = dict(raw)
        arch = e["archive_code"]
        vol_url = _clean_portal_url(str(e.get("vol_url") or ""))
        if not vol_url.startswith(("https://", "http://")):
            continue
        is_zayt = "zayt.org" in vol_url.lower()
        idx_arch = "zayt" if is_zayt else (SDILENI_INDEX_ARCHIVE.get(arch) or arch)
        pid = str(e.get("portal_id") or e["volume_uid"].split(":")[-1]).strip()
        vol_stub = {"url": vol_url, "signature": e.get("signature"), "title": e.get("vol_title")}
        kniha_id = _resolve_index_book_id(idx_arch, pid, vol_stub)

        snimek_str = str(e["scan_index"]).strip()
        if not snimek_str or (idx_arch == "portafontium" and re.search(r"\d{4}-[a-z]", snimek_str)):
            continue
        raw_typ = str(e.get("record_type") or "J").strip().upper()[:1] or "J"
        typ = "P" if raw_typ == "G" else ("J" if raw_typ in ("I", "C") else raw_typ)
        if typ not in _INDEX_TYPY:
            typ = "J"

        datum = str(e.get("event_date_iso") or "").strip()
        if not (_INDEX_DATUM_RE.fullmatch(datum) or (typ == "J" and not datum)):
            yr = e.get("event_year")
            if yr and _INDEX_DATUM_RE.fullmatch(str(yr)):
                datum = str(yr)
            elif typ == "J":
                datum = ""
            else:
                continue
        yrs = [int(r) for r in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", datum)]
        if typ in _INDEX_LHUTA and yrs and max(yrs) > ref_year - _INDEX_LHUTA[typ]:
            continue

        sett, house = _normalize_index_settlement_and_house(
            str(e.get("settlement") or ""),
            str(e.get("merged_orig") or ""),
            str(e.get("house_number") or ""),
            event_year=max(yrs) if yrs else None,
        )
        obec = f"{sett} {house}".strip() if sett and house else sett
        if _INDEX_OBEC_OSOBY_RE.match(obec):
            obec = ""

        vol_places = [str(p).strip() for p in json.loads(e.get("places_json") or "[]") if _is_valid_place_name(p)]
        all_place_names = [*vol_places, *([sett] if sett else [])]
        scan_int = int(e["scan_index"]) if str(e["scan_index"]).strip().isdigit() else None
        osoby_str, ostatni_str, attachments = _extract_index_entry_and_attachments(
            str(e.get("merged_orig") or ""),
            typ,
            scan_int,
            e.get("persons_json"),
            e.get("merged_cs") or e.get("merged_summary") or "",
            all_place_names,
        )

        jistota = _compute_index_jistota(e, osoby_str, ostatni_str)
        reading_rows = [
            dict(r)
            for r in cur.execute(
                "SELECT model_id, created_at FROM readings WHERE entry_uid = ? ORDER BY q_score DESC, created_at ASC",
                (e["entry_uid"],),
            ).fetchall()
        ]
        verif_raw = cur.execute(
            "SELECT reviewer, verified_at FROM verifications WHERE entry_uid = ? ORDER BY verified_at DESC LIMIT 1",
            (e["entry_uid"],),
        ).fetchone()
        cetl, _ = _format_cetl_value(
            reading_rows,
            dict(verif_raw) if verif_raw else None,
            reader_name="",
            default_model_effort="",
        )
        entry_url = _clean_portal_url(_clean_public_text(e.get("permalink")) or vol_url)
        text_col = _format_verbatim_text_for_index(str(e.get("merged_orig") or ""), scan_int)
        vals = [
            snimek_str,
            datum,
            typ,
            obec,
            osoby_str,
            ostatni_str,
            jistota,
            cetl,
            entry_url,
            text_col,
        ]
        line = "\t".join(re.sub(r"[\t\r\n]+", " ", v) for v in vals)
        book_path = f"knihy/{idx_arch}/{_safe_fs_name(kniha_id)}/precteno.tsv"
        out.append(
            {
                "book_path": book_path,
                "entry_uid": e["entry_uid"],
                "cetl": cetl,
                "line": line,
            }
        )
        for att in attachments:
            att_scan = int(att["scan_index"])
            att_url = _rewrite_scan_in_url(entry_url, scan_int, att_scan, vol_url)
            att_vals = [
                str(att_scan),
                "",
                "J",
                "",
                att["osoby"],
                att["ostatni"],
                jistota,
                cetl,
                att_url,
                att.get("text") or "",
            ]
            out.append(
                {
                    "book_path": book_path,
                    "entry_uid": f"{e['entry_uid']}#sn{att_scan}",
                    "cetl": cetl,
                    "line": "\t".join(re.sub(r"[\t\r\n]+", " ", v) for v in att_vals),
                }
            )
    return out


def validate_upstream_export(out_dir: str | Path, *, reference_year: int | None = None) -> dict[str, Any]:
    """Zkontroluje vyexportované balíčky proti pravidlům `ondrnovy/mapa-matrik` a `pe-pan/matriky-index`."""
    base = Path(out_dir)
    ref_year = reference_year or datetime.date.today().year
    errors: list[str] = []
    warnings: list[str] = []

    # 1) Validace mapa-matrik
    mapa_root = base / "mapa-matrik" / "data"
    mapa_checked = 0
    if mapa_root.exists():
        for jf in sorted(mapa_root.glob("*/*.json")):
            mapa_checked += 1
            rel_p = jf.relative_to(base).as_posix()
            try:
                vol = json.loads(jf.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                errors.append(f"{rel_p}: neplatný JSON ({exc})")
                continue
            for key in _MAPA_REQUIRED:
                if key not in vol:
                    errors.append(f"{rel_p}: chybí pole {key}")
            for extra in set(vol) - _MAPA_VOLUME_KEYS:
                errors.append(f"{rel_p}: neznámé pole {extra}")
            if vol.get("schema") != 1:
                errors.append(f"{rel_p}: schema musí být 1")
            expected_stem = str(vol.get("portal_id") or "").replace(":", "_")
            if jf.stem != expected_stem:
                errors.append(f"{rel_p}: název souboru {jf.stem} != {expected_stem}")
            if jf.parent.name != vol.get("archive"):
                errors.append(f"{rel_p}: složka {jf.parent.name} != archive {vol.get('archive')}")
            vkind = vol.get("kind") or "register"
            if vkind == "register":
                if not vol.get("records"):
                    errors.append(f"{rel_p}: chybí pole records")
                for rk, rval in (vol.get("records") or {}).items():
                    if rk not in _MAPA_TYPES or not re.search(r"\d{4}", str(rval)):
                        errors.append(f"{rel_p}: neplatný records {rk}: {rval}")
            else:
                if vol.get("records"):
                    errors.append(f"{rel_p}: records nepatří mimo matriku")
                if not re.search(r"\d{4}", str(vol.get("years") or "")):
                    errors.append(f"{rel_p}: chybí nebo je neplatné years")
            seen_pts: set[tuple[Any, ...]] = set()
            for pt in vol.get("points") or []:
                s = pt.get("scan")
                if not isinstance(s, int) or s < 1 or (vol.get("scans") and s > int(vol["scans"])):
                    errors.append(f"{rel_p}: bod se špatným snímkem {pt}")
                for pk in set(pt) - _MAPA_POINT_KEYS:
                    errors.append(f"{rel_p}: neznámé pole bodu {pk}")
                if pt.get("type") and pt["type"] not in _MAPA_TYPES:
                    errors.append(f"{rel_p}: neznámý type bodu {pt['type']}")
                if vkind != "register" and pt.get("type") not in (None, "title", "blank"):
                    errors.append(f"{rel_p}: bod mimo matriku má nepovolený type {pt.get('type')}")
                if pt.get("year_to") and pt.get("year") and int(pt["year_to"]) < int(pt["year"]):
                    errors.append(f"{rel_p}: year_to < year v bodu {pt}")
                if "Doloženo zápisem" in str(pt.get("note") or ""):
                    errors.append(f"{rel_p}: poznámka obsahuje zakázané 'Doloženo zápisem'")
                pkey = (s, pt.get("type"), pt.get("year"), pt.get("place"), pt.get("house"), pt.get("topic"), pt.get("by"))
                if pkey in seen_pts:
                    errors.append(f"{rel_p}: duplicitní bod {pt}")
                seen_pts.add(pkey)

    # 2) Validace matriky-index
    index_root = base / "matriky-index" / "knihy"
    index_checked = 0
    if index_root.exists():
        expected_head_9 = ["snimek", "datum", "typ", "obec", "osoby", "ostatni", "jistota", "cetl", "odkaz"]
        expected_head_10 = [*expected_head_9, "text"]
        for book_dir in sorted(p for p in index_root.glob("*/*") if p.is_dir()):
            index_checked += 1
            rel_d = book_dir.relative_to(base).as_posix()
            ky = book_dir / "kniha.yaml"
            tsv = book_dir / "precteno.tsv"
            if not ky.exists():
                errors.append(f"{rel_d}: chybí kniha.yaml")
            else:
                ky_txt = ky.read_text(encoding="utf-8")
                if m := _INDEX_OSOBNI_RE.search(ky_txt):
                    errors.append(f"{rel_d}/kniha.yaml: osobní/disková cesta {m[0]}")
                for req_k in ("archiv:", "kniha:", "nazev:", "url:"):
                    if req_k not in ky_txt:
                        errors.append(f"{rel_d}/kniha.yaml: chybí {req_k}")
            if not tsv.exists():
                errors.append(f"{rel_d}: chybí precteno.tsv")
                continue
            rows = list(csv.reader(tsv.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
            if not rows or rows[0] not in (expected_head_9, expected_head_10):
                errors.append(f"{rel_d}/precteno.tsv: neplatná hlavička")
                continue
            max_cols = len(rows[0])
            for idx_row, r in enumerate(rows[1:], start=2):
                if not (8 <= len(r) <= max_cols):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neplatný počet sloupců ({len(r)})")
                    continue
                snimek, datum, typ, obec, osoby, ostatni, jistota, cetl = r[:8]
                if not snimek.strip():
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: chybí snímek")
                if book_dir.parent.name == "portafontium" and re.search(r"\d{4}-[a-z]", snimek):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: číslo souboru místo snímku Porta fontium")
                if typ not in _INDEX_TYPY:
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neznámý typ {typ}")
                if not (_INDEX_DATUM_RE.fullmatch(datum) or (typ == "J" and not datum)):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neplatné datum {datum}")
                if _INDEX_OBEC_OSOBY_RE.match(obec):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: obec obsahuje osoby")
                for seg in (s.strip() for s in osoby.split(";") if s.strip()):
                    if not _INDEX_OBEC_OSOBY_RE.match(seg) and _INDEX_PERSON_META_START_RE.match(seg):
                        errors.append(
                            f"{rel_d}/precteno.tsv:{idx_row}: sloupec osoby obsahuje samostatnou položku s náboženstvím/datem („{seg[:40]}“)"
                        )
                if not jistota.startswith(("vysoká", "střední", "nízká")):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neplatná jistota {jistota}")
                if not cetl.strip():
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: prázdné cetl")
                else:
                    cleaned = _INDEX_MODEL_EFFORT_RE.sub("", cetl)
                    if cleaned != cetl:
                        cleaned = _INDEX_PRODUKT_RE.sub("", cleaned)
                    if _INDEX_JAZYKOVY_MODEL_RE.search(cleaned):
                        errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neúplné id/effort modelu v cetl ({cetl})")
                    bad_eff = [
                        m.group(1)
                        for m in _INDEX_MODEL_EFFORT_RE.finditer(cetl)
                        if m.group(1).lower() not in _INDEX_EFFORT_VALUES and not m.group(1).isdigit()
                    ]
                    if bad_eff:
                        errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neplatný effort {bad_eff[0]}")
                for col_val in r:
                    if m := _INDEX_OSOBNI_RE.search(col_val):
                        errors.append(f"{rel_d}/precteno.tsv:{idx_row}: zakázaná cesta/kontakt {m[0]}")
                if len(r) >= 9 and r[8].strip() and not r[8].strip().startswith(("https://", "http://")):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: neplatný odkaz {r[8]}")
                text_val = r[9] if len(r) >= 10 else ""
                if not text_val.strip() and _INDEX_MODEL_EFFORT_RE.search(cetl):
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: u čtení modelem chybí povinný 10. sloupec text")
                yrs = [int(y) for y in re.findall(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)", datum)]
                if typ in _INDEX_LHUTA and yrs and max(yrs) > ref_year - _INDEX_LHUTA[typ]:
                    errors.append(f"{rel_d}/precteno.tsv:{idx_row}: porušena lhůta {typ} ({max(yrs)})")
                if m := _INDEX_VYKLAD_RE.search(f"{osoby} {ostatni}"):
                    warnings.append(f"{rel_d}/precteno.tsv:{idx_row}: výkladové slovo „{m[0]}“")
                if m := _INDEX_ODKAZ_ZAPIS_RE.search(f"{osoby} {ostatni}"):
                    warnings.append(f"{rel_d}/precteno.tsv:{idx_row}: odkaz na jiný zápis „{m[0]}“")

    return {
        "ok": len(errors) == 0,
        "mapa_checked": mapa_checked,
        "index_checked": index_checked,
        "errors": errors,
        "warnings": warnings,
    }
