"""Privacy & License Gate: ochrana živých osob, lhůt 100/75/30 let a podmínek archivů."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass

from .util import normalize_ascii

_MD_LOCAL_LINK_RE = re.compile(r"\[([^\]]+)\]\(file:///[^)]*\)?")
_RAW_LOCAL_PATH_RE = re.compile(r"(?:file:///[^\s)\"']+|(?<![a-zA-Z])[A-Za-z]:[\\/](?![\\/])[^\s)\"']*)")


def sanitize_public_text(text: str | None) -> str:
    """Odstraní lokální diskové odkazy (`file:///...`, `C:\\...`, `e:/...`) z veřejně exportovaných poznámek."""
    if not text:
        return ""
    cleaned = _MD_LOCAL_LINK_RE.sub(r"\1", str(text))
    cleaned = _RAW_LOCAL_PATH_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()

# Zákonné lhůty pro zveřejnění do commons/ a exporty pro archivy
PUBLIC_THRESHOLDS: dict[str, int] = {
    "N": 100,   # narození / křest
    "O": 75,    # sňatek
    "Z": 30,    # úmrtí / pohřeb (české matriční právo = 30 let)
    "I": 30,    # indexy / rejstříky
    "S": 90,    # sčítání lidu (1921 a starší jsou veřejné)
    "G": 75,    # gruntovní a pozemkové knihy
    "K": 75,    # katastr a mapy stabilního katastru
    "M": 75,    # historické mapy
    "C": 75,    # kroniky
    "L": 0,     # publikovaná historická literatura (pouze bibliografická citace)
    "J": 75,    # jiné archivní prameny
}

# Přísnější lhůta podle pravidel projektu pe-pan/matriky-index (Z = 75 let)
MATRIKY_INDEX_THRESHOLDS: dict[str, int] = {
    "N": 100,
    "O": 75,
    "Z": 75,
}

# Nearchivní nebo neveřejné typy zdrojů vyloučené z archivních/veřejných exportů
DEFAULT_EXCLUDED_EXPORT_ARCHIVES: set[str] = {"local", "farni", "soukrome"}


@dataclass
class PrivacyDecision:
    eligible: bool
    reason: str
    matriky_index_eligible: bool
    matriky_index_reason: str


def evaluate_public_eligibility(
    record_type: str | None,
    year: int | None,
    url: str | None = None,
    soukrome: bool = False,
    source_status: str = "doc",
    archiv_text: str = "",
    svazek_text: str = "",
    reference_year: int | None = None,
) -> PrivacyDecision:
    """Vyhodnotí, zda záznam smí opustit lokální DB do veřejného `commons/` a archivních exportů."""
    ref_year = reference_year or datetime.date.today().year
    rtype = (record_type or "J").strip().upper()[:1] or "J"
    st = normalize_ascii(source_status or "doc")
    arch_norm = normalize_ascii(f"{archiv_text} {svazek_text}")

    # 1) Soukromé nebo neověřené rodinné zdroje nikdy nejdou do veřejné vrstvy
    if soukrome:
        return PrivacyDecision(False, "soukromy_rodinny_pramen", False, "soukromy_rodinny_pramen")

    if st in ("fam", "mh", "unk"):
        return PrivacyDecision(False, f"zdroj_rodiny_nebo_ciziho_stromu:{st}", False, f"zdroj:{st}")

    # 2) Živé matriky na obecních/farních úřadech bez digitalizovaného archivního zdroje
    has_online_url = bool(url and "://" in url)
    is_live_office = any(k in arch_norm for k in ("meu ", "mestsky urad", "farni matrika", "farni urad", "matricni urad"))
    has_state_archive_ref = any(
        k in arch_norm
        for k in (
            "zao", "zemsky archiv", "soka", "mza", "moravsky zemsky", "soa ",
            "statni oblastni", "ahmp", "archiv mesta", "narodni archiv", "uazk", "cuzk",
            "opava", "brno", "zamrsk", "plzen", "trebon", "praha", "litomerice",
            "grundt und waisen", "lanove rejstriky", "rektifikacni akta",
        )
    ) or bool(re.search(r"\b(?:za|od|su|hr|bu|fr|cv)\s+[ivx]{1,5}\s+\d+", arch_norm))
    if is_live_office and not has_online_url:
        return PrivacyDecision(False, "ziva_matrika_bez_digitalizace", False, "ziva_matrika_bez_digitalizace")

    if not has_online_url and not has_state_archive_ref:
        return PrivacyDecision(False, "chybi_verejny_archivni_odkaz", False, "chybi_verejny_archivni_odkaz")

    # 3) Zákonné lhůty 100 / 75 / 30 let (a S <= 1921)
    threshold = PUBLIC_THRESHOLDS.get(rtype, 75)
    if rtype in ("N", "O", "Z") and year is None:
        return PrivacyDecision(False, "chybi_rok_zapisu_pro_overeni_lhuty", False, "chybi_rok")

    if year is not None:
        if rtype == "S" and year > 1921:
            return PrivacyDecision(False, f"scitani_po_1921:{year}", False, "neni_matrika")
        age = ref_year - int(year)
        if age < threshold:
            return PrivacyDecision(
                False,
                f"ochranna_lhuta_{rtype}:{year}_vs_{ref_year}_min_{threshold}let",
                False,
                f"lhuta_index_{rtype}",
            )

    # 4) Kontrola způsobilosti pro pe-pan/matriky-index (jen N/O/Z, lhůta 100/75/75)
    if rtype not in MATRIKY_INDEX_THRESHOLDS:
        idx_ok, idx_reason = False, f"druh_{rtype}_nepatri_do_indexu"
    elif not has_online_url:
        idx_ok, idx_reason = False, "chybi_url_portalu"
    else:
        idx_thr = MATRIKY_INDEX_THRESHOLDS[rtype]
        if year is not None and (ref_year - int(year)) < idx_thr:
            idx_ok, idx_reason = False, f"prisnejsi_lhuta_indexu_{rtype}:{idx_thr}let"
        else:
            idx_ok, idx_reason = True, "ok"

    return PrivacyDecision(True, "ok", idx_ok, idx_reason)
