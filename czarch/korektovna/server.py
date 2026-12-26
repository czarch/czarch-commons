"""HTTP server Korektovny postavený nad standardní knihovnou Pythonu 3.14."""

from __future__ import annotations

import json
import mimetypes
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..citations import format_archival_citation
from ..config import load_projects_config, sync_all_on_db
from ..db import CzarchDB
from ..exporters import build_matriky_index_tsv_rows
from ..mcp_server import tool_lookup_scan
from ..quality import recompute_consensus
from ..reports import build_corrections_data, format_corrections_markdown
from ..review_cards import build_review_card_data, render_review_card_html, render_review_card_markdown
from ..scribe import build_scribe_profile, format_scribe_profile_markdown
from ..util import safe_write_text

STATIC_DIR = Path(__file__).parent / "static"


def _refresh_commons_verifications(db: CzarchDB, commons_dir: Path | None) -> None:
    if not commons_dir:
        return
    verif_rows = [
        json.dumps(dict(v), ensure_ascii=False)
        for v in db.conn.execute(
            """SELECT v.* FROM verifications v
               JOIN consensus_entries c ON v.entry_uid = c.entry_uid
               JOIN volumes vol ON c.volume_uid = vol.volume_uid
               WHERE c.is_public_eligible = 1 AND vol.archive_code NOT IN ('local', 'farni', 'soukrome')
               ORDER BY v.verified_at, v.verification_id"""
        ).fetchall()
    ]
    safe_write_text(commons_dir / "verifications.jsonl", "\n".join(verif_rows) + ("\n" if verif_rows else ""))


def compute_stats(db: CzarchDB) -> dict[str, Any]:
    cur = db.conn.cursor()
    vols_total = cur.execute("SELECT COUNT(*) FROM volumes").fetchone()[0]
    vols_pub = cur.execute("SELECT COUNT(*) FROM volumes WHERE is_public_eligible = 1").fetchone()[0]
    landmarks_total = cur.execute("SELECT COUNT(*) FROM landmarks").fetchone()[0]
    readings_total = cur.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    entries_total = cur.execute("SELECT COUNT(*) FROM consensus_entries").fetchone()[0]
    entries_pub = cur.execute("SELECT COUNT(*) FROM consensus_entries WHERE is_public_eligible = 1").fetchone()[0]
    entries_priv = entries_total - entries_pub
    disputes_open = cur.execute("SELECT COUNT(*) FROM consensus_entries WHERE has_dispute = 1").fetchone()[0]

    tier_counts = {"T1": 0, "T2": 0, "T3": 0, "T4": 0}
    for row in cur.execute("SELECT final_tier, COUNT(*) AS cnt FROM consensus_entries GROUP BY final_tier").fetchall():
        if row["final_tier"] in tier_counts:
            tier_counts[row["final_tier"]] = row["cnt"]

    # Konzervativní odhad ušetřených archivních dotazů: každý T0 bod ušetří ~5 listovacích kliknutí, každý T2–T4 zápis ~4
    saved_queries = landmarks_total * 5 + (tier_counts["T2"] + tier_counts["T3"] + tier_counts["T4"]) * 4
    return {
        "volumes_total": vols_total,
        "volumes_public": vols_pub,
        "landmarks_t0": landmarks_total,
        "readings_total": readings_total,
        "entries_total": entries_total,
        "entries_public": entries_pub,
        "entries_private_filtered": entries_priv,
        "disputes_open": disputes_open,
        "tiers": {"T0": landmarks_total, **tier_counts},
        "estimated_saved_archive_queries": saved_queries,
    }


def _enrich_entry_with_readings(
    db: CzarchDB,
    entry: dict[str, Any],
    privacy_overrides: dict[str, tuple[int, str]] | None = None,
) -> dict[str, Any]:
    readings = [
        dict(r)
        for r in db.conn.execute(
            """SELECT reading_id, source_project, source_adapter, source_record_key, model_id,
                      read_method, event_date_raw, event_date_iso, settlement, house_number,
                      title, orig_text, cs_text, summary_text, source_status, q_score,
                      local_preview_path, permalink, data_license, attribution
               FROM readings WHERE entry_uid = ? ORDER BY q_score DESC""",
            (entry["entry_uid"],),
        ).fetchall()
    ]
    for r in readings:
        p = r.get("local_preview_path") or ""
        r["has_preview"] = bool(p and Path(p).exists())
        r.pop("local_preview_path", None)

    vol = db.conn.execute("SELECT * FROM volumes WHERE volume_uid = ?", (entry["volume_uid"],)).fetchone()
    vol_dict = dict(vol) if vol else {"volume_uid": entry["volume_uid"], "archive_code": ""}
    ov_map = privacy_overrides if privacy_overrides is not None else db.get_privacy_overrides()
    ov = ov_map.get(entry["entry_uid"])
    out = dict(entry)
    out["volume_signature"] = (vol_dict.get("signature") or vol_dict.get("title")) if vol else entry["volume_uid"]
    out["archival_citation"] = format_archival_citation(vol_dict, scan_index=entry.get("scan_index"))
    out["archive_code"] = vol_dict.get("archive_code", "") if vol else ""
    out["persons"] = json.loads(entry.get("persons_json") or "[]")
    out["dispute_details"] = json.loads(entry.get("dispute_details_json") or "{}")
    out["triangulation_links"] = json.loads(entry.get("triangulation_links_json") or "[]")
    out["crop_box"] = json.loads(entry["crop_box_json"]) if entry.get("crop_box_json") else None
    out["t2_reason"] = entry.get("t2_reason") or ""
    out["model_diversity"] = int(entry.get("model_diversity") or 1)
    out["is_forced_private"] = bool(ov and ov[0] == 1)
    out["source_projects"] = list(dict.fromkeys(r["source_project"] for r in readings))
    out["data_license"] = "CC-BY-4.0" if any((r.get("data_license") or "") == "CC-BY-4.0" for r in readings) else "CC0-1.0"
    out["attributions"] = list(dict.fromkeys(r["attribution"] for r in readings if r.get("attribution")))
    out["readings"] = readings
    return out


class KorektovnaApp:
    """Sdílený stav serveru Korektovny se zámkem proti souběžným zápisům do SQLite."""

    def __init__(
        self,
        db_path: str | Path,
        commons_dir: str | Path | None = None,
        exports_dir: str | Path | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self.db = CzarchDB(db_path)
        self.commons_dir = Path(commons_dir) if commons_dir else None
        self.exports_dir = Path(exports_dir) if exports_dir else None
        self.config_path = Path(config_path) if config_path else None
        self.lock = threading.RLock()


def create_server(
    db_path: str | Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    commons_dir: str | Path | None = None,
    exports_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, KorektovnaApp]:
    app = KorektovnaApp(db_path, commons_dir=commons_dir, exports_dir=exports_dir, config_path=config_path)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return  # Tichý log pro čistý CLI/testovací výstup

        def _send_cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, path: Path, mime_override: str | None = None) -> None:
            if not path.exists() or not path.is_file():
                self._send_json({"error": "Soubor nenalezen"}, status=404)
                return
            data = path.read_bytes()
            ctype = mime_override or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self.send_response(200)
            self._send_cors()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/stats":
                with app.lock:
                    stats = compute_stats(app.db)
                    stats["sync_available"] = bool(app.config_path and app.config_path.exists() and app.commons_dir and app.exports_dir)
                    self._send_json(stats)
                return

            if path == "/api/filters":
                with app.lock:
                    cur = app.db.conn.cursor()
                    projects = [r[0] for r in cur.execute("SELECT DISTINCT source_project FROM readings WHERE length(source_project) > 0 ORDER BY source_project").fetchall()]
                    archives = [r[0] for r in cur.execute("SELECT DISTINCT archive_code FROM volumes WHERE length(archive_code) > 0 ORDER BY archive_code").fetchall()]
                    rtypes = [r[0] for r in cur.execute("SELECT DISTINCT record_type FROM consensus_entries WHERE length(record_type) > 0 ORDER BY record_type").fetchall()]
                    vols = [
                        {
                            "volume_uid": r["volume_uid"],
                            "label": format_archival_citation(dict(r)) or r["signature"] or r["title"] or r["volume_uid"],
                            "archive_code": r["archive_code"],
                        }
                        for r in cur.execute(
                            """SELECT DISTINCT v.*
                               FROM volumes v
                               JOIN consensus_entries c ON v.volume_uid = c.volume_uid
                               ORDER BY v.archive_code, COALESCE(NULLIF(v.signature, ''), v.title)"""
                        ).fetchall()
                    ]
                self._send_json({"projects": projects, "archives": archives, "record_types": rtypes, "volumes": vols})
                return

            if path == "/api/disputes":
                source_f = (qs.get("source", [""])[0] or "").strip().lower()
                archive_f = (qs.get("archive", [""])[0] or "").strip()
                limit = max(1, min(500, int(qs.get("limit", ["100"])[0])))
                sql = """
                    SELECT c.* FROM consensus_entries c
                    JOIN volumes v ON c.volume_uid = v.volume_uid
                    WHERE c.has_dispute = 1
                """
                params: list[Any] = []
                if source_f == "matriky-index":
                    sql += " AND EXISTS (SELECT 1 FROM readings r WHERE r.entry_uid = c.entry_uid AND r.source_adapter = 'matriky_index')"
                elif source_f == "local":
                    sql += " AND NOT EXISTS (SELECT 1 FROM readings r WHERE r.entry_uid = c.entry_uid AND r.source_adapter = 'matriky_index')"
                if archive_f:
                    sql += " AND v.archive_code = ?"
                    params.append(archive_f)
                sql += " ORDER BY c.updated_at DESC, c.final_q_score ASC LIMIT ?"
                params.append(limit)
                with app.lock:
                    ov_map = app.db.get_privacy_overrides()
                    rows = [
                        _enrich_entry_with_readings(app.db, dict(r), privacy_overrides=ov_map)
                        for r in app.db.conn.execute(sql, params).fetchall()
                    ]
                self._send_json({"count": len(rows), "source": source_f, "items": rows})
                return

            if path == "/api/matriky-index-tsv":
                only_ver = (qs.get("only_verified", ["1"])[0] or "1").lower() in ("1", "true", "yes")
                fmt = (qs.get("format", ["tsv"])[0] or "tsv").lower()
                download = (qs.get("download", ["0"])[0] or "0").lower() in ("1", "true")
                with app.lock:
                    items = build_matriky_index_tsv_rows(app.db, only_verified=only_ver)
                if fmt == "json":
                    self._send_json({"count": len(items), "only_verified": only_ver, "items": items})
                    return
                tsv_header = "snimek\tdatum\ttyp\tobec\tosoby\tostatni\tjistota\tcetl\todkaz\ttext"
                lines_out: list[str] = []
                current_book = None
                for it in items:
                    if it["book_path"] != current_book:
                        current_book = it["book_path"]
                        if lines_out:
                            lines_out.append("")
                        lines_out.append(f"# {current_book}")
                        lines_out.append(tsv_header)
                    lines_out.append(it["line"])
                raw_tsv = ("\n".join(lines_out) + ("\n" if lines_out else "")).encode("utf-8")
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/tab-separated-values; charset=utf-8")
                if download:
                    self.send_header("Content-Disposition", 'attachment; filename="precteno_overeno.tsv"')
                self.send_header("Content-Length", str(len(raw_tsv)))
                self.end_headers()
                self.wfile.write(raw_tsv)
                return

            if path == "/api/review-queue":
                tier = (qs.get("tier", ["T1"])[0] or "T1").upper()
                project = (qs.get("project", [""])[0] or "").strip()
                archive = (qs.get("archive", [""])[0] or "").strip()
                volume_uid = (qs.get("volume_uid", [""])[0] or "").strip()
                record_type = (qs.get("record_type", [""])[0] or "").strip().upper()
                only_preview = (qs.get("only_preview", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                limit = max(1, min(500, int(qs.get("limit", ["100"])[0])))

                sql = """
                    SELECT c.* FROM consensus_entries c
                    JOIN volumes v ON c.volume_uid = v.volume_uid
                    WHERE c.has_dispute = 0
                """
                params: list[Any] = []
                if tier != "ALL":
                    sql += " AND c.final_tier = ?"
                    params.append(tier)
                if archive:
                    sql += " AND v.archive_code = ?"
                    params.append(archive)
                if volume_uid:
                    sql += " AND c.volume_uid = ?"
                    params.append(volume_uid)
                if record_type:
                    sql += " AND c.record_type = ?"
                    params.append(record_type)
                if project:
                    sql += " AND EXISTS (SELECT 1 FROM readings rp WHERE rp.entry_uid = c.entry_uid AND rp.source_project = ?)"
                    params.append(project)
                if only_preview:
                    sql += " AND EXISTS (SELECT 1 FROM readings rimg WHERE rimg.entry_uid = c.entry_uid AND length(trim(rimg.local_preview_path)) > 0)"
                sql += " ORDER BY c.final_q_score ASC, c.entry_uid LIMIT ?"
                params.append(limit)

                with app.lock:
                    ov_map = app.db.get_privacy_overrides()
                    rows = [
                        _enrich_entry_with_readings(app.db, dict(r), privacy_overrides=ov_map)
                        for r in app.db.conn.execute(sql, params).fetchall()
                    ]
                self._send_json({"tier": tier, "count": len(rows), "items": rows})
                return

            if path == "/api/corrections-report":
                fmt = (qs.get("format", ["markdown"])[0] or "markdown").lower()
                download = (qs.get("download", ["0"])[0] or "0").lower() in ("1", "true")
                with app.lock:
                    data = build_corrections_data(app.db)
                if fmt == "json":
                    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                    self.send_response(200)
                    self._send_cors()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    if download:
                        self.send_header("Content-Disposition", 'attachment; filename="opravy_pro_projekty.json"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                md = format_corrections_markdown(data).encode("utf-8")
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                if download:
                    self.send_header("Content-Disposition", 'attachment; filename="opravy_pro_projekty.md"')
                self.send_header("Content-Length", str(len(md)))
                self.end_headers()
                self.wfile.write(md)
                return

            if path == "/api/volumes":
                with app.lock:
                    vols = []
                    for v in app.db.conn.execute("SELECT * FROM volumes ORDER BY archive_code, signature").fetchall():
                        vd = dict(v)
                        vd["archival_citation"] = format_archival_citation(vd)
                        vd["places"] = json.loads(vd.pop("places_json", "[]") or "[]")
                        vd["records"] = json.loads(vd.pop("records_json", "{}") or "{}")
                        vd["entries_count"] = app.db.conn.execute(
                            "SELECT COUNT(*) FROM consensus_entries WHERE volume_uid = ?", (vd["volume_uid"],)
                        ).fetchone()[0]
                        vd["landmarks_count"] = app.db.conn.execute(
                            "SELECT COUNT(*) FROM landmarks WHERE volume_uid = ?", (vd["volume_uid"],)
                        ).fetchone()[0]
                        vols.append(vd)
                self._send_json({"count": len(vols), "volumes": vols})
                return

            if path.startswith("/api/volume/"):
                vuid = urllib.parse.unquote(path[len("/api/volume/") :])
                with app.lock:
                    prof = build_scribe_profile(app.db, vuid)
                    prof["markdown"] = format_scribe_profile_markdown(prof)
                    entries = [
                        _enrich_entry_with_readings(app.db, dict(r))
                        for r in app.db.conn.execute(
                            "SELECT * FROM consensus_entries WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 999999), entry_uid LIMIT 100",
                            (prof.get("volume_uid") or vuid,),
                        ).fetchall()
                    ]
                    prof["entries"] = entries
                self._send_json(prof, status=200 if prof.get("found") else 404)
                return

            if path == "/api/scan":
                url_q = qs.get("url", [""])[0]
                scan_q = qs.get("scan", [None])[0]
                scan_idx = int(scan_q) if scan_q and scan_q.isdigit() else None
                with app.lock:
                    res = tool_lookup_scan(
                        app.db,
                        {"volume_or_url": url_q, "scan_index": scan_idx, "reveal_draft": True},
                    )
                self._send_json(res)
                return

            if path == "/api/search":
                q_str = qs.get("q", [""])[0]
                with app.lock:
                    items = app.db.search_fts(q_str, limit=30)
                for it in items:
                    it["archival_citation"] = format_archival_citation(it, scan_index=it.get("scan_index"))
                self._send_json({"count": len(items), "results": items})
                return

            if path.startswith("/api/review-card/"):
                entry_uid = urllib.parse.unquote(path[len("/api/review-card/") :]).strip()
                fmt = (qs.get("format", ["html"])[0] or "html").lower()
                question = qs.get("question", [""])[0] or ""
                download = (qs.get("download", ["0"])[0] or "0").lower() in ("1", "true", "yes")
                with app.lock:
                    try:
                        card = build_review_card_data(app.db, entry_uid, question=question, anonymize_sources=True)
                    except KeyError as exc:
                        self._send_json({"error": str(exc)}, status=404)
                        return
                if fmt == "json":
                    raw = json.dumps(card, ensure_ascii=False, indent=2).encode("utf-8")
                    ctype = "application/json; charset=utf-8"
                    ext = "json"
                elif fmt in ("md", "markdown"):
                    raw = render_review_card_markdown(card).encode("utf-8")
                    ctype = "text/markdown; charset=utf-8"
                    ext = "md"
                else:
                    raw = render_review_card_html(card).encode("utf-8")
                    ctype = "text/html; charset=utf-8"
                    ext = "html"
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", ctype)
                if download:
                    self.send_header("Content-Disposition", f'attachment; filename="{entry_uid}.{ext}"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/preview":
                rid = qs.get("reading_id", [""])[0]
                with app.lock:
                    row = app.db.conn.execute(
                        "SELECT local_preview_path FROM readings WHERE reading_id = ?", (rid,)
                    ).fetchone()
                if not row or not row["local_preview_path"]:
                    self._send_json({"error": "Náhled není k dispozici"}, status=404)
                    return
                img_path = Path(row["local_preview_path"])
                if img_path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".svg"):
                    self._send_json({"error": "Nepodporovaný formát náhledu"}, status=400)
                    return
                self._send_file(img_path)
                return

            # Statické soubory frontendu
            rel = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
            candidate = (STATIC_DIR / rel).resolve()
            if not str(candidate).startswith(str(STATIC_DIR.resolve())):
                self._send_json({"error": "Zakázaná cesta"}, status=403)
                return
            self._send_file(candidate)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            try:
                data = json.loads(body) if body.strip() else {}
            except json.JSONDecodeError:
                self._send_json({"error": "Neplatný JSON"}, status=400)
                return

            if parsed.path == "/api/verify":
                entry_uid = data.get("entry_uid") or ""
                target_tier = (data.get("target_tier") or "T3").upper()
                reviewer = data.get("reviewer") or "badatel"
                if not entry_uid:
                    self._send_json({"error": "Chybí entry_uid"}, status=400)
                    return

                with app.lock:
                    try:
                        vid = app.db.save_verification(
                            entry_uid=entry_uid,
                            target_tier=target_tier,
                            reviewer=reviewer,
                            chosen_orig=data.get("chosen_orig") or "",
                            chosen_cs=data.get("chosen_cs") or "",
                            chosen_summary=data.get("chosen_summary") or "",
                            note=data.get("note") or "",
                        )
                    except (KeyError, ValueError) as exc:
                        self._send_json({"error": str(exc)}, status=400)
                        return
                    recompute_consensus(app.db)
                    updated = app.db.conn.execute(
                        "SELECT * FROM consensus_entries WHERE entry_uid = ?", (entry_uid,)
                    ).fetchone()
                    enriched = _enrich_entry_with_readings(app.db, dict(updated)) if updated else {}
                    _refresh_commons_verifications(app.db, app.commons_dir)

                self._send_json({"status": "ok", "verification_id": vid, "entry": enriched})
                return

            if parsed.path == "/api/split":
                entry_uid = data.get("entry_uid") or ""
                note = data.get("note") or "Ruční rozdělení v Korektovně (odlišné zápisy na jednom snímku)"
                if not entry_uid:
                    self._send_json({"error": "Chybí entry_uid"}, status=400)
                    return
                with app.lock:
                    rids = [
                        r["reading_id"]
                        for r in app.db.conn.execute(
                            "SELECT reading_id FROM readings WHERE entry_uid = ?", (entry_uid,)
                        ).fetchall()
                    ]
                    if len(rids) < 2:
                        self._send_json({"error": "Záznam nemá více zdrojových čtení k rozdělení"}, status=400)
                        return
                    app.db.set_reading_splits(rids, note=note)
                    cons = recompute_consensus(app.db)
                self._send_json({"status": "ok", "split_count": len(rids), "reading_ids": rids, "consensus": cons})
                return

            if parsed.path == "/api/privacy":
                entry_uid = data.get("entry_uid") or ""
                force_private = bool(data.get("force_private", True))
                reason = data.get("reason") or "rucne_soukrome"
                if not entry_uid:
                    self._send_json({"error": "Chybí entry_uid"}, status=400)
                    return
                with app.lock:
                    exists = app.db.conn.execute(
                        "SELECT 1 FROM consensus_entries WHERE entry_uid = ?", (entry_uid,)
                    ).fetchone()
                    if not exists:
                        self._send_json({"error": f"Neznámé entry_uid: {entry_uid}"}, status=404)
                        return
                    app.db.set_privacy_override(entry_uid, force_private=force_private, reason=reason)
                    recompute_consensus(app.db)
                    updated = app.db.conn.execute(
                        "SELECT * FROM consensus_entries WHERE entry_uid = ?", (entry_uid,)
                    ).fetchone()
                    enriched = _enrich_entry_with_readings(app.db, dict(updated)) if updated else {}
                    _refresh_commons_verifications(app.db, app.commons_dir)
                self._send_json({"status": "ok", "force_private": force_private, "entry": enriched})
                return

            if parsed.path == "/api/sync-all":
                if not (app.config_path and app.config_path.exists() and app.commons_dir and app.exports_dir):
                    self._send_json({"error": "Server nemá nakonfigurovaný projects.json / commons / exports"}, status=400)
                    return
                min_tier = (data.get("min_tier") or "T1").upper()
                with app.lock:
                    cfg = load_projects_config(app.config_path)
                    res = sync_all_on_db(app.db, app.commons_dir, app.exports_dir, cfg, min_tier=min_tier)
                    stats = compute_stats(app.db)
                self._send_json({"status": "ok", "result": res, "stats": stats})
                return

            self._send_json({"error": "Neznámý endpoint"}, status=404)

    server = ThreadingHTTPServer((host, port), Handler)
    return server, app


def run_server(
    db_path: str | Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    commons_dir: str | Path | None = None,
    exports_dir: str | Path | None = None,
    config_path: str | Path | None = None,
) -> None:
    server, app = create_server(
        db_path,
        host=host,
        port=port,
        commons_dir=commons_dir,
        exports_dir=exports_dir,
        config_path=config_path,
    )
    print(f"czarch – Korektovna běží na http://{host}:{server.server_address[1]}/ (Ctrl+C pro ukončení)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.db.close()
