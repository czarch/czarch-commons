"""Pomocné utility pro UTF-8, bezpečný zápis v Dropboxu, normalizaci jmen a parsování dat."""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Iterable


def ensure_utf8_stdio() -> None:
    """Nastaví UTF-8 kódování pro stdout a stderr na Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def safe_write_bytes(path: str | Path, data: bytes, retries: int = 5, delay: float = 0.15) -> Path:
    """Zapíše bajty atomicky přes dočasný soubor s retry smyčkou proti zámkům Dropboxu."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        last_err: Exception | None = None
        for attempt in range(retries):
            try:
                os.replace(tmp_path, target)
                return target
            except PermissionError as err:
                last_err = err
                time.sleep(delay * (attempt + 1))
        if last_err:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


def safe_write_text(path: str | Path, text: str, retries: int = 5, delay: float = 0.15) -> Path:
    """Zapíše UTF-8 text atomicky s odolností vůči WinError 5 z Dropboxu."""
    return safe_write_bytes(path, text.encode("utf-8"), retries=retries, delay=delay)


def normalize_ascii(text: str | None) -> str:
    """Odstraní diakritiku, převede na malá písmena a znormalizuje mezery."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", str(text))
    ascii_only = norm.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_only).strip().lower()


def slugify(text: str | None) -> str:
    """Vytvoří URL/souborový slug z libovolného textu."""
    cleaned = normalize_ascii(text)
    return re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-") or "neznamy"


def stable_hash(*parts: str, length: int = 16) -> str:
    """Vrátí deterministický SHA-256 prefix ze zadaných částí."""
    joined = "\x1f".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:length]


def normalize_settlement_name(name: str | None) -> str:
    """Sjednotí pravopis sledovaných osad a vyčistí mezery."""
    if not name:
        return ""
    s = re.sub(r"\s+", " ", str(name)).strip()
    # Vždy striktně Medelské (nikdy Nedelské, Nedelske ani Medelske)
    s = re.sub(r"\b[MN]edelsk[eé]\b", "Medelské", s, flags=re.IGNORECASE)
    s = re.sub(r"\bMedelsky\b", "Medelské", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDreih[oö]fen\b", "Medelské (Dreihöfen)", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDlouhomilov[eě]?\b", lambda m: m.group(0), s)
    return s


def normalize_place_text(text: str | None) -> str:
    """Opraví známé pravopisné varianty názvů osad v normalizovaných polích (ne v diplomatickém přepisu)."""
    if not text:
        return ""
    out = re.sub(r"\b[MN]edelsk[eé]\b", "Medelské", str(text), flags=re.IGNORECASE)
    return out


_MONTH_MAP: dict[str, int] = {
    # Čeština (1. a 2. pád)
    "leden": 1, "ledna": 1, "led": 1,
    "unor": 2, "unora": 2, "uno": 2,
    "brezen": 3, "brezna": 3, "bre": 3,
    "duben": 4, "dubna": 4, "dub": 4,
    "kveten": 5, "kvetna": 5, "kve": 5,
    "cerven": 6, "cervna": 6, "cer": 6,
    "cervenec": 7, "cervence": 7, "cvc": 7,
    "srpen": 8, "srpna": 8, "srp": 8,
    "zari": 9, "zar": 9,
    "rijen": 10, "rijna": 10, "rij": 10,
    "listopad": 11, "listopadu": 11, "lis": 11,
    "prosinec": 12, "prosince": 12, "pro": 12,
    # Němčina & Latina
    "januar": 1, "janner": 1, "jaenner": 1, "jan": 1, "ian": 1, "januarii": 1, "ianuarii": 1,
    "februar": 2, "feb": 2, "februarii": 2,
    "marz": 3, "maerz": 3, "martii": 3, "mar": 3,
    "april": 4, "aprilis": 4, "apr": 4,
    "mai": 5, "maii": 5, "maj": 5,
    "juni": 6, "junii": 6, "jun": 6, "iunii": 6,
    "juli": 7, "julii": 7, "jul": 7, "iulii": 7,
    "august": 8, "augusti": 8, "aug": 8,
    "september": 9, "septembris": 9, "sep": 9, "sept": 9, "7bris": 9,
    "oktober": 10, "october": 10, "octobris": 10, "okt": 10, "oct": 10, "8bris": 10,
    "november": 11, "novembris": 11, "nov": 11, "9bris": 11,
    "dezember": 12, "december": 12, "decembris": 12, "dez": 12, "dec": 12, "10bris": 12, "xbris": 12,
}

_ROMAN_MONTHS: dict[str, int] = {
    "I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6,
    "VII": 7, "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12,
}


def _valid_ymd(year: int, month: int, day: int) -> bool:
    return 1400 <= year <= 2030 and 1 <= month <= 12 and 1 <= day <= 31


def parse_historical_date(text: str | None) -> tuple[str | None, int | None]:
    """Rozpozná historické datum a vrátí (ISO YYYY-MM-DD nebo None, rok nebo None)."""
    if not text:
        return None, None
    s = str(text).strip()

    # 1) ISO YYYY-MM-DD
    if m := re.search(r"\b(1[4-9]\d{2}|20\d{2})-(\d{2})-(\d{2})\b", s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_ymd(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}", y

    # 2) DD. MM. YYYY (případně DD. ŘÍMSKÝ. YYYY)
    if m := re.search(r"\b(\d{1,2})\.\s*(\d{1,2})\.\s*(1[4-9]\d{2}|20\d{2})\b", s):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_ymd(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}", y

    if m := re.search(r"\b(\d{1,2})\.\s*([IVX]{1,4})\.?\s*(1[4-9]\d{2}|20\d{2})\b", s):
        d = int(m.group(1))
        mo = _ROMAN_MONTHS.get(m.group(2).upper(), 0)
        y = int(m.group(3))
        if _valid_ymd(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}", y

    # 3) Slovní měsíc: „7. dubna 1947“ nebo „1947 dne 7. dubna“ nebo „1879 3. / 4. Juni“
    norm_s = normalize_ascii(s)
    month_pat = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
    if m := re.search(rf"\b(\d{{1,2}})\.\s*(?:/\s*\d{{1,2}}\.\s*)?({month_pat})\b", norm_s):
        d = int(m.group(1))
        mo = _MONTH_MAP.get(m.group(2), 0)
        ym = re.search(r"\b(1[4-9]\d{2}|20\d{2})\b", norm_s)
        if ym and _valid_ymd(int(ym.group(1)), mo, d):
            y = int(ym.group(1))
            return f"{y:04d}-{mo:02d}-{d:02d}", y

    if m := re.search(rf"\b(1[4-9]\d{{2}}|20\d{{2}})\b.*?\b({month_pat})\s*(\d{{1,2}})\.", norm_s):
        y = int(m.group(1))
        mo = _MONTH_MAP.get(m.group(2), 0)
        d = int(m.group(3))
        if _valid_ymd(y, mo, d):
            return f"{y:04d}-{mo:02d}-{d:02d}", y

    # 4) Samotný rok nebo rozsah let (bere koncový rok jako horní mez pro lhůty)
    years = [int(y) for y in re.findall(r"(?<!\d)(1[4-9]\d{2}|20\d{2})(?!\d)", s)]
    if years:
        return None, years[-1]
    return None, None


def extract_year_range(text: str | None) -> tuple[int | None, int | None]:
    """Vytáhne rozsah let (od, do) z popisu svazku nebo textu."""
    if not text:
        return None, None
    s = str(text)
    if m := re.search(r"(?<!\d)(1[4-9]\d{2}|20\d{2})\s*[–-]\s*(1[4-9]\d{2}|20\d{2})(?!\d)", s):
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    years = [int(y) for y in re.findall(r"(?<!\d)(1[4-9]\d{2}|20\d{2})(?!\d)", s)]
    if not years:
        return None, None
    return min(years), max(years)


def extract_all_full_dates(text: str | None) -> list[str]:
    """Vytáhne všechna přesná data (DD. MM. YYYY / slovní) z textu v ISO tvaru YYYY-MM-DD."""
    if not text:
        return []
    s = str(text)
    found: list[str] = []

    for m in re.finditer(r"\b(\d{1,2})\.\s*(\d{1,2})\.\s*(1[4-9]\d{2}|20\d{2})\b", s):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_ymd(y, mo, d):
            found.append(f"{y:04d}-{mo:02d}-{d:02d}")

    for m in re.finditer(r"\b(\d{1,2})\.\s*([IVX]{1,4})\.?\s*(1[4-9]\d{2}|20\d{2})\b", s):
        d = int(m.group(1))
        mo = _ROMAN_MONTHS.get(m.group(2).upper(), 0)
        y = int(m.group(3))
        if _valid_ymd(y, mo, d):
            found.append(f"{y:04d}-{mo:02d}-{d:02d}")

    norm_s = normalize_ascii(s)
    month_pat = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
    for m in re.finditer(rf"\b(\d{{1,2}})\.\s*({month_pat})\s*(1[4-9]\d{{2}}|20\d{{2}})\b", norm_s):
        d = int(m.group(1))
        mo = _MONTH_MAP.get(m.group(2), 0)
        y = int(m.group(3))
        if _valid_ymd(y, mo, d):
            found.append(f"{y:04d}-{mo:02d}-{d:02d}")

    for m in re.finditer(r"\b(1[4-9]\d{2}|20\d{2})-(\d{2})-(\d{2})\b", s):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if _valid_ymd(y, mo, d):
            found.append(f"{y:04d}-{mo:02d}-{d:02d}")

    return list(dict.fromkeys(found))


def unique_preserve(items: Iterable[str]) -> list[str]:
    """Zachová pořadí unikátních neprázdných položek."""
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        val = (item or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out
