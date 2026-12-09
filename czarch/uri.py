"""Kanonické URI archivních svazků a snímků (`czarch:...`) + alias resolver napříč portály."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from .util import normalize_ascii, slugify, unique_preserve

ARCHIVE_LABELS: dict[str, str] = {
    "za-opava": "Zemský archiv v Opavě",
    "soa-zamrsk": "Státní oblastní archiv v Hradci Králové (Zámrsk)",
    "soa-plzen": "Státní oblastní archiv v Plzni",
    "soa-praha": "Státní oblastní archiv v Praze",
    "soa-trebon": "Státní oblastní archiv v Třeboni",
    "soa-litomerice": "Státní oblastní archiv v Litoměřicích",
    "mza-brno": "Moravský zemský archiv v Brně",
    "ahmp": "Archiv hlavního města Prahy",
    "amo-ostrava": "Archiv města Ostravy",
    "nacr": "Národní archiv",
    "cuzk": "Ústřední archiv zeměměřictví a katastru (ČÚZK)",
    "farni": "Farní / matriční úřad (offline)",
    "soukrome": "Soukromý / rodinný dokument",
}

PORTAL_BY_ARCHIVE: dict[str, str] = {
    "za-opava": "digi-archives",
    "soa-zamrsk": "aron",
    "soa-plzen": "portafontium",
    "soa-praha": "ebadatelna",
    "soa-trebon": "digi-ceskearchivy",
    "soa-litomerice": "digi-soalitomerice",
    "mza-brno": "actapublica",
    "ahmp": "pragapublica",
    "amo-ostrava": "badatelna-ostrava",
    "nacr": "digi-nacr",
    "cuzk": "archivnimapy-cuzk",
}

SDILENI_MAPA_ARCHIVE: dict[str, str] = {
    "za-opava": "za-opava",
    "soa-zamrsk": "soa-zamrsk",
    "soa-plzen": "soa-plzen",
    "soa-praha": "soa-praha",
    "soa-trebon": "soa-trebon",
    "soa-litomerice": "soa-litomerice",
    "mza-brno": "mza-brno",
    "ahmp": "ahmp",
    "nacr": "na",
}

SDILENI_INDEX_ARCHIVE: dict[str, str] = {
    "soa-plzen": "portafontium",
    "soa-praha": "soapraha",
    "ahmp": "ahmp",
    "soa-zamrsk": "vca",
    "mza-brno": "mza",
    "za-opava": "zaopava",
    "soa-trebon": "soatrebon",
    "nacr": "nacr",
    "cuzk": "cuzk",
}


@dataclass
class ParsedPortalRef:
    archive_code: str
    unit_id: str
    portal_id: str
    scan_index: int | None = None
    scan_uuid: str | None = None
    canonical_volume_uri: str = ""
    canonical_scan_uri: str | None = None
    aliases: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.canonical_volume_uri and self.archive_code and self.unit_id:
            self.canonical_volume_uri = f"czarch:{self.archive_code}:{self.unit_id}"
        if self.scan_index is not None and self.canonical_volume_uri and not self.canonical_scan_uri:
            self.canonical_scan_uri = f"{self.canonical_volume_uri}:sn:{self.scan_index}"


def normalize_uuid_or_vademecum(raw_id: str) -> str:
    """Normalizuje 32hex UUID na tvar s pomlčkami malými písmeny; dvojtečkové Vademecum ID zachová malými."""
    s = (raw_id or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{32}", s):
        return f"{s[:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:]}"
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s):
        return s
    return s


def canonical_volume_uri(archive_code: str, unit_id: str) -> str:
    return f"czarch:{archive_code}:{unit_id}"


def canonical_scan_uri(volume_uri: str, scan_index: int | str) -> str:
    return f"{volume_uri}:sn:{scan_index}"


def infer_archive_from_text(*texts: str) -> str:
    """Odhadne kód archivu z textového popisu archivu/svazku."""
    joined = normalize_ascii(" ".join(t for t in texts if t))
    if joined.startswith(("mza ", "moravsky zemsky archiv")):
        return "mza-brno"
    if any(k in joined for k in ("opava", "zao", "soka sumperk", "okresni urad zabreh", "okresni hejtmanstvi zabreh", "osp zabreh", "soka novy jicin", "soka prerov", "digi.archives.cz")):
        return "za-opava"
    if re.search(r"\b(?:za|od|su|hr|bu|fr|cv)\s+[ivx]{1,5}\s+\d+", joined):
        return "za-opava"
    if any(k in joined for k in ("zamrsk", "aron.vychodoceskearchivy", "hradec kralove", "pardubic", "ceske petrovice", "bohmisch petersdorf", "zamberk", "usti nad orlici", "soka usti nad orlici", "kraliky")):
        return "soa-zamrsk"
    if any(k in joined for k in ("plzen", "portafontium", "soap-pn", "soap-pj", "blovice", "nepomuk")):
        return "soa-plzen"
    if any(k in joined for k in ("ebadatelna", "soa praha", "stredocesk")):
        return "soa-praha"
    if any(k in joined for k in ("trebon", "ceskearchivy", "pelhrimov", "tabor")):
        return "soa-trebon"
    if any(k in joined for k in ("litomeric", "soalitomerice")):
        return "soa-litomerice"
    if any(k in joined for k in ("mza", "moravsky zemsky archiv", "actapublica", "brno")):
        return "mza-brno"
    if any(k in joined for k in ("ahmp", "archiv hl. m. prahy", "pragapublica")):
        return "ahmp"
    if any(k in joined for k in ("ostrava", "amo")):
        return "amo-ostrava"
    if any(k in joined for k in ("narodni archiv", "nacr", "policejni prihlask")):
        return "nacr"
    if any(k in joined for k in ("cuzk", "uazk", "stabilni katastr", "cisarsky otisk", "indikacni skic")):
        return "cuzk"
    if any(k in joined for k in ("farni urad", "matri", "meu ", "obecni urad")):
        return "farni"
    return "local"


def parse_portal_url(url: str | None) -> ParsedPortalRef | None:
    """Převede URL českých archivních portálů na kanonický identifikátor svazku a volitelně snímku."""
    if not url or "://" not in url:
        return None
    u = str(url).strip()
    parsed = urlparse(u)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    # 1) ZA Opava: digi.archives.cz / images.archives.cz
    if "digi.archives.cz" in host or "images.archives.cz" in host:
        scan_idx = None
        if "imageNumberSeparate" in qs and qs["imageNumberSeparate"][0].isdigit():
            scan_idx = int(qs["imageNumberSeparate"][0])
        if "myEntityUuid" in qs:
            uid = normalize_uuid_or_vademecum(qs["myEntityUuid"][0])
            return ParsedPortalRef("za-opava", uid, uid, scan_index=scan_idx)
        if "xid" in qs:
            uid = normalize_uuid_or_vademecum(qs["xid"][0])
            return ParsedPortalRef("za-opava", uid, uid, scan_index=scan_idx)
        if m := re.search(r"/da/(?:permalink|entityDetail)/([0-9a-fA-F:-]{20,})(?:/([0-9a-fA-F-]{32,36}))?", path):
            uid = normalize_uuid_or_vademecum(m.group(1))
            scan_uuid = normalize_uuid_or_vademecum(m.group(2)) if m.group(2) else None
            return ParsedPortalRef("za-opava", uid, uid, scan_index=scan_idx, scan_uuid=scan_uuid)
        if m := re.search(r"/da/showZoomify/([0-9a-fA-F:-]{20,})/([0-9a-fA-F-]+)", path):
            uid = normalize_uuid_or_vademecum(m.group(1))
            return ParsedPortalRef("za-opava", uid, uid, scan_uuid=normalize_uuid_or_vademecum(m.group(2)))

    # 2) ARON (SOA Zámrsk)
    if "aron.vychodoceskearchivy.cz" in host:
        if m := re.search(r"/apu/([0-9a-fA-F-]{32,36})", path):
            uid = normalize_uuid_or_vademecum(m.group(1))
            return ParsedPortalRef("soa-zamrsk", uid, uid)

    # 3) Porta fontium (SOA Plzeň)
    if "portafontium.eu" in host:
        if m := re.search(r"/register/soap-[a-z]+/([a-z0-9-]+)", path, re.I):
            pid = m.group(1).lower()
            return ParsedPortalRef("soa-plzen", pid, pid)
        if m := re.search(r"/iipimage/\d+/([a-z0-9-]+)_(\d+)", path, re.I):
            pid = m.group(1).lower()
            return ParsedPortalRef("soa-plzen", pid, pid)
        if m := re.search(r"/census/([a-z0-9-]+/\d{4}/[a-z0-9-]+)", path, re.I):
            pid = "census-" + m.group(1).lower().replace("/", "-")
            return ParsedPortalRef("soa-plzen", pid, pid)

    # 4) eBadatelna (SOA Praha)
    if "ebadatelna.soapraha.cz" in host:
        if m := re.search(r"/d/(\d+)(?:/(\d+))?", path):
            pid = m.group(1)
            s_idx = int(m.group(2)) if m.group(2) else None
            return ParsedPortalRef("soa-praha", pid, pid, scan_index=s_idx)
        if m := re.search(r"/pages/MatrikaPage/matrikaId/(\d+)", path):
            pid = m.group(1)
            return ParsedPortalRef("soa-praha", pid, pid)
        if m := re.search(r"/pages/ArchivaliePage/archivalieId/(\d+)", path):
            pid = f"a-{m.group(1)}"
            return ParsedPortalRef("soa-praha", pid, pid)

    # 5) SOA Třeboň
    if "digi.ceskearchivy.cz" in host:
        scan_idx = int(qs["page"][0]) if "page" in qs and qs["page"][0].isdigit() else None
        if "id" in qs and qs["id"][0].isdigit():
            pid = qs["id"][0]
            return ParsedPortalRef("soa-trebon", pid, pid, scan_index=scan_idx)
        if m := re.search(r"^/(\d+)(?:/(\d+))?", path):
            pid = m.group(1)
            s_idx = int(m.group(2)) if m.group(2) else scan_idx
            return ParsedPortalRef("soa-trebon", pid, pid, scan_index=s_idx)

    # 6) SOA Litoměřice
    if "digi.soalitomerice.cz" in host:
        if "xid" in qs:
            uid = normalize_uuid_or_vademecum(qs["xid"][0])
            return ParsedPortalRef("soa-litomerice", uid, uid)

    # 7) MZA Brno (Acta Publica + MZA ARON + Sčítání)
    if "mza.cz" in host or "actapublica.eu" in host:
        if m := re.search(r"/matrika/detail/(\d+)(?:/(\d+))?", path):
            pid = m.group(1)
            s_idx = int(m.group(2)) if m.group(2) else None
            return ParsedPortalRef("mza-brno", pid, pid, scan_index=s_idx)
        if m := re.search(r"/scitacioperaty/digisada/detail/(\d+)(?:/(\d+))?", path):
            pid = m.group(1)
            s_idx = int(m.group(2)) if m.group(2) else None
            return ParsedPortalRef("mza-brno", pid, pid, scan_index=s_idx)
        if m := re.search(r"/aron/apu/([0-9a-fA-F-]{32,36})", path):
            uid = normalize_uuid_or_vademecum(m.group(1))
            return ParsedPortalRef("mza-brno", uid, uid)
        if m := re.search(r"Deepzoom=.*?B(\d+)-(\d+)\.jp2", u, re.I):
            pid = f"b{m.group(1)}"
            s_idx = int(m.group(2)) // 10 + 1
            return ParsedPortalRef("mza-brno", pid, pid, scan_index=s_idx)

    # 8) AHMP Praha
    if "ahmp.cz" in host:
        scan_idx = int(qs["scan"][0]) if "scan" in qs and qs["scan"][0].isdigit() else None
        if "xid" in qs:
            raw = re.sub(r"[^0-9a-fA-F]", "", qs["xid"][0]).upper()
            return ParsedPortalRef("ahmp", raw, raw, scan_index=scan_idx)

    # 9) Archiv města Ostravy
    if "badatelna.ostrava.cz" in host:
        if "xid" in qs:
            uid = normalize_uuid_or_vademecum(qs["xid"][0])
            return ParsedPortalRef("amo-ostrava", uid, uid)

    # 10) Národní archiv
    if "digi.nacr.cz" in host or "badatelna.eu" in host:
        if "ref" in qs:
            karton = qs.get("karton", [""])[0]
            folium = qs.get("folium", [""])[0]
            pid = slugify(f"{qs['ref'][0]}-{karton}")
            s_idx = int(folium) if folium.isdigit() else None
            return ParsedPortalRef("nacr", pid, pid, scan_index=s_idx)

    # 11) ČÚZK Archiv map
    if "cuzk.gov.cz" in host or "cuzk.cz" in host:
        pid = slugify(path or "cuzk")
        return ParsedPortalRef("cuzk", pid, pid)

    # 12) zayt.org (židovské matriky a familianti NA)
    if "zayt.org" in host:
        if m := re.search(r"/collections/[^/]+/([a-z0-9-]+)", path, re.I):
            pid = m.group(1).lower()
            return ParsedPortalRef("nacr", pid, pid)

    return None


def extract_signature_aliases(
    archiv_text: str = "",
    svazek_text: str = "",
    scan_filename: str = "",
    url: str = "",
    settlement: str = "",
    year: int | None = None,
    record_type: str | None = None,
) -> list[str]:
    """Extrahuje kanonické alias klíče (signatury, inv. č., knihy, sčítání) pro párování svazků napříč projekty."""
    aliases: list[str] = []
    combined = " ".join(x for x in (archiv_text, svazek_text, scan_filename) if x)
    norm_comb = normalize_ascii(combined)
    parsed = parse_portal_url(url)
    arch = parsed.archive_code if parsed else infer_archive_from_text(archiv_text, svazek_text, url)

    if parsed:
        aliases.append(f"url:{parsed.archive_code}:{parsed.unit_id}")

    # Signatura ZAO Opava (např. Zá II 10, ZÁ II 7, Od XI 22, Šu III 3, Hr II 14, Bu XVI 19, Fr II 12)
    sig_pat = re.compile(
        r"(?:sign\.?\s*)?\b(za|od|su|hr|bu|fr|cv|op|br|vi|kr|nj|os)\s+([ivx]{1,5})\s+(\d+[a-z]?)\b",
        re.I,
    )
    for m in sig_pat.finditer(norm_comb):
        sig_slug = f"{m.group(1).lower()}-{m.group(2).lower()}-{m.group(3).lower()}"
        aliases.append(f"sig:{arch}:{sig_slug}")
        if arch != "za-opava":
            aliases.append(f"sig:za-opava:{sig_slug}")

    # Inventární číslo (inv. č. 14834, inv. 642, inv_c_1863, inv_c_11248)
    for m in re.finditer(r"\b(?:inv\.?\s*(?:c\.?|cis\.?)?|inv_c_)\s*(\d{2,6})\b", norm_comb):
        inv_num = m.group(1)
        aliases.append(f"inv:{arch}:{inv_num}")
        if arch == "local":
            aliases.append(f"inv:za-opava:{inv_num}")

    # MZA číslo knihy (kn. 16170, kniha 16183)
    for m in re.finditer(r"\bkn(?:iha)?\.?\s*(\d{4,6}[a-z]?)\b", norm_comb):
        aliases.append(f"book:{arch}:{m.group(1).lower()}")

    # MZA lánové rejstříky / rektifikační akta (D 1 sign. 141, D 2 sign. 141)
    if m := re.search(r"\bfond\s+d\s*([12])\b.*?\bsign\.?\s*(\d+(?:-\d+)?)", norm_comb):
        aliases.append(f"mza-d{m.group(1)}:sign-{m.group(2)}")

    # Signatury ARON / SOA Zámrsk (např. sign. 23-1, sign. 23-8990, sign. 6376, sign. 8272)
    if arch == "soa-zamrsk" or "aron" in norm_comb or "ceske petrovice" in norm_comb:
        for m in re.finditer(r"\bsign\.?\s*(\d{1,3}-\d{1,5}|\d{4,5})\b", norm_comb):
            aliases.append(f"sig:soa-zamrsk:{m.group(1).lower()}")

    # Sčítací operáty podle roku a sčítacího obvodu
    is_census = record_type == "S" or "scitani" in norm_comb or "scitaci" in norm_comb
    if is_census:
        y = year
        if not y:
            ym = re.search(r"\b(1857|1869|1880|1890|1900|1910|1921)\b", norm_comb)
            if ym:
                y = int(ym.group(1))
        sett = normalize_ascii(settlement)
        if not sett:
            for cand in ("dlouhomilov", "medelske", "benkov", "ceske petrovice", "bohmisch petersdorf", "lestina", "hulvaky", "spalov", "neurazy", "polanka"):
                if cand in norm_comb:
                    sett = cand
                    break
        if y and sett:
            # V letech 1900, 1910 a 1921 tvořila osada Medelské jeden sčítací svazek s Dlouhomilovem
            if sett in ("dlouhomilov", "medelske"):
                census_unit = "dlouhomilov"
            elif sett in ("ceske petrovice", "bohmisch petersdorf"):
                census_unit = "ceske-petrovice"
            else:
                census_unit = slugify(sett)
            aliases.append(f"census:{y}:{census_unit}")

    # Podpisy gruntovních knih Benkova / Dlouhomilova / Zábřeha
    if "grundt und waisen register" in norm_comb or ("bencka" in norm_comb and "1617" in norm_comb):
        aliases.append("grunt:benkov:1617-1879")
    if "velkostatek zabreh" in norm_comb and "164" in norm_comb:
        aliases.append("inv:za-opava:nad1549-inv164")

    return unique_preserve(aliases)
