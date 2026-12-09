"""Lokální SQLite + FTS5 databáze projektu czarch a správa aliasů svazků."""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

from .citations import CITATION_FIELDS, clean_volume_signature, parse_archival_citation_fields
from .uri import (
    canonical_scan_uri,
    canonical_volume_uri,
    extract_signature_aliases,
    infer_archive_from_text,
    parse_portal_url,
)
from .util import normalize_ascii, normalize_settlement_name, slugify, stable_hash


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


SCHEMA_SQL = """
PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS volumes (
    volume_uid TEXT PRIMARY KEY,
    archive_code TEXT NOT NULL,
    portal TEXT DEFAULT '',
    portal_id TEXT DEFAULT '',
    url TEXT DEFAULT '',
    signature TEXT DEFAULT '',
    title TEXT DEFAULT '',
    places_json TEXT DEFAULT '[]',
    records_json TEXT DEFAULT '{}',
    scan_count INTEGER,
    order_type TEXT DEFAULT '',
    archive_branch TEXT DEFAULT '',
    fund_name TEXT DEFAULT '',
    fund_abbr TEXT DEFAULT '',
    nad_number TEXT DEFAULT '',
    inv_no TEXT DEFAULT '',
    ref_no TEXT DEFAULT '',
    box_no TEXT DEFAULT '',
    book_signature TEXT DEFAULT '',
    notes_json TEXT DEFAULT '[]',
    is_public_eligible INTEGER DEFAULT 1,
    privacy_reason TEXT DEFAULT 'ok',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS volume_aliases (
    alias_key TEXT PRIMARY KEY,
    volume_uid TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_volume_aliases_uid ON volume_aliases(volume_uid);

CREATE TABLE IF NOT EXISTS landmarks (
    landmark_id TEXT PRIMARY KEY,
    volume_uid TEXT NOT NULL,
    scan_index INTEGER,
    scan_end INTEGER,
    landmark_type TEXT NOT NULL,
    record_type TEXT DEFAULT '',
    year_from INTEGER,
    year_to INTEGER,
    place TEXT DEFAULT '',
    house_number TEXT DEFAULT '',
    letters TEXT DEFAULT '',
    page_label TEXT DEFAULT '',
    note TEXT DEFAULT '',
    source_project TEXT DEFAULT '',
    tier TEXT DEFAULT 'T0',
    is_public_eligible INTEGER DEFAULT 1,
    data_license TEXT DEFAULT 'CC0-1.0',
    attribution TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_landmarks_vol ON landmarks(volume_uid);

CREATE TABLE IF NOT EXISTS scans (
    scan_uid TEXT PRIMARY KEY,
    volume_uid TEXT NOT NULL,
    scan_index INTEGER,
    scan_label TEXT DEFAULT '',
    scan_uuid TEXT DEFAULT '',
    permalink TEXT DEFAULT '',
    image_width INTEGER,
    image_height INTEGER,
    image_sha256 TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scans_vol ON scans(volume_uid);

CREATE TABLE IF NOT EXISTS readings (
    reading_id TEXT PRIMARY KEY,
    entry_uid TEXT NOT NULL,
    volume_uid TEXT NOT NULL,
    scan_uid TEXT NOT NULL,
    scan_index INTEGER,
    source_project TEXT NOT NULL,
    source_adapter TEXT NOT NULL,
    source_record_key TEXT NOT NULL,
    model_id TEXT DEFAULT '',
    read_method TEXT DEFAULT '',
    record_type TEXT NOT NULL,
    event_date_raw TEXT DEFAULT '',
    event_date_iso TEXT,
    event_year INTEGER,
    settlement TEXT DEFAULT '',
    house_number TEXT DEFAULT '',
    title TEXT DEFAULT '',
    orig_text TEXT DEFAULT '',
    cs_text TEXT DEFAULT '',
    summary_text TEXT DEFAULT '',
    structured_json TEXT DEFAULT '{}',
    crop_box_json TEXT,
    row_boxes_json TEXT,
    source_status TEXT DEFAULT 'doc',
    uncertainty_flags_json TEXT DEFAULT '[]',
    q_score REAL DEFAULT 0.5,
    tier TEXT DEFAULT 'T1',
    local_preview_path TEXT DEFAULT '',
    permalink TEXT DEFAULT '',
    is_public_eligible INTEGER DEFAULT 1,
    privacy_reason TEXT DEFAULT 'ok',
    matriky_index_eligible INTEGER DEFAULT 0,
    data_license TEXT DEFAULT 'CC0-1.0',
    attribution TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readings_scan ON readings(scan_uid);
CREATE INDEX IF NOT EXISTS idx_readings_vol ON readings(volume_uid);
CREATE INDEX IF NOT EXISTS idx_readings_entry ON readings(entry_uid);

CREATE TABLE IF NOT EXISTS consensus_entries (
    entry_uid TEXT PRIMARY KEY,
    volume_uid TEXT NOT NULL,
    scan_uid TEXT NOT NULL,
    scan_index INTEGER,
    record_type TEXT NOT NULL,
    event_date_iso TEXT,
    event_year INTEGER,
    settlement TEXT DEFAULT '',
    house_number TEXT DEFAULT '',
    title TEXT DEFAULT '',
    merged_orig TEXT DEFAULT '',
    merged_cs TEXT DEFAULT '',
    merged_summary TEXT DEFAULT '',
    persons_json TEXT DEFAULT '[]',
    crop_box_json TEXT,
    row_boxes_json TEXT,
    reading_count INTEGER DEFAULT 1,
    distinct_projects INTEGER DEFAULT 1,
    agreement_score REAL DEFAULT 1.0,
    final_q_score REAL DEFAULT 0.5,
    final_tier TEXT DEFAULT 'T1',
    has_dispute INTEGER DEFAULT 0,
    dispute_details_json TEXT DEFAULT '{}',
    triangulation_links_json TEXT DEFAULT '[]',
    t2_reason TEXT DEFAULT '',
    model_diversity INTEGER DEFAULT 1,
    permalink TEXT DEFAULT '',
    is_public_eligible INTEGER DEFAULT 1,
    privacy_reason TEXT DEFAULT 'ok',
    matriky_index_eligible INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consensus_vol ON consensus_entries(volume_uid);
CREATE INDEX IF NOT EXISTS idx_consensus_scan ON consensus_entries(scan_uid);
CREATE INDEX IF NOT EXISTS idx_consensus_dispute ON consensus_entries(has_dispute);
CREATE INDEX IF NOT EXISTS idx_consensus_tier ON consensus_entries(final_tier);

CREATE TABLE IF NOT EXISTS verifications (
    verification_id TEXT PRIMARY KEY,
    entry_uid TEXT NOT NULL,
    volume_uid TEXT NOT NULL,
    scan_uid TEXT NOT NULL,
    target_tier TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    chosen_orig TEXT DEFAULT '',
    chosen_cs TEXT DEFAULT '',
    chosen_summary TEXT DEFAULT '',
    note TEXT DEFAULT '',
    verified_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verif_entry ON verifications(entry_uid);

CREATE TABLE IF NOT EXISTS reading_splits (
    reading_id TEXT PRIMARY KEY,
    split_group TEXT NOT NULL,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS privacy_overrides (
    entry_uid TEXT PRIMARY KEY,
    force_private INTEGER NOT NULL DEFAULT 1,
    reason TEXT DEFAULT 'rucne_soukrome',
    updated_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS fts_entries USING fts5(
    entry_uid UNINDEXED,
    volume_uid UNINDEXED,
    scan_uid UNINDEXED,
    settlement,
    house_number,
    title,
    merged_orig,
    merged_cs,
    merged_summary,
    persons_text,
    tokenize='unicode61 remove_diacritics 2'
);
"""


class CzarchDB:
    """Správce lokální SQLite + FTS5 databáze projektu czarch."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if str(self.db_path) != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
        self.conn.executescript(SCHEMA_SQL)
        self._ensure_migrations()
        self.conn.commit()

    def _ensure_migrations(self) -> None:
        """Bezpečně doplní nové sloupce do již existující databáze."""
        cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(consensus_entries)").fetchall()}
        if "t2_reason" not in cols:
            self.conn.execute("ALTER TABLE consensus_entries ADD COLUMN t2_reason TEXT DEFAULT ''")
        if "model_diversity" not in cols:
            self.conn.execute("ALTER TABLE consensus_entries ADD COLUMN model_diversity INTEGER DEFAULT 1")
        vol_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(volumes)").fetchall()}
        for cname in CITATION_FIELDS:
            if cname not in vol_cols:
                self.conn.execute(f"ALTER TABLE volumes ADD COLUMN {cname} TEXT DEFAULT ''")
        for tbl in ("landmarks", "readings"):
            tcols = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if "data_license" not in tcols:
                self.conn.execute(f"ALTER TABLE {tbl} ADD COLUMN data_license TEXT DEFAULT 'CC0-1.0'")
            if "attribution" not in tcols:
                self.conn.execute(f"ALTER TABLE {tbl} ADD COLUMN attribution TEXT DEFAULT ''")

    def close(self) -> None:
        self.conn.close()

    def _merge_volume_uid(self, old_uid: str, new_uid: str) -> None:
        """Sloučí syntetické nebo starší ID svazku pod nové kanonické ID s URL portálu."""
        if not old_uid or not new_uid or old_uid == new_uid:
            return
        cur = self.conn.cursor()
        old_row = cur.execute("SELECT * FROM volumes WHERE volume_uid = ?", (old_uid,)).fetchone()
        new_row = cur.execute("SELECT * FROM volumes WHERE volume_uid = ?", (new_uid,)).fetchone()

        if old_row and new_row:
            old_places = json.loads(old_row["places_json"] or "[]")
            new_places = json.loads(new_row["places_json"] or "[]")
            merged_places = list(dict.fromkeys([*new_places, *old_places]))
            old_rec = json.loads(old_row["records_json"] or "{}")
            new_rec = json.loads(new_row["records_json"] or "{}")
            merged_rec = {**old_rec, **new_rec}
            old_notes = json.loads(old_row["notes_json"] or "[]")
            new_notes = json.loads(new_row["notes_json"] or "[]")
            merged_notes = list(dict.fromkeys([*new_notes, *old_notes]))
            cur.execute(
                """UPDATE volumes SET
                   places_json = ?, records_json = ?, notes_json = ?,
                   signature = COALESCE(NULLIF(signature, ''), ?),
                   title = COALESCE(NULLIF(title, ''), ?),
                   scan_count = COALESCE(scan_count, ?),
                   archive_branch = COALESCE(NULLIF(archive_branch, ''), ?),
                   fund_name = COALESCE(NULLIF(fund_name, ''), ?),
                   fund_abbr = COALESCE(NULLIF(fund_abbr, ''), ?),
                   nad_number = COALESCE(NULLIF(nad_number, ''), ?),
                   inv_no = COALESCE(NULLIF(inv_no, ''), ?),
                   ref_no = COALESCE(NULLIF(ref_no, ''), ?),
                   box_no = COALESCE(NULLIF(box_no, ''), ?),
                   book_signature = COALESCE(NULLIF(book_signature, ''), ?),
                   is_public_eligible = MAX(is_public_eligible, ?),
                   updated_at = ?
                   WHERE volume_uid = ?""",
                (
                    json.dumps(merged_places, ensure_ascii=False),
                    json.dumps(merged_rec, ensure_ascii=False),
                    json.dumps(merged_notes, ensure_ascii=False),
                    old_row["signature"],
                    old_row["title"],
                    old_row["scan_count"],
                    old_row["archive_branch"],
                    old_row["fund_name"],
                    old_row["fund_abbr"],
                    old_row["nad_number"],
                    old_row["inv_no"],
                    old_row["ref_no"],
                    old_row["box_no"],
                    old_row["book_signature"],
                    old_row["is_public_eligible"],
                    _utcnow(),
                    new_uid,
                ),
            )
            cur.execute("DELETE FROM volumes WHERE volume_uid = ?", (old_uid,))
        elif old_row and not new_row:
            new_arch = new_uid.split(":")[1] if new_uid.startswith("czarch:") and len(new_uid.split(":")) >= 3 else old_row["archive_code"]
            cur.execute("UPDATE volumes SET volume_uid = ?, archive_code = ? WHERE volume_uid = ?", (new_uid, new_arch, old_uid))

        # Aktualizace navázaných tabulek včetně scan_uid prefixu
        cur.execute("UPDATE OR IGNORE volume_aliases SET volume_uid = ? WHERE volume_uid = ?", (new_uid, old_uid))
        cur.execute("UPDATE landmarks SET volume_uid = ? WHERE volume_uid = ?", (new_uid, old_uid))

        old_prefix = old_uid + ":sn:"
        new_prefix = new_uid + ":sn:"
        for row in cur.execute("SELECT scan_uid FROM scans WHERE volume_uid = ?", (old_uid,)).fetchall():
            old_suid = row["scan_uid"]
            new_suid = new_prefix + old_suid[len(old_prefix):] if old_suid.startswith(old_prefix) else old_suid
            existing_new = cur.execute("SELECT 1 FROM scans WHERE scan_uid = ?", (new_suid,)).fetchone()
            if existing_new:
                cur.execute("DELETE FROM scans WHERE scan_uid = ?", (old_suid,))
            else:
                cur.execute("UPDATE scans SET scan_uid = ?, volume_uid = ? WHERE scan_uid = ?", (new_suid, new_uid, old_suid))

        for table in ("readings", "consensus_entries", "verifications"):
            for row in cur.execute(f"SELECT rowid, scan_uid FROM {table} WHERE volume_uid = ?", (old_uid,)).fetchall():
                old_suid = row["scan_uid"]
                new_suid = new_prefix + old_suid[len(old_prefix):] if old_suid.startswith(old_prefix) else old_suid
                cur.execute(
                    f"UPDATE {table} SET volume_uid = ?, scan_uid = ? WHERE rowid = ?",
                    (new_uid, new_suid, row["rowid"]),
                )
        self.conn.commit()

    def resolve_or_register_volume(
        self,
        *,
        archiv_text: str = "",
        svazek_text: str = "",
        url: str = "",
        signature: str = "",
        places: list[str] | None = None,
        records: dict[str, str] | None = None,
        scan_count: int | None = None,
        order_type: str = "",
        notes: list[str] | None = None,
        scan_filename: str = "",
        settlement: str = "",
        year: int | None = None,
        record_type: str | None = None,
        is_public_eligible: int = 1,
        privacy_reason: str = "ok",
        explicit_volume_uid: str = "",
        archive_branch: str = "",
        fund_name: str = "",
        fund_abbr: str = "",
        nad_number: str = "",
        inv_no: str = "",
        ref_no: str = "",
        box_no: str = "",
        book_signature: str = "",
    ) -> str:
        """Vyhledá nebo založí kanonický svazek a sjednotí aliasy napříč projekty."""
        parsed = parse_portal_url(url)
        aliases = extract_signature_aliases(
            archiv_text=archiv_text,
            svazek_text=f"{svazek_text} {signature}",
            scan_filename=scan_filename,
            url=url,
            settlement=settlement,
            year=year,
            record_type=record_type,
        )
        cur = self.conn.cursor()

        if explicit_volume_uid:
            candidate_uid = explicit_volume_uid
            arch_code = candidate_uid.split(":")[1] if ":" in candidate_uid else infer_archive_from_text(archiv_text, svazek_text, url)
            portal_id = candidate_uid.split(":", 2)[2] if candidate_uid.count(":") >= 2 else ""
            has_portal_url = bool(parsed)
        elif parsed:
            candidate_uid = parsed.canonical_volume_uri
            arch_code = parsed.archive_code
            portal_id = parsed.portal_id
            has_portal_url = True
        else:
            arch_code = infer_archive_from_text(archiv_text, svazek_text, url)
            if aliases:
                primary_alias = aliases[0]
                portal_id = slugify(primary_alias.replace(":", "-"))
            else:
                portal_id = slugify(signature or svazek_text or archiv_text or "neznamy-svazek")[:60]
            candidate_uid = canonical_volume_uri(arch_code, portal_id)
            has_portal_url = False

        # Hledej shodu podle aliasů
        matched_uids: list[str] = []
        for ak in aliases:
            row = cur.execute("SELECT volume_uid FROM volume_aliases WHERE alias_key = ?", (ak,)).fetchone()
            if row and row["volume_uid"] not in matched_uids:
                matched_uids.append(row["volume_uid"])

        if has_portal_url:
            # Kanonická URI z URL má vždy přednost před syntetickým ID ze signatury
            volume_uid = candidate_uid
            for old_uid in matched_uids:
                if old_uid != volume_uid:
                    old_row = cur.execute("SELECT url FROM volumes WHERE volume_uid = ?", (old_uid,)).fetchone()
                    if not old_row or not (old_row["url"] or "").strip():
                        self._merge_volume_uid(old_uid, volume_uid)
        elif matched_uids:
            # Preferuj již existující záznam, který má URL
            preferred = matched_uids[0]
            for uid in matched_uids:
                r = cur.execute("SELECT url FROM volumes WHERE volume_uid = ?", (uid,)).fetchone()
                if r and (r["url"] or "").strip():
                    preferred = uid
                    break
            volume_uid = preferred
        else:
            volume_uid = candidate_uid

        clean_places = [normalize_settlement_name(p) for p in (places or []) if p]
        cleaned_sig = clean_volume_signature(signature)
        cleaned_title = clean_volume_signature(svazek_text)
        uid_arch = volume_uid.split(":")[1] if volume_uid.startswith("czarch:") and len(volume_uid.split(":")) >= 3 else ""
        eff_arch = uid_arch if uid_arch and uid_arch != "local" else arch_code
        parsed_cit = parse_archival_citation_fields(
            eff_arch,
            archiv_text=archiv_text,
            svazek_text=cleaned_title,
            signature=cleaned_sig,
            title=cleaned_title,
            record_type=record_type or "",
            places=clean_places,
            scan_filename=scan_filename,
        )
        cit_vals = {
            "archive_branch": (archive_branch or "").strip() or parsed_cit["archive_branch"],
            "fund_name": (fund_name or "").strip() or parsed_cit["fund_name"],
            "fund_abbr": (fund_abbr or "").strip() or parsed_cit["fund_abbr"],
            "nad_number": (nad_number or "").strip() or parsed_cit["nad_number"],
            "inv_no": (inv_no or "").strip() or parsed_cit["inv_no"],
            "ref_no": (ref_no or "").strip() or parsed_cit["ref_no"],
            "box_no": (box_no or "").strip() or parsed_cit["box_no"],
            "book_signature": (book_signature or "").strip() or parsed_cit["book_signature"],
        }
        existing = cur.execute("SELECT * FROM volumes WHERE volume_uid = ?", (volume_uid,)).fetchone()
        if existing:
            prev_places = json.loads(existing["places_json"] or "[]")
            merged_places = list(dict.fromkeys([*prev_places, *clean_places]))
            prev_records = json.loads(existing["records_json"] or "{}")
            merged_records = {**prev_records, **(records or {})}
            prev_notes = json.loads(existing["notes_json"] or "[]")
            merged_notes = list(dict.fromkeys([*prev_notes, *(notes or [])]))
            resolved_arch = uid_arch if uid_arch and uid_arch != "local" else (arch_code if arch_code != "local" else existing["archive_code"])
            cur.execute(
                """UPDATE volumes SET
                   archive_code = ?,
                   portal = COALESCE(NULLIF(portal, ''), ?),
                   portal_id = COALESCE(NULLIF(portal_id, ''), ?),
                   url = COALESCE(NULLIF(url, ''), ?),
                   signature = COALESCE(NULLIF(signature, ''), ?),
                   title = CASE WHEN length(?) > length(title) THEN ? ELSE title END,
                   places_json = ?,
                   records_json = ?,
                   scan_count = COALESCE(scan_count, ?),
                   order_type = COALESCE(NULLIF(order_type, ''), ?),
                   archive_branch = COALESCE(NULLIF(?, ''), archive_branch),
                   fund_name = COALESCE(NULLIF(?, ''), fund_name),
                   fund_abbr = COALESCE(NULLIF(?, ''), fund_abbr),
                   nad_number = COALESCE(NULLIF(?, ''), nad_number),
                   inv_no = COALESCE(NULLIF(?, ''), inv_no),
                   ref_no = COALESCE(NULLIF(?, ''), ref_no),
                   box_no = COALESCE(NULLIF(?, ''), box_no),
                   book_signature = COALESCE(NULLIF(?, ''), book_signature),
                   notes_json = ?,
                   is_public_eligible = MAX(is_public_eligible, ?),
                   privacy_reason = CASE WHEN MAX(is_public_eligible, ?) = 1 THEN 'ok' ELSE privacy_reason END,
                   updated_at = ?
                   WHERE volume_uid = ?""",
                (
                    resolved_arch,
                    parsed.archive_code if parsed else "",
                    portal_id,
                    url or "",
                    cleaned_sig or "",
                    cleaned_title or "",
                    cleaned_title or "",
                    json.dumps(merged_places, ensure_ascii=False),
                    json.dumps(merged_records, ensure_ascii=False),
                    scan_count,
                    order_type or "",
                    cit_vals["archive_branch"],
                    cit_vals["fund_name"],
                    cit_vals["fund_abbr"],
                    cit_vals["nad_number"],
                    cit_vals["inv_no"],
                    cit_vals["ref_no"],
                    cit_vals["box_no"],
                    cit_vals["book_signature"],
                    json.dumps(merged_notes, ensure_ascii=False),
                    is_public_eligible,
                    is_public_eligible,
                    _utcnow(),
                    volume_uid,
                ),
            )
        else:
            cur.execute(
                """INSERT INTO volumes (
                    volume_uid, archive_code, portal, portal_id, url, signature, title,
                    places_json, records_json, scan_count, order_type,
                    archive_branch, fund_name, fund_abbr, nad_number, inv_no, ref_no, box_no, book_signature,
                    notes_json, is_public_eligible, privacy_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    volume_uid,
                    arch_code,
                    parsed.archive_code if parsed else "",
                    portal_id,
                    url or "",
                    cleaned_sig or "",
                    cleaned_title or "",
                    json.dumps(clean_places, ensure_ascii=False),
                    json.dumps(records or {}, ensure_ascii=False),
                    scan_count,
                    order_type or "",
                    cit_vals["archive_branch"],
                    cit_vals["fund_name"],
                    cit_vals["fund_abbr"],
                    cit_vals["nad_number"],
                    cit_vals["inv_no"],
                    cit_vals["ref_no"],
                    cit_vals["box_no"],
                    cit_vals["book_signature"],
                    json.dumps(notes or [], ensure_ascii=False),
                    is_public_eligible,
                    privacy_reason,
                    _utcnow(),
                ),
            )

        for ak in aliases:
            cur.execute(
                "INSERT OR IGNORE INTO volume_aliases (alias_key, volume_uid) VALUES (?, ?)",
                (ak, volume_uid),
            )
        self.conn.commit()
        return volume_uid

    def refresh_volume_citations(self) -> int:
        """Vyčistí `signature`/`title` a doplní strukturovaná citační pole u všech svazků v databázi."""
        cur = self.conn.cursor()
        rows = cur.execute("SELECT * FROM volumes").fetchall()
        updated = 0
        for row in rows:
            v = dict(row)
            vuid = v["volume_uid"]
            uid_arch = vuid.split(":")[1] if vuid.startswith("czarch:") and len(vuid.split(":")) >= 3 else ""
            arch = uid_arch or v["archive_code"] or "local"
            cleaned_sig = clean_volume_signature(v.get("signature") or "")
            cleaned_title = clean_volume_signature(v.get("title") or "")
            places = json.loads(v.get("places_json") or "[]")
            rec_row = cur.execute(
                "SELECT record_type FROM readings WHERE volume_uid = ? LIMIT 1",
                (vuid,),
            ).fetchone()
            rtype = rec_row["record_type"] if rec_row else ""
            parsed = parse_archival_citation_fields(
                arch,
                svazek_text=cleaned_title,
                signature=cleaned_sig,
                title=cleaned_title,
                record_type=rtype,
                places=places,
            )
            new_vals = {
                k: (
                    (parsed.get(k, "") or str(v.get(k) or "").strip())
                    if k in ("inv_no", "book_signature")
                    else (str(v.get(k) or "").strip() or parsed.get(k, ""))
                )
                for k in CITATION_FIELDS
            }
            if (
                cleaned_sig != (v.get("signature") or "")
                or cleaned_title != (v.get("title") or "")
                or any(new_vals[k] != (v.get(k) or "") for k in CITATION_FIELDS)
            ):
                cur.execute(
                    """UPDATE volumes SET
                       signature = ?, title = ?,
                       archive_branch = ?, fund_name = ?, fund_abbr = ?, nad_number = ?,
                       inv_no = ?, ref_no = ?, box_no = ?, book_signature = ?,
                       updated_at = ?
                       WHERE volume_uid = ?""",
                    (
                        cleaned_sig,
                        cleaned_title,
                        new_vals["archive_branch"],
                        new_vals["fund_name"],
                        new_vals["fund_abbr"],
                        new_vals["nad_number"],
                        new_vals["inv_no"],
                        new_vals["ref_no"],
                        new_vals["box_no"],
                        new_vals["book_signature"],
                        _utcnow(),
                        vuid,
                    ),
                )
                updated += 1
        if updated:
            self.conn.commit()
        return updated

    def resolve_volume_uid(self, query: str) -> str | None:
        """Najde `volume_uid` z kanonického URI, URL, signatury nebo části názvu."""
        q = (query or "").strip()
        if not q:
            return None
        cur = self.conn.cursor()
        row = cur.execute("SELECT volume_uid FROM volumes WHERE volume_uid = ?", (q,)).fetchone()
        if row:
            return row["volume_uid"]
        parsed = parse_portal_url(q)
        if parsed:
            row = cur.execute("SELECT volume_uid FROM volumes WHERE volume_uid = ?", (parsed.canonical_volume_uri,)).fetchone()
            if row:
                return row["volume_uid"]
        aliases = extract_signature_aliases(svazek_text=q, url=q)
        for ak in aliases:
            row = cur.execute("SELECT volume_uid FROM volume_aliases WHERE alias_key = ?", (ak,)).fetchone()
            if row:
                return row["volume_uid"]
        q_norm = normalize_ascii(q)
        for row in cur.execute("SELECT volume_uid, signature, title, portal_id FROM volumes").fetchall():
            hay = normalize_ascii(f"{row['signature']} {row['title']} {row['portal_id']}")
            if q_norm and q_norm in hay:
                return row["volume_uid"]
        return None

    def upsert_scan(
        self,
        *,
        volume_uid: str,
        scan_index: int | None,
        scan_label: str = "",
        scan_uuid: str = "",
        permalink: str = "",
        image_width: int | None = None,
        image_height: int | None = None,
        image_sha256: str = "",
    ) -> str:
        """Zaregistruje nebo aktualizuje snímek a vrátí `scan_uid`."""
        suffix = str(scan_index) if scan_index is not None else slugify(scan_label or "bez-snimku")
        scan_uid = canonical_scan_uri(volume_uid, suffix)
        cur = self.conn.cursor()
        existing = cur.execute("SELECT * FROM scans WHERE scan_uid = ?", (scan_uid,)).fetchone()
        if existing:
            cur.execute(
                """UPDATE scans SET
                   scan_index = COALESCE(scan_index, ?),
                   scan_label = COALESCE(NULLIF(scan_label, ''), ?),
                   scan_uuid = COALESCE(NULLIF(scan_uuid, ''), ?),
                   permalink = COALESCE(NULLIF(permalink, ''), ?),
                   image_width = COALESCE(image_width, ?),
                   image_height = COALESCE(image_height, ?),
                   image_sha256 = COALESCE(NULLIF(image_sha256, ''), ?),
                   updated_at = ?
                   WHERE scan_uid = ?""",
                (scan_index, scan_label, scan_uuid, permalink, image_width, image_height, image_sha256, _utcnow(), scan_uid),
            )
        else:
            cur.execute(
                """INSERT INTO scans (
                    scan_uid, volume_uid, scan_index, scan_label, scan_uuid, permalink,
                    image_width, image_height, image_sha256, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (scan_uid, volume_uid, scan_index, scan_label, scan_uuid, permalink, image_width, image_height, image_sha256, _utcnow()),
            )
        self.conn.commit()
        return scan_uid

    def upsert_landmark(
        self,
        *,
        volume_uid: str,
        scan_index: int | None,
        landmark_type: str,
        scan_end: int | None = None,
        record_type: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        place: str = "",
        house_number: str = "",
        letters: str = "",
        page_label: str = "",
        note: str = "",
        source_project: str = "",
        is_public_eligible: int = 1,
        data_license: str = "CC0-1.0",
        attribution: str = "",
    ) -> str:
        """Uloží navigační bod `T0` do tabulky `landmarks`."""
        clean_place = normalize_settlement_name(place)
        lid_parts = [
            volume_uid,
            str(scan_index),
            str(scan_end),
            landmark_type,
            record_type,
            str(year_from),
            str(year_to),
            clean_place,
            house_number,
            letters,
        ]
        if source_project == "mapa-matrik":
            lid_parts.append(source_project)
        lid = stable_hash(*lid_parts)
        self.conn.execute(
            """INSERT OR REPLACE INTO landmarks (
                landmark_id, volume_uid, scan_index, scan_end, landmark_type, record_type,
                year_from, year_to, place, house_number, letters, page_label, note,
                source_project, tier, is_public_eligible, data_license, attribution
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'T0', ?, ?, ?)""",
            (
                lid,
                volume_uid,
                scan_index,
                scan_end,
                landmark_type,
                record_type,
                year_from,
                year_to,
                clean_place,
                house_number,
                letters,
                page_label,
                note,
                source_project,
                is_public_eligible,
                data_license or "CC0-1.0",
                attribution or "",
            ),
        )
        self.conn.commit()
        return lid

    def upsert_reading(self, rec: dict[str, Any]) -> str:
        """Idempotentně uloží jedno agentní/projektové čtení do tabulky `readings`."""
        reading_id = rec.get("reading_id") or stable_hash(rec["source_project"], rec["source_record_key"])
        entry_uid = rec.get("entry_uid") or f"ent_{stable_hash(rec['scan_uid'], rec['record_type'], rec.get('house_number') or '', rec.get('event_date_iso') or str(rec.get('event_year') or ''), rec.get('source_record_key', ''), length=12)}"
        settlement = normalize_settlement_name(rec.get("settlement") or "")
        self.conn.execute(
            """INSERT OR REPLACE INTO readings (
                reading_id, entry_uid, volume_uid, scan_uid, scan_index,
                source_project, source_adapter, source_record_key, model_id, read_method,
                record_type, event_date_raw, event_date_iso, event_year,
                settlement, house_number, title, orig_text, cs_text, summary_text,
                structured_json, crop_box_json, row_boxes_json,
                source_status, uncertainty_flags_json, q_score, tier,
                local_preview_path, permalink, is_public_eligible, privacy_reason,
                matriky_index_eligible, data_license, attribution, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                reading_id,
                entry_uid,
                rec["volume_uid"],
                rec["scan_uid"],
                rec.get("scan_index"),
                rec["source_project"],
                rec["source_adapter"],
                rec["source_record_key"],
                rec.get("model_id", ""),
                rec.get("read_method", ""),
                rec["record_type"],
                rec.get("event_date_raw", ""),
                rec.get("event_date_iso"),
                rec.get("event_year"),
                settlement,
                rec.get("house_number", ""),
                rec.get("title", ""),
                rec.get("orig_text", ""),
                rec.get("cs_text", ""),
                rec.get("summary_text", ""),
                json.dumps(rec.get("structured") or {}, ensure_ascii=False),
                json.dumps(rec["crop_box"], ensure_ascii=False) if rec.get("crop_box") else None,
                json.dumps(rec["row_boxes"], ensure_ascii=False) if rec.get("row_boxes") else None,
                rec.get("source_status", "doc"),
                json.dumps(rec.get("uncertainty_flags") or [], ensure_ascii=False),
                float(rec.get("q_score", 0.5)),
                rec.get("tier", "T1"),
                rec.get("local_preview_path", ""),
                rec.get("permalink", ""),
                int(rec.get("is_public_eligible", 1)),
                rec.get("privacy_reason", "ok"),
                int(rec.get("matriky_index_eligible", 0)),
                rec.get("data_license") or "CC0-1.0",
                rec.get("attribution") or "",
                rec.get("created_at") or _utcnow(),
            ),
        )
        self.conn.commit()
        return reading_id

    def save_verification(
        self,
        *,
        entry_uid: str,
        target_tier: str,
        reviewer: str,
        chosen_orig: str = "",
        chosen_cs: str = "",
        chosen_summary: str = "",
        note: str = "",
    ) -> str:
        """Uloží lidské schválení `T3` nebo `T4` do tabulky `verifications`."""
        if target_tier not in ("T3", "T4"):
            raise ValueError("target_tier musí být 'T3' nebo 'T4'")
        cur = self.conn.cursor()
        ce = cur.execute("SELECT volume_uid, scan_uid FROM consensus_entries WHERE entry_uid = ?", (entry_uid,)).fetchone()
        if not ce:
            raise KeyError(f"Neznámé entry_uid: {entry_uid}")
        vid = stable_hash(entry_uid, target_tier, reviewer, _utcnow(), length=16)
        cur.execute(
            """INSERT OR REPLACE INTO verifications (
                verification_id, entry_uid, volume_uid, scan_uid, target_tier, reviewer,
                chosen_orig, chosen_cs, chosen_summary, note, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                vid,
                entry_uid,
                ce["volume_uid"],
                ce["scan_uid"],
                target_tier,
                reviewer,
                chosen_orig,
                chosen_cs,
                chosen_summary,
                note,
                _utcnow(),
            ),
        )
        self.conn.commit()
        return vid

    def set_reading_splits(self, reading_ids: list[str], note: str = "") -> list[str]:
        """Oddělí zvolené `reading_id` od sebe tak, aby se při shlukování nikdy nespojily do jednoho sporu."""
        now = _utcnow()
        updated: list[str] = []
        for rid in reading_ids:
            if not rid:
                continue
            self.conn.execute(
                "INSERT OR REPLACE INTO reading_splits (reading_id, split_group, note, created_at) VALUES (?, ?, ?, ?)",
                (rid, f"split_{rid[:12]}", note, now),
            )
            updated.append(rid)
        self.conn.commit()
        return updated

    def get_reading_splits(self) -> dict[str, str]:
        """Vrátí mapu `{reading_id: split_group}` pro ručně rozdělené zápisy."""
        return {
            r["reading_id"]: r["split_group"]
            for r in self.conn.execute("SELECT reading_id, split_group FROM reading_splits").fetchall()
        }

    def set_privacy_override(self, entry_uid: str, force_private: bool, reason: str = "rucne_soukrome") -> None:
        """Ručně uzamkne záznam jako neveřejný nebo jej vrátí zpět pod automatická pravidla lhůt."""
        if force_private:
            self.conn.execute(
                "INSERT OR REPLACE INTO privacy_overrides (entry_uid, force_private, reason, updated_at) VALUES (?, 1, ?, ?)",
                (entry_uid, reason or "rucne_soukrome", _utcnow()),
            )
        else:
            self.conn.execute("DELETE FROM privacy_overrides WHERE entry_uid = ?", (entry_uid,))
        self.conn.commit()

    def get_privacy_overrides(self) -> dict[str, tuple[int, str]]:
        """Vrátí mapu `{entry_uid: (force_private, reason)}`."""
        return {
            r["entry_uid"]: (int(r["force_private"]), r["reason"])
            for r in self.conn.execute("SELECT entry_uid, force_private, reason FROM privacy_overrides").fetchall()
        }

    def purge_project(self, source_project: str) -> dict[str, int]:
        """Odstraní čtení a orientační body zadaného projektu a osiřelé svazky (nikdy nemaže verifikace/splity/soukromí)."""
        cur = self.conn.cursor()
        del_r = cur.execute("DELETE FROM readings WHERE source_project = ?", (source_project,)).rowcount
        del_l = cur.execute("DELETE FROM landmarks WHERE source_project = ?", (source_project,)).rowcount
        del_s = cur.execute(
            "DELETE FROM scans WHERE scan_uid NOT IN (SELECT DISTINCT scan_uid FROM readings)"
        ).rowcount
        del_v = cur.execute(
            """DELETE FROM volumes WHERE volume_uid NOT IN (
                   SELECT DISTINCT volume_uid FROM readings
                   UNION
                   SELECT DISTINCT volume_uid FROM landmarks
               )"""
        ).rowcount
        cur.execute("DELETE FROM volume_aliases WHERE volume_uid NOT IN (SELECT volume_uid FROM volumes)")
        self.conn.commit()
        return {"readings": del_r, "landmarks": del_l, "scans": del_s, "volumes": del_v}

    def rebuild_fts(self) -> None:
        """Přestaví FTS5 index ze všech záznamů v `consensus_entries`."""
        cur = self.conn.cursor()
        cur.execute("DELETE FROM fts_entries")
        for row in cur.execute("SELECT * FROM consensus_entries").fetchall():
            persons = json.loads(row["persons_json"] or "[]")
            persons_text = " ".join(
                " ".join(str(p.get(k, "")) for k in ("name", "surname", "birth_date", "birth_place", "role", "occupation"))
                for p in persons if isinstance(p, dict)
            )
            cur.execute(
                """INSERT INTO fts_entries (
                    entry_uid, volume_uid, scan_uid, settlement, house_number,
                    title, merged_orig, merged_cs, merged_summary, persons_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    row["entry_uid"],
                    row["volume_uid"],
                    row["scan_uid"],
                    row["settlement"],
                    row["house_number"],
                    row["title"],
                    row["merged_orig"],
                    row["merged_cs"],
                    row["merged_summary"],
                    persons_text,
                ),
            )
        self.conn.commit()

    def search_fts(
        self,
        query: str,
        *,
        settlement: str = "",
        house_number: str = "",
        year_from: int | None = None,
        year_to: int | None = None,
        min_tier: str = "T1",
        public_only: bool = False,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Fulltextové hledání v FTS5 s volitelnými filtry."""
        tier_rank = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4}
        min_rank = tier_rank.get(min_tier, 1)
        tokens = [t for t in normalize_ascii(query).replace('"', " ").split() if len(t) >= 2]
        if not tokens:
            return []
        fts_query = " ".join(f'"{t}"*' for t in tokens)
        sql = """
            SELECT c.*, v.signature AS volume_signature, v.title AS volume_title, v.archive_code,
                   v.archive_branch, v.fund_name, v.fund_abbr, v.nad_number,
                   v.inv_no, v.ref_no, v.box_no, v.book_signature
            FROM fts_entries f
            JOIN consensus_entries c ON f.entry_uid = c.entry_uid
            JOIN volumes v ON c.volume_uid = v.volume_uid
            WHERE fts_entries MATCH ?
        """
        params: list[Any] = [fts_query]
        if public_only:
            sql += " AND c.is_public_eligible = 1"
        if settlement:
            sql += " AND lower(c.settlement) LIKE ?"
            params.append(f"%{normalize_settlement_name(settlement).lower()}%")
        if house_number:
            sql += " AND c.house_number = ?"
            params.append(str(house_number).strip())
        if year_from is not None:
            sql += " AND (c.event_year IS NULL OR c.event_year >= ?)"
            params.append(int(year_from))
        if year_to is not None:
            sql += " AND (c.event_year IS NULL OR c.event_year <= ?)"
            params.append(int(year_to))
        sql += " ORDER BY c.final_q_score DESC LIMIT ?"
        params.append(limit * 3)

        rows = [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        return [r for r in rows if tier_rank.get(r["final_tier"], 1) >= min_rank][:limit]
