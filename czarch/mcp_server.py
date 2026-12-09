"""MCP server (JSON-RPC 2.0 přes stdio) pro přímé dotazy agentů do databáze czarch."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .citations import format_archival_citation
from .commons import export_to_commons
from .db import CzarchDB
from .privacy import evaluate_public_eligibility
from .quality import recompute_consensus, score_single_reading
from .scribe import build_scribe_profile, format_scribe_profile_markdown
from .util import extract_all_full_dates, normalize_ascii, normalize_settlement_name, parse_historical_date, stable_hash

MCP_PROTOCOL_VERSION = "2024-11-05"


def _interpolate_scan(landmarks: list[dict[str, Any]], year: int | None) -> dict[str, Any] | None:
    if year is None:
        return None
    pts = [b for b in landmarks if b.get("scan_index") is not None and b.get("year_from") is not None and b.get("landmark_type") != "negative_search"]
    if not pts:
        return None
    exact = [b for b in pts if int(b["year_from"]) <= year <= int(b.get("year_to") or b["year_from"])]
    if exact:
        best = min(exact, key=lambda b: int(b["scan_index"]))
        return {"estimated_scan": int(best["scan_index"]), "reason": f"přímo z orientačního bodu T0 ({best.get('note') or year})"}
    before = [b for b in pts if int(b["year_from"]) <= year]
    after = [b for b in pts if int(b.get("year_to") or b["year_from"]) >= year]
    if before and after:
        a = max(before, key=lambda b: (int(b["year_from"]), int(b["scan_index"])))
        b = min(after, key=lambda b: (int(b["year_from"]), int(b["scan_index"])))
        ya, yb = int(a["year_from"]), int(b["year_from"])
        if yb != ya:
            est = round(int(a["scan_index"]) + (year - ya) * (int(b["scan_index"]) - int(a["scan_index"])) / (yb - ya))
            return {
                "estimated_scan": est,
                "reason": f"lineární interpolace mezi sn. {a['scan_index']} ({ya}) a sn. {b['scan_index']} ({yb})",
            }
    return None


def tool_lookup_volume(db: CzarchDB, args: dict[str, Any]) -> dict[str, Any]:
    place = normalize_settlement_name(args.get("place") or "")
    place_norm = normalize_ascii(place)
    year = args.get("year")
    if isinstance(year, str) and year.strip().isdigit():
        year = int(year.strip())
    rtype = (args.get("record_type") or "").strip().upper()

    vols = [dict(v) for v in db.conn.execute("SELECT * FROM volumes ORDER BY archive_code, volume_uid").fetchall()]
    matches: list[dict[str, Any]] = []
    for v in vols:
        places = json.loads(v["places_json"] or "[]")
        hay = normalize_ascii(" ".join([v["title"], v["signature"], *places]))
        if place_norm and place_norm not in hay:
            continue
        records = json.loads(v["records_json"] or "{}")
        if rtype and records and rtype not in records:
            # Zkontroluj ještě podle typu záznamů v consensus_entries
            has_type = db.conn.execute(
                "SELECT 1 FROM consensus_entries WHERE volume_uid = ? AND record_type = ? LIMIT 1",
                (v["volume_uid"], rtype),
            ).fetchone()
            if not has_type and rtype not in (v["signature"] or "").upper():
                continue

        landmarks = [
            dict(l)
            for l in db.conn.execute(
                "SELECT scan_index, scan_end, landmark_type, record_type, year_from, year_to, place, house_number, letters, note FROM landmarks WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 999999)",
                (v["volume_uid"],),
            ).fetchall()
        ]
        if place_norm:
            place_landmarks = [l for l in landmarks if not l["place"] or place_norm in normalize_ascii(l["place"])]
        else:
            place_landmarks = landmarks
        if rtype:
            typed = [l for l in place_landmarks if not l["record_type"] or l["record_type"] == rtype]
            if typed:
                place_landmarks = typed

        est = _interpolate_scan(place_landmarks or landmarks, year if isinstance(year, int) else None)
        blank_or_neg = [
            {"scan_index": l["scan_index"], "scan_end": l["scan_end"], "type": l["landmark_type"], "note": l["note"]}
            for l in landmarks
            if l["landmark_type"] in ("blank_scan", "negative_search")
        ]
        read_cnt = db.conn.execute(
            "SELECT COUNT(*) FROM consensus_entries WHERE volume_uid = ?", (v["volume_uid"],)
        ).fetchone()[0]

        matches.append(
            {
                "volume_uid": v["volume_uid"],
                "archive_code": v["archive_code"],
                "archive_branch": v.get("archive_branch") or "",
                "fund_abbr": v.get("fund_abbr") or "",
                "inv_no": v.get("inv_no") or "",
                "ref_no": v.get("ref_no") or "",
                "box_no": v.get("box_no") or "",
                "book_signature": v.get("book_signature") or "",
                "archival_citation": format_archival_citation(v),
                "signature": v["signature"],
                "title": v["title"],
                "url": v["url"],
                "places": places,
                "records": records,
                "estimated_start_scan": est,
                "existing_entries_count": read_cnt,
                "skip_scans": blank_or_neg[:20],
                "landmarks": place_landmarks[:30],
            }
        )
    return {"place": place, "year": year, "record_type": rtype, "volumes": matches}


def tool_lookup_scan(db: CzarchDB, args: dict[str, Any]) -> dict[str, Any]:
    vol_query = args.get("volume_or_url") or ""
    scan_index = args.get("scan_index")
    reveal_draft = bool(args.get("reveal_draft", False))

    vol_uid = db.resolve_volume_uid(vol_query)
    if not vol_uid:
        return {"found": False, "reason": "svazek_nenalezen", "query": vol_query}

    if scan_index is not None:
        scan_index = int(scan_index)
        rows = [
            dict(r)
            for r in db.conn.execute(
                "SELECT * FROM consensus_entries WHERE volume_uid = ? AND scan_index = ? ORDER BY final_q_score DESC",
                (vol_uid, scan_index),
            ).fetchall()
        ]
        landmarks = [
            dict(l)
            for l in db.conn.execute(
                "SELECT * FROM landmarks WHERE volume_uid = ? AND (scan_index = ? OR (scan_index <= ? AND scan_end >= ?))",
                (vol_uid, scan_index, scan_index, scan_index),
            ).fetchall()
        ]
    else:
        rows = [
            dict(r)
            for r in db.conn.execute(
                "SELECT * FROM consensus_entries WHERE volume_uid = ? ORDER BY COALESCE(scan_index, 999999) LIMIT 50",
                (vol_uid,),
            ).fetchall()
        ]
        landmarks = []

    vol_row = db.conn.execute("SELECT * FROM volumes WHERE volume_uid = ?", (vol_uid,)).fetchone()
    vol_dict = dict(vol_row) if vol_row else {"volume_uid": vol_uid}
    entries_out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "entry_uid": r["entry_uid"],
            "scan_uid": r["scan_uid"],
            "scan_index": r["scan_index"],
            "archival_citation": format_archival_citation(vol_dict, scan_index=r["scan_index"]),
            "record_type": r["record_type"],
            "event_date_iso": r["event_date_iso"],
            "settlement": r["settlement"],
            "house_number": r["house_number"],
            "title": r["title"],
            "final_tier": r["final_tier"],
            "final_q_score": r["final_q_score"],
            "t2_reason": r.get("t2_reason") or "",
            "model_diversity": int(r.get("model_diversity") or 1),
            "has_dispute": bool(r["has_dispute"]),
            "crop_box": json.loads(r["crop_box_json"]) if r["crop_box_json"] else None,
            "permalink": r["permalink"],
        }
        if r["final_tier"] in ("T2", "T3", "T4") or reveal_draft:
            item["merged_orig"] = r["merged_orig"]
            item["merged_cs"] = r["merged_cs"]
            item["merged_summary"] = r["merged_summary"]
            item["persons"] = json.loads(r["persons_json"] or "[]")
            if r["has_dispute"]:
                item["dispute_details"] = json.loads(r["dispute_details_json"] or "{}")
        else:
            item["verification_instruction"] = (
                "Záznam je zatím pouze ve stavu T1 (první návrh agenta). "
                "Pro prevenci potvrzovacího zkreslení proveď nejprve vlastní nezávislé přečtení ze skenu "
                "a zapiš výsledek do dat zdrojového projektu (následně se načte přes `czarch.py sync-all`); "
                "navigační milníky svazku zapiš přes `submit_landmark`."
            )
        entries_out.append(item)

    return {
        "found": True,
        "volume_uid": vol_uid,
        "archival_citation": format_archival_citation(vol_dict, scan_index=scan_index),
        "scan_index": scan_index,
        "landmarks": landmarks,
        "entries": entries_out,
    }


def tool_search_archive_memory(db: CzarchDB, args: dict[str, Any]) -> dict[str, Any]:
    results = db.search_fts(
        args.get("query") or "",
        settlement=args.get("settlement") or "",
        house_number=args.get("house_number") or "",
        year_from=args.get("year_from"),
        year_to=args.get("year_to"),
        min_tier=args.get("min_tier") or "T1",
        public_only=bool(args.get("public_only", False)),
        limit=int(args.get("limit") or 20),
    )
    cleaned = [
        {
            "entry_uid": r["entry_uid"],
            "volume_uid": r["volume_uid"],
            "volume_signature": r["volume_signature"],
            "archival_citation": format_archival_citation(r, scan_index=r["scan_index"]),
            "scan_uid": r["scan_uid"],
            "scan_index": r["scan_index"],
            "record_type": r["record_type"],
            "event_date_iso": r["event_date_iso"],
            "settlement": r["settlement"],
            "house_number": r["house_number"],
            "title": r["title"],
            "final_tier": r["final_tier"],
            "final_q_score": r["final_q_score"],
            "has_dispute": bool(r["has_dispute"]),
            "merged_summary": r["merged_summary"],
            "permalink": r["permalink"],
        }
        for r in results
    ]
    return {"count": len(cleaned), "results": cleaned}


def tool_get_scribe_profile(db: CzarchDB, args: dict[str, Any]) -> dict[str, Any]:
    prof = build_scribe_profile(db, args.get("volume_or_url") or "")
    fmt = (args.get("format") or "json").lower()
    if fmt == "markdown":
        return {"found": prof.get("found", False), "markdown": format_scribe_profile_markdown(prof)}
    return prof


def tool_submit_reading(db: CzarchDB, args: dict[str, Any], commons_dir: Path | None = None) -> dict[str, Any]:
    vol_query = args.get("volume_or_url") or ""
    vol_uid = db.resolve_or_register_volume(
        svazek_text=vol_query,
        url=vol_query if "://" in vol_query else "",
        settlement=args.get("settlement") or "",
        record_type=args.get("record_type"),
    )
    scan_idx = int(args["scan_index"]) if args.get("scan_index") is not None else None
    vol_row = db.conn.execute("SELECT url FROM volumes WHERE volume_uid = ?", (vol_uid,)).fetchone()
    vol_url = (vol_row["url"] if vol_row else "") or (vol_query if "://" in vol_query else "")

    scan_uid = db.upsert_scan(volume_uid=vol_uid, scan_index=scan_idx, permalink=vol_url)
    datum_raw = args.get("event_date_raw") or ""
    date_iso, event_year = parse_historical_date(datum_raw)
    rtype = (args.get("record_type") or "J").strip().upper()[:1]
    orig_text = args.get("orig_text") or ""
    cs_text = args.get("cs_text") or ""
    summary_text = args.get("summary_text") or ""
    st = args.get("source_status") or "doc"

    priv = evaluate_public_eligibility(rtype, event_year, url=vol_url, source_status=st, svazek_text=vol_uid)
    q_score, uflags = score_single_reading(
        orig_text=orig_text,
        cs_text=cs_text,
        summary_text=summary_text,
        source_status=st,
        has_crop_box=bool(args.get("crop_box")),
        settlement=args.get("settlement") or "",
        read_method=args.get("read_method") or "mcp_agent",
        record_type=rtype,
        event_year=event_year,
        persons=args.get("persons") or [],
    )
    rec_key = args.get("source_record_key") or f"mcp_{stable_hash(vol_uid, str(scan_idx), args.get('source_project', 'agent'), orig_text[:60], length=10)}"
    rid = db.upsert_reading(
        {
            "volume_uid": vol_uid,
            "scan_uid": scan_uid,
            "scan_index": scan_idx,
            "source_project": args.get("source_project") or "mcp-agent",
            "source_adapter": "mcp",
            "source_record_key": rec_key,
            "model_id": args.get("model_id") or "mcp-client",
            "read_method": args.get("read_method") or "mcp_agent",
            "record_type": rtype,
            "event_date_raw": datum_raw,
            "event_date_iso": date_iso,
            "event_year": event_year,
            "settlement": args.get("settlement") or "",
            "house_number": str(args.get("house_number") or ""),
            "title": args.get("title") or f"{rtype} sn. {scan_idx}",
            "orig_text": orig_text,
            "cs_text": cs_text,
            "summary_text": summary_text,
            "structured": {
                "persons": args.get("persons") or [],
                "dates": extract_all_full_dates(f"{datum_raw}\n{orig_text}\n{summary_text}"),
                "house_numbers": [str(args["house_number"])] if args.get("house_number") else [],
            },
            "crop_box": args.get("crop_box"),
            "source_status": st,
            "uncertainty_flags": uflags,
            "q_score": q_score,
            "tier": "T1",
            "permalink": vol_url,
            "is_public_eligible": 1 if priv.eligible else 0,
            "privacy_reason": priv.reason,
            "matriky_index_eligible": 1 if priv.matriky_index_eligible else 0,
        }
    )
    cons_stats = recompute_consensus(db)
    ce = db.conn.execute(
        "SELECT ce.entry_uid, ce.final_tier, ce.final_q_score, ce.has_dispute FROM readings r JOIN consensus_entries ce ON r.entry_uid = ce.entry_uid WHERE r.reading_id = ?",
        (rid,),
    ).fetchone()
    if args.get("sync_commons") and commons_dir is not None and priv.eligible:
        export_to_commons(db, commons_dir)
    return {
        "reading_id": rid,
        "entry_uid": ce["entry_uid"] if ce else None,
        "final_tier": ce["final_tier"] if ce else "T1",
        "final_q_score": ce["final_q_score"] if ce else q_score,
        "has_dispute": bool(ce["has_dispute"]) if ce else False,
        "is_public_eligible": priv.eligible,
        "privacy_reason": priv.reason,
        "consensus_summary": cons_stats,
    }


def tool_submit_landmark(db: CzarchDB, args: dict[str, Any], commons_dir: Path | None = None) -> dict[str, Any]:
    vol_query = args.get("volume_or_url") or ""
    vol_uid = db.resolve_or_register_volume(
        svazek_text=vol_query,
        url=vol_query if "://" in vol_query else "",
        settlement=args.get("place") or "",
    )
    lid = db.upsert_landmark(
        volume_uid=vol_uid,
        scan_index=int(args["scan_index"]) if args.get("scan_index") is not None else None,
        scan_end=int(args["scan_end"]) if args.get("scan_end") is not None else None,
        landmark_type=args.get("landmark_type") or "year_start",
        record_type=args.get("record_type") or "",
        year_from=args.get("year_from"),
        year_to=args.get("year_to"),
        place=args.get("place") or "",
        house_number=args.get("house_number") or "",
        letters=args.get("letters") or "",
        note=args.get("note") or "",
        source_project=args.get("source_project") or "mcp-agent",
        is_public_eligible=1,
    )
    if args.get("sync_commons") and commons_dir is not None:
        export_to_commons(db, commons_dir)
    return {"landmark_id": lid, "volume_uid": vol_uid, "tier": "T0"}


SUBMIT_READING_SPEC: dict[str, Any] = {
    "name": "submit_reading",
    "description": "Uloží nové přečtení zápisu do databáze czarch (přes Privacy Gate) a okamžitě vyhodnotí shodu či spor s jinými agenty (T1 -> T2).",
    "inputSchema": {
        "type": "object",
        "properties": {
            "volume_or_url": {"type": "string"},
            "scan_index": {"type": "integer"},
            "record_type": {"type": "string"},
            "event_date_raw": {"type": "string"},
            "settlement": {"type": "string"},
            "house_number": {"type": "string"},
            "orig_text": {"type": "string"},
            "cs_text": {"type": "string"},
            "summary_text": {"type": "string"},
            "source_project": {"type": "string"},
            "model_id": {"type": "string"},
            "crop_box": {"type": "array", "items": {"type": "number"}},
            "sync_commons": {"type": "boolean", "default": False},
        },
        "required": ["volume_or_url", "scan_index", "record_type"],
    },
}

HYBRID_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "lookup_volume",
        "description": "Vyhledá archivní svazky pro obec, rok a druh pramene, vrátí T0 orientační body a odhad startovního snímku bez nutnosti listovat archivem.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "description": "Název obce nebo osady (např. Dlouhomilov, Medelské, Benkov, České Petrovice, Leština)."},
                "year": {"type": "integer", "description": "Cílový rok zápisu pro interpolaci startovního snímku."},
                "record_type": {"type": "string", "description": "Druh pramene: N, O, Z, I, S, G, K."},
            },
            "required": ["place"],
        },
    },
    {
        "name": "lookup_scan",
        "description": "Zkontroluje již přečtené zápisy na konkrétním snímku svazku včetně Q-Score, stupně T1–T4 a sporných míst.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "volume_or_url": {"type": "string", "description": "Kanonické URI svazku, permalink URL nebo signatura (např. Zá II 10, sign. 23-1)."},
                "scan_index": {"type": "integer", "description": "Pořadové číslo snímku v badatelně."},
                "reveal_draft": {"type": "boolean", "description": "Zobrazit i neověřený text stupně T1 (výchozí false pro prevenci potvrzovacího zkreslení)."},
            },
            "required": ["volume_or_url"],
        },
    },
    {
        "name": "search_archive_memory",
        "description": "Fulltextové vyhledávání napříč všemi přepisy, jmény, obcemi a čísly popisnými v databázi czarch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "settlement": {"type": "string"},
                "house_number": {"type": "string"},
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "min_tier": {"type": "string", "default": "T1"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_scribe_profile",
        "description": "Vrátí písařský tahák pro konkrétní svazek (jazyk, sloupce, faráře, častá příjmení, zkratky a few-shot vzory).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "volume_or_url": {"type": "string"},
                "format": {"type": "string", "enum": ["json", "markdown"], "default": "markdown"},
            },
            "required": ["volume_or_url"],
        },
    },
    {
        "name": "submit_landmark",
        "description": "Uloží T0 orientační bod svazku (začátek roku, obce, rejstříku nebo prázdný/negativní rozsah snímků).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "volume_or_url": {"type": "string"},
                "scan_index": {"type": "integer"},
                "scan_end": {"type": "integer"},
                "landmark_type": {"type": "string"},
                "record_type": {"type": "string"},
                "year_from": {"type": "integer"},
                "year_to": {"type": "integer"},
                "place": {"type": "string"},
                "letters": {"type": "string"},
                "note": {"type": "string"},
                "source_project": {"type": "string"},
                "sync_commons": {"type": "boolean", "default": False},
            },
            "required": ["volume_or_url", "scan_index", "landmark_type"],
        },
    },
]

FULL_TOOLS_SPEC: list[dict[str, Any]] = [*HYBRID_TOOLS_SPEC, SUBMIT_READING_SPEC]
TOOLS_SPEC: list[dict[str, Any]] = FULL_TOOLS_SPEC


class CzarchMCPServer:
    """Lehký bezstavový MCP server přes stdio (JSON-RPC 2.0)."""

    def __init__(
        self,
        db: CzarchDB,
        commons_dir: Path | None = None,
        allow_reading_writes: bool = False,
    ) -> None:
        self.db = db
        self.commons_dir = commons_dir
        self.allow_reading_writes = allow_reading_writes

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if req_id is None:
            # Notifikace typu notifications/initialized nevyžaduje odpověď
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "czarch", "version": "0.2.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            tools = FULL_TOOLS_SPEC if self.allow_reading_writes else HYBRID_TOOLS_SPEC
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                if name == "lookup_volume":
                    res = tool_lookup_volume(self.db, args)
                elif name == "lookup_scan":
                    res = tool_lookup_scan(self.db, args)
                elif name == "search_archive_memory":
                    res = tool_search_archive_memory(self.db, args)
                elif name == "get_scribe_profile":
                    res = tool_get_scribe_profile(self.db, args)
                elif name == "submit_reading":
                    if not self.allow_reading_writes:
                        return {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {
                                "code": -32601,
                                "message": (
                                    "Nástroj submit_reading je v hybridním režimu vypnutý: "
                                    "přepisy ukládej do souborů projektu a načti je přes `czarch.py sync-all` "
                                    "(nebo spusť server s parametrem `--allow-reading-writes`)."
                                ),
                            },
                        }
                    res = tool_submit_reading(self.db, args, commons_dir=self.commons_dir)
                elif name == "submit_landmark":
                    res = tool_submit_landmark(self.db, args, commons_dir=self.commons_dir)
                else:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Neznámý nástroj: {name}"},
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Chyba nástroje {name}: {exc}"}],
                        "isError": True,
                    },
                }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Neznámá metoda: {method}"}}


def run_stdio_server(
    db_path: str | Path,
    commons_dir: str | Path | None = None,
    allow_reading_writes: bool = False,
) -> None:
    """Spustí MCP server čtoucí JSON-RPC řádky ze stdin a zapisující na stdout."""
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    db = CzarchDB(db_path)
    srv = CzarchMCPServer(
        db,
        Path(commons_dir) if commons_dir else None,
        allow_reading_writes=allow_reading_writes,
    )
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            else:
                resp = srv.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        db.close()
