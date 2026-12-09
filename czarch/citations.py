"""Strukturovaný český archivní citační model dle doporučení sekce archivnictví FF UPOL."""

from __future__ import annotations

import json
import re
from typing import Any

from .uri import ARCHIVE_LABELS
from .util import normalize_ascii

CITATION_FIELDS: tuple[str, ...] = (
    "archive_branch",
    "fund_name",
    "fund_abbr",
    "nad_number",
    "inv_no",
    "ref_no",
    "box_no",
    "book_signature",
)

_ZAO_OLOMOUC_SIG_PREFIXES = ("za", "su", "ol", "pr", "pv", "je")
_ZAO_SIG_PREFIX_PAT = re.compile(
    r"\b(?:sign\.?\s*)?((?:Zá|Šu|Ol|Pr|Pv|Je|Od|Hr|Bu|Fr|Cv|Op|Br|Vi|Kr|Nj|Os)\s+[IVX]{1,5}\s+\d+[a-z]?)\b",
    re.I,
)


def clean_volume_signature(raw: str) -> str:
    """Odstraní z konce signatury/názvu svazku lokátory jednotlivého zápisu (fol., sn., str., pag.)."""
    s = re.sub(r"\s+", " ", (raw or "").strip())
    if not s:
        return ""
    # Odstranění koncových lokátorů typu ", fol. 210 (sn. 146).", ", sn. 146", ", str. 263", ", pag. 313"
    patterns = (
        r"(?:,\s*|\s+)(?:fol\.?|f\.?|str\.?|p\.?|pag\.?|sn\.?|sním(?:ek|ky)\.?)\s*\d+[a-z]?(?:\s*[–-]\s*\d+[a-z]?)?(?:\s*\([^)]*\))?\.?$",
        r"\s*\(\s*(?:sn\.?|sním(?:ek|ky)\.?|fol\.?|pag\.?|str\.?)\s*\d+[^)]*\)\.?$",
        r"(?:,\s*|\s+)(?:sn\.?|sním(?:ek|ky)\.?)\s*\d+[a-z]?(?:\s*[–-]\s*\d+[a-z]?)?\.?$",
    )
    changed = True
    while changed:
        changed = False
        for pat in patterns:
            new_s = re.sub(pat, "", s, flags=re.I).strip(" ,;")
            if new_s != s:
                s = new_s
                changed = True
    return s.rstrip(" ,;.") if s.endswith(".") and re.search(r"\)\.$|\d\.$", s) else s.strip(" ,;")


def _extract_unit_identifiers(combined: str, norm_comb: str) -> dict[str, str]:
    """Extrahuje nad_number, inv_no, ref_no, box_no a book_signature z textů svazku."""
    nad_number = ""
    if m := re.search(r"\bNAD\s*(\d{1,6})\b", combined, re.I):
        nad_number = m.group(1)

    inv_no = ""
    if m := re.search(r"\b(?:inv\.?\s*(?:č\.?|c\.?|čís\.?)?|inv_c_)\s*(\d{1,6}[a-z]?)\b", combined, re.I):
        inv_no = m.group(1)

    ref_no = ""
    if m := re.search(r"\b(?:ref\.?\s*č\.?|ev\.?\s*č\.?|eč\.?)\s*([A-Za-z0-9/_-]{1,24})\b", combined, re.I):
        ref_no = m.group(1)

    box_no = ""
    if m := re.search(
        r"\b(?:kart(?:on|\.)?|kt\.?)\s*(\d+[a-z]?(?:\s*[–-]\s*\d+[a-z]?)?)\b",
        combined,
        re.I,
    ):
        box_no = f"kart. {re.sub(r'\s+', '', m.group(1))}"
    elif m := re.search(r"\b(?:fasc(?:ikl|\.)?)\s*(\d+[a-z]?)\b", combined, re.I):
        box_no = f"fasc. {m.group(1)}"

    book_signature = ""
    if m := _ZAO_SIG_PREFIX_PAT.search(combined):
        # Zachovej diakritiku původního zápisu a normalizuj velikost
        sig_raw = re.sub(r"\s+", " ", m.group(1).strip())
        parts = sig_raw.split()
        if len(parts) == 3:
            book_signature = f"{parts[0]} {parts[1].upper()} {parts[2]}"
        else:
            book_signature = sig_raw
    elif m := re.search(r"\b(?:sign\.?|signatura)\s*([A-Z0-9][A-Za-z0-9./_-]{1,24}(?:\s+\d+[a-z]?)?)\b", combined, re.I):
        cand = m.group(1).strip().rstrip(".,;)")
        if normalize_ascii(cand) not in ("matrik", "nad"):
            book_signature = cand
    elif m := re.search(r"\bkn(?:iha)?\.?\s*(?:č\.?\s*)?(\d{3,6}[a-z]?)\b", combined, re.I):
        book_signature = f"kn. {m.group(1)}"
    elif m := re.search(r"\b(MOR\d{6,})\b", combined, re.I):
        book_signature = m.group(1).upper()

    return {
        "nad_number": nad_number,
        "inv_no": inv_no,
        "ref_no": ref_no,
        "box_no": box_no,
        "book_signature": book_signature,
    }


def _detect_soka_branch(norm_comb: str) -> str:
    for needle, label in (
        ("soka sumperk", "SOkA Šumperk"),
        ("soka novy jicin", "SOkA Nový Jičín"),
        ("soka prerov", "SOkA Přerov"),
        ("soka opava", "SOkA Opava"),
        ("soka olomouc", "SOkA Olomouc"),
        ("soka usti nad orlici", "SOkA Ústí nad Orlicí"),
        ("soka jesenik", "SOkA Jeseník"),
        ("soka bruntal", "SOkA Bruntál"),
        ("soka frydek", "SOkA Frýdek-Místek"),
        ("soka karvina", "SOkA Karviná"),
    ):
        if needle in norm_comb:
            return label
    return ""


def parse_archival_citation_fields(
    archive_code: str,
    *,
    archiv_text: str = "",
    svazek_text: str = "",
    signature: str = "",
    title: str = "",
    record_type: str = "",
    places: list[str] | None = None,
    scan_filename: str = "",
) -> dict[str, str]:
    """Odvozuje strukturovaná pole české archivní citace (`archive_branch`, `fund_abbr`, `inv_no`, ...)."""
    arch = (archive_code or "local").strip().lower()
    cleaned_sig = clean_volume_signature(signature)
    cleaned_sv = clean_volume_signature(svazek_text)
    cleaned_title = clean_volume_signature(title)
    places_txt = " ".join(str(p) for p in (places or []) if p)
    combined = " ".join(x for x in (cleaned_sig, archiv_text, cleaned_sv, cleaned_title, places_txt, scan_filename) if x)
    norm_comb = normalize_ascii(combined)
    rtype = (record_type or "").strip().upper()

    ids = _extract_unit_identifiers(combined, norm_comb)
    archive_branch = ""
    fund_name = ""
    fund_abbr = ""
    nad_number = ids["nad_number"]

    if arch == "za-opava":
        soka = _detect_soka_branch(norm_comb)
        is_census = (
            rtype == "S"
            or "scitani" in norm_comb
            or "scitaci" in norm_comb
            or "ou zabreh" in norm_comb
            or "okresni urad zabreh" in norm_comb
            or "okresni hejtmanstvi zabreh" in norm_comb
            or "ou sumperk" in norm_comb
            or "okresni urad sumperk" in norm_comb
            or "nad 1000" in norm_comb
            or "nad 999" in norm_comb
            or bool(soka)
        )
        is_velkostatek = any(
            k in norm_comb
            for k in (
                "velkostatek zabreh",
                "vs zabreh",
                "nad 1549",
                "grundt und waisen",
                "gruntovni",
                "pozemkova kniha",
                "hlavni kniha pozemkova",
                "urbar",
            )
        )
        is_ako = any(k in norm_comb for k in ("arcibiskupska konzistor", "f. ako", "fond ako"))
        is_ao = not is_ako and any(k in norm_comb for k in ("arcibiskupstvi olomouc", "f. ao"))

        if is_velkostatek and not _ZAO_SIG_PREFIX_PAT.search(combined):
            archive_branch = "ZAO – pob. Olomouc"
            fund_name = "Velkostatek Zábřeh"
            fund_abbr = "f. Vs Zábřeh"
            if not nad_number:
                nad_number = "1549"
        elif is_ako:
            archive_branch = "ZAO – pob. Olomouc"
            fund_name = "Arcibiskupská konzistoř Olomouc"
            fund_abbr = "f. AKO"
        elif is_ao:
            archive_branch = "ZAO – pob. Olomouc"
            fund_name = "Arcibiskupství Olomouc"
            fund_abbr = "f. AO"
        elif is_census:
            archive_branch = soka or "SOkA Šumperk"
            if any(k in norm_comb for k in ("zabreh", "dlouhomilov", "medelske", "nad 1000")):
                fund_name = "Okresní úřad Zábřeh"
                fund_abbr = "f. OÚ Zábřeh"
                if not nad_number:
                    nad_number = "1000"
            elif any(k in norm_comb for k in ("sumperk", "benkov", "nad 999")):
                fund_name = "Okresní úřad Šumperk – I"
                fund_abbr = "f. OÚ Šumperk I"
                if not nad_number:
                    nad_number = "999"
        else:
            # Matriky ZAO Opava (NAD 165)
            sig_low = normalize_ascii(ids["book_signature"])
            prefix = sig_low.split()[0] if sig_low else ""
            if prefix in _ZAO_OLOMOUC_SIG_PREFIXES or "olomouc" in norm_comb:
                archive_branch = "ZAO – pob. Olomouc"
            else:
                archive_branch = "ZA v Opavě"
            if rtype in ("N", "O", "Z", "I") or _ZAO_SIG_PREFIX_PAT.search(combined) or "matrik" in norm_comb:
                fund_name = "Sbírka matrik Severomoravského kraje"
                fund_abbr = "f. Sbírka matrik SMK"
                if not nad_number:
                    nad_number = "165"

    elif arch == "mza-brno":
        archive_branch = "MZA Brno"
        if "d 1" in norm_comb or "lanove rejstriky" in norm_comb:
            fund_name = "Lánové rejstříky"
            fund_abbr = "f. D 1 Lánové rejstříky"
        elif "d 2" in norm_comb or "rektifikacni akta" in norm_comb:
            fund_name = "Rektifikační akta"
            fund_abbr = "f. D 2 Rektifikační akta"
        elif "d 3" in norm_comb or "dominikalni fase" in norm_comb:
            fund_name = "Dominikální fase"
            fund_abbr = "f. D 3 Dominikální fase"
        elif "a 3" in norm_comb or "stavovske rukopisy" in norm_comb or "zemske desky" in norm_comb:
            fund_name = "Stavovské rukopisy"
            fund_abbr = "f. A 3 Stavovské rukopisy"
        elif "e 7" in norm_comb or "velehrad" in norm_comb:
            fund_name = "Benediktini / Cisterciáci (E 7)"
            fund_abbr = "f. E 7"
        elif rtype in ("N", "O", "Z", "I") or "actapublica" in norm_comb or "matrik" in norm_comb or ids["book_signature"].startswith("kn."):
            fund_name = "Sbírka matrik Jihomoravského kraje"
            fund_abbr = "f. E 67 Sbírka matrik"

    elif arch == "soa-zamrsk":
        soka = _detect_soka_branch(norm_comb)
        if rtype == "S" or "scitani" in norm_comb or soka:
            archive_branch = soka or "SOkA Ústí nad Orlicí"
            if "zamberk" in norm_comb:
                fund_name = "Okresní úřad Žamberk"
                fund_abbr = "f. OÚ Žamberk"
            elif "usti nad orlici" in norm_comb:
                fund_name = "Okresní úřad Ústí nad Orlicí"
                fund_abbr = "f. OÚ Ústí nad Orlicí"
        else:
            archive_branch = "SOA v Hradci Králové"
            if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb or "aron" in norm_comb:
                fund_name = "Sbírka matrik Východočeského kraje"
                fund_abbr = "f. Sbírka matrik VČK"

    elif arch == "soa-plzen":
        soka = _detect_soka_branch(norm_comb)
        if rtype == "S" or "scitani" in norm_comb or soka:
            archive_branch = soka or "SOA v Plzni"
        else:
            archive_branch = "SOA v Plzni"
            if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb or "portafontium" in norm_comb:
                fund_name = "Sbírka matrik západních Čech"
                fund_abbr = "f. Sbírka matrik ZČK"

    elif arch == "soa-praha":
        archive_branch = _detect_soka_branch(norm_comb) or "SOA v Praze"
        if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb:
            fund_name = "Sbírka matrik Středočeského kraje"
            fund_abbr = "f. Sbírka matrik SČK"

    elif arch == "soa-trebon":
        archive_branch = _detect_soka_branch(norm_comb) or "SOA v Třeboni"
        if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb:
            fund_name = "Sbírka matrik Jihočeského kraje"
            fund_abbr = "f. Sbírka matrik JČK"

    elif arch == "soa-litomerice":
        archive_branch = _detect_soka_branch(norm_comb) or "SOA v Litoměřicích"
        if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb:
            fund_name = "Sbírka matrik Severočeského kraje"
            fund_abbr = "f. Sbírka matrik SČK (Litoměřice)"

    elif arch == "ahmp":
        archive_branch = "AHMP"
        if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb:
            fund_name = "Sbírka matrik AHMP"
            fund_abbr = "f. Sbírka matrik AHMP"

    elif arch == "amo-ostrava":
        archive_branch = "AMO"
        if rtype in ("N", "O", "Z", "I") or "matrik" in norm_comb:
            fund_name = "Sbírka matrik AMO"
            fund_abbr = "f. Sbírka matrik AMO"

    elif arch == "cuzk":
        archive_branch = "ÚAZK (ČÚZK)"
        if any(k in norm_comb for k in ("stabilni katastr", "cisarsky otisk", "cisarske povinne", "mor10")) or ids["book_signature"].startswith("MOR"):
            fund_name = "Stabilní katastr – císařské povinné otisky"
            fund_abbr = "f. Stabilní katastr"

    # Obecný fallback pro archive_branch a explicitní název fondu
    if not archive_branch:
        archive_branch = ARCHIVE_LABELS.get(arch, archive_code or "Neznámý archiv")
    if not fund_name:
        if m := re.search(r"\bfond\s+([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^\n,;()]{2,60})", combined, re.I):
            cand_f = m.group(1).strip(" .,:;")
            if cand_f:
                fund_name = cand_f
                fund_abbr = f"f. {cand_f}"

    return {
        "archive_branch": archive_branch,
        "fund_name": fund_name,
        "fund_abbr": fund_abbr,
        "nad_number": nad_number,
        "inv_no": ids["inv_no"],
        "ref_no": ids["ref_no"],
        "box_no": ids["box_no"],
        "book_signature": ids["book_signature"],
    }


def _short_unit_label(vol: dict[str, Any], parsed: dict[str, str]) -> str:
    """Vybere stručný popisný název svazku u gruntovnic/urbářů bez inv. č. nebo signatury."""
    raw = clean_volume_signature(str(vol.get("signature") or vol.get("title") or ""))
    if not raw:
        return ""
    norm = normalize_ascii(raw)
    if parsed.get("book_signature") and normalize_ascii(parsed["book_signature"]) in norm and len(raw) < 40:
        return ""
    # Odstraníme duplicitní prefixy archivu a fondu, aby citace nebyla zbytečně rozvláčná
    s = re.sub(r"^(?:ZAO\s+Olomouc|ZAO\s+Opava|SOkA\s+\w+|MZA\s+Brno)[,:\s]*", "", raw, flags=re.I).strip()
    s = re.sub(r"^\(?fond\s+[^,)]+\)?[,:\s]*", "", s, flags=re.I).strip()
    s = re.sub(r"\(\s*NAD\s*\d+[^)]*\)[,:\s]*", "", s, flags=re.I).strip()
    if len(s) > 85:
        s = s[:82].rstrip(" ,") + "…"
    return s.strip(" ,;.")


def format_archival_citation(
    vol: dict[str, Any],
    *,
    scan_index: int | None = None,
    page_label: str = "",
    include_nad: bool = False,
) -> str:
    """Sestaví standardní českou archivní citaci (Archiv, f. Zkrácený fond, inv. č., ref. č., kart., sign., sn.)."""
    places_raw = vol.get("places")
    if places_raw is None and vol.get("places_json"):
        try:
            places_raw = json.loads(vol["places_json"] or "[]")
        except Exception:
            places_raw = []
    parsed = parse_archival_citation_fields(
        str(vol.get("archive_code") or ""),
        svazek_text=str(vol.get("title") or ""),
        signature=str(vol.get("signature") or ""),
        title=str(vol.get("title") or ""),
        record_type=str(vol.get("record_type") or ""),
        places=places_raw if isinstance(places_raw, list) else [],
    )
    fields = {k: (str(vol.get(k) or "").strip() or parsed.get(k, "")) for k in CITATION_FIELDS}

    parts: list[str] = []
    if fields["archive_branch"]:
        parts.append(fields["archive_branch"])

    fund_part = fields["fund_abbr"] or (f"f. {fields['fund_name']}" if fields["fund_name"] else "")
    if fund_part:
        if include_nad and fields["nad_number"]:
            fund_part = f"{fund_part} (NAD {fields['nad_number']})"
        parts.append(fund_part)

    # U knih bez inv. č. a bez knižní signatury (např. benkovská gruntovnice / urbář) doplň stručný název knihy
    has_ids = any(fields[k] for k in ("inv_no", "ref_no", "book_signature"))
    if not has_ids:
        short_lbl = _short_unit_label(vol, fields)
        if short_lbl:
            parts.append(short_lbl)

    if fields["inv_no"]:
        parts.append(f"inv. č. {fields['inv_no']}")
    if fields["ref_no"]:
        parts.append(f"ref. č. {fields['ref_no']}")
    if fields["box_no"]:
        parts.append(fields["box_no"])
    if fields["book_signature"]:
        bsig = fields["book_signature"]
        if re.match(r"^(?:sign\.|kn\.|MOR)", bsig, re.I):
            parts.append(bsig)
        else:
            parts.append(f"sign. {bsig}")

    if not parts:
        fallback = clean_volume_signature(str(vol.get("signature") or vol.get("title") or vol.get("volume_uid") or ""))
        if fallback:
            parts.append(fallback)

    if page_label:
        parts.append(page_label.strip())
    if scan_index is not None:
        parts.append(f"sn. {scan_index}")
    return ", ".join(p for p in parts if p)
