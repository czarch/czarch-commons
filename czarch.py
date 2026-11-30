#!/usr/bin/env python3
"""czarch (`czarch.py`) — centrální CLI pro sběr, hodnocení kvality, MCP a archivní exporty."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from czarch.adapters import (
    ingest_ceske_petrovice_project,
    ingest_dlouhomilov_project,
    ingest_sarson_project,
    ingest_vzoha_project,
)
from czarch.commons import export_to_commons, import_from_commons
from czarch.config import load_optional_alias_map, run_sync_all
from czarch.db import CzarchDB
from czarch.exporters import (
    export_alto_xml,
    export_archive_csv,
    export_htr_dataset,
    export_iiif_annotations,
    export_page_xml,
    export_upstream_sdileni,
    generate_userscript,
)
from czarch.korektovna import run_server
from czarch.korektovna.server import compute_stats
from czarch.mcp_server import (
    run_stdio_server,
    tool_get_scribe_profile,
    tool_lookup_scan,
    tool_lookup_volume,
    tool_search_archive_memory,
)
from czarch.quality import recompute_consensus
from czarch.reports import build_corrections_data, format_corrections_markdown
from czarch.util import ensure_utf8_stdio, safe_write_text

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data_local" / "czarch.db"
DEFAULT_CONFIG = ROOT / "data_local" / "projects.json"
DEFAULT_COMMONS = ROOT / "commons"
DEFAULT_EXPORTS = ROOT / "exports"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="czarch.py", description="czarch — sdílená vrstva přepisů pro skilly a archivy")
    p.add_argument("--db", default=str(DEFAULT_DB), help="Cesta k lokální SQLite databázi")
    p.add_argument("--commons", default=str(DEFAULT_COMMONS), help="Cesta ke složce Git Commons")
    p.add_argument("--exports", default=str(DEFAULT_EXPORTS), help="Cesta k výstupní složce exportů")
    sub = p.add_subparsers(dest="cmd", required=True)

    ing = sub.add_parser("ingest", help="Načte data ze zdrojového projektu a přepočítá konsenzus")
    grp = ing.add_mutually_exclusive_group(required=True)
    grp.add_argument("--sarson", help="Cesta ke kořenu projektu rodokmen/genealog (sarsonj)")
    grp.add_argument("--vzoha", help="Cesta ke kořenu projektu dejiny-domu (vzoha)")
    grp.add_argument("--dlouhomilov", help="Cesta ke kořenu projektu Dlouhomilov (houses.js)")
    grp.add_argument("--ceske-petrovice", help="Cesta ke kořenu projektu Ceske_Petrovice (ARON)")
    ing.add_argument("--name", default=None, help="Volitelný název zdrojového projektu")
    ing.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

    sa = sub.add_parser("sync-all", help="Synchronizuje všechny projekty z projects.json, vyčistí staré zdroje a přegeneruje exporty")
    sa.add_argument("--config", default=str(DEFAULT_CONFIG), help="Cesta ke konfiguraci projects.json")
    sa.add_argument("--min-tier", default="T1", choices=("T1", "T2", "T3", "T4"))
    sa.add_argument("--api-base", default="http://127.0.0.1:8765")

    sub.add_parser("stats", help="Vypíše souhrnné statistiky databáze czarch")
    sc_exp = sub.add_parser("sync-commons", help="Zapíše veřejné záznamy z SQLite DB do Git Commons (commons/)")
    sc_exp.add_argument("--config", default=str(DEFAULT_CONFIG), help="Volitelná cesta k projects.json pro mapování přezdívek")
    sub.add_parser("import-commons", help="Načte Git Commons (commons/) do lokální SQLite DB")

    lv = sub.add_parser("lookup-volume", help="Vyhledá svazky a T0 orientační body pro obec")
    lv.add_argument("place")
    lv.add_argument("--year", type=int, default=None)
    lv.add_argument("--type", dest="record_type", default="")

    ls = sub.add_parser("lookup-scan", help="Zobrazí záznamy a T0 body pro konkrétní snímek")
    ls.add_argument("volume_or_url")
    ls.add_argument("--scan", type=int, default=None)
    ls.add_argument("--reveal-draft", action="store_true")

    sr = sub.add_parser("search", help="Fulltextové vyhledávání v czarch (FTS5)")
    sr.add_argument("query")
    sr.add_argument("--settlement", default="")
    sr.add_argument("--house", default="")
    sr.add_argument("--min-tier", default="T1")
    sr.add_argument("--limit", type=int, default=20)

    sc = sub.add_parser("scribe", help="Vygeneruje písařský tahák svazku")
    sc.add_argument("volume_or_url")
    sc.add_argument("--format", choices=("markdown", "json"), default="markdown")

    vf = sub.add_parser("verify", help="Ruční ověření / schválení záznamu na stupeň T3 nebo T4")
    vf.add_argument("entry_uid")
    vf.add_argument("--tier", choices=("T3", "T4"), default="T3")
    vf.add_argument("--reviewer", default="badatel-cli")
    vf.add_argument("--orig", default="")
    vf.add_argument("--cs", default="")
    vf.add_argument("--note", default="")

    ef = sub.add_parser("export-fixes", help="Vyexportuje přehled ověřených oprav a sporů z Korektovny pro zdrojové projekty")
    ef.add_argument("--format", choices=("markdown", "json"), default="markdown")
    ef.add_argument("--out", default=None, help="Volitelná výstupní cesta (výchozí data_local/opravy_pro_projekty.*)")

    ea = sub.add_parser("export-archive", help="Export ALTO-XML, PAGE-XML, CSV rejstříků, IIIF a Userscriptu")
    ea.add_argument("--min-tier", default="T1", choices=("T1", "T2", "T3", "T4"))
    ea.add_argument("--api-base", default="http://127.0.0.1:8765")

    sub.add_parser("export-upstream", help="Export kompatibilních dat pro ondrnovy/mapa-matrik a pe-pan/matriky-index")

    eh = sub.add_parser("export-htr", help="Export HTR Ground-Truth datasetu (Kraken + Transkribus)")
    eh.add_argument("--min-tier", default="T3", choices=("T1", "T2", "T3", "T4"))
    eh.add_argument("--include-t2", action="store_true")
    eh.add_argument("--extract-local-crops", action="store_true")

    sv = sub.add_parser("serve", help="Spustí webovou Korektovnu a REST API pro Userscript")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--config", default=str(DEFAULT_CONFIG), help="Cesta ke konfiguraci projects.json pro tlačítko sync-all")

    mc = sub.add_parser("mcp", help="Spustí MCP server přes stdio (JSON-RPC 2.0)")
    mc.add_argument(
        "--allow-reading-writes",
        action="store_true",
        help="Povolí přímý zápis přepisů přes MCP nástroj submit_reading (výchozí je hybridní režim: čtení + submit_landmark).",
    )
    return p


def main() -> int:
    ensure_utf8_stdio()
    args = _build_parser().parse_args()
    exports_dir = Path(args.exports)
    commons_dir = Path(args.commons)

    if args.cmd == "mcp":
        run_stdio_server(
            args.db,
            commons_dir=commons_dir,
            allow_reading_writes=bool(args.allow_reading_writes),
        )
        return 0

    if args.cmd == "serve":
        cfg_p = Path(args.config) if args.config else None
        run_server(
            args.db,
            host=args.host,
            port=args.port,
            commons_dir=commons_dir,
            exports_dir=exports_dir,
            config_path=cfg_p,
        )
        return 0

    if args.cmd == "sync-all":
        res = run_sync_all(
            args.db,
            commons_dir,
            exports_dir,
            args.config,
            min_tier=args.min_tier,
            api_base=args.api_base,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    db = CzarchDB(args.db)
    try:
        if args.cmd == "ingest":
            if args.sarson:
                ing_res = ingest_sarson_project(db, args.sarson, project_name=args.name, reference_year=args.reference_year)
            elif args.vzoha:
                ing_res = ingest_vzoha_project(db, args.vzoha, project_name=args.name, reference_year=args.reference_year)
            elif args.ceske_petrovice:
                ing_res = ingest_ceske_petrovice_project(db, args.ceske_petrovice, project_name=args.name, reference_year=args.reference_year)
            else:
                ing_res = ingest_dlouhomilov_project(db, args.dlouhomilov, project_name=args.name, reference_year=args.reference_year)
            cons_res = recompute_consensus(db)
            print(json.dumps({"ingest": ing_res, "consensus": cons_res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "stats":
            print(json.dumps(compute_stats(db), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "sync-commons":
            alias_map = load_optional_alias_map(args.config)
            res = export_to_commons(db, commons_dir, alias_map=alias_map)
            print(json.dumps({"sync_commons": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "import-commons":
            res = import_from_commons(db, commons_dir)
            print(json.dumps({"import_commons": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "lookup-volume":
            res = tool_lookup_volume(db, {"place": args.place, "year": args.year, "record_type": args.record_type})
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "lookup-scan":
            res = tool_lookup_scan(db, {"volume_or_url": args.volume_or_url, "scan_index": args.scan, "reveal_draft": args.reveal_draft})
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "search":
            res = tool_search_archive_memory(
                db,
                {
                    "query": args.query,
                    "settlement": args.settlement,
                    "house_number": args.house,
                    "min_tier": args.min_tier,
                    "limit": args.limit,
                },
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "scribe":
            res = tool_get_scribe_profile(db, {"volume_or_url": args.volume_or_url, "format": args.format})
            if args.format == "markdown":
                print(res.get("markdown", ""))
            else:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "verify":
            vid = db.save_verification(
                entry_uid=args.entry_uid,
                target_tier=args.tier,
                reviewer=args.reviewer,
                chosen_orig=args.orig,
                chosen_cs=args.cs,
                note=args.note,
            )
            cons = recompute_consensus(db)
            print(json.dumps({"verification_id": vid, "consensus": cons}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "export-fixes":
            data = build_corrections_data(db)
            ext = "json" if args.format == "json" else "md"
            out_path = Path(args.out) if args.out else (ROOT / "data_local" / f"opravy_pro_projekty.{ext}")
            content = json.dumps(data, ensure_ascii=False, indent=2) + "\n" if args.format == "json" else format_corrections_markdown(data)
            safe_write_text(out_path, content)
            print(json.dumps({"output": str(out_path), "totals": data["totals"]}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "export-archive":
            alto_res = export_alto_xml(db, exports_dir / "alto", min_tier=args.min_tier)
            page_res = export_page_xml(db, exports_dir / "page_xml", min_tier=args.min_tier)
            csv_res = export_archive_csv(db, exports_dir / "indexes", min_tier=args.min_tier)
            iiif_res = export_iiif_annotations(db, exports_dir / "iiif")
            us_path = generate_userscript(exports_dir / "userscript" / "czarch.user.js", api_base=args.api_base)
            print(
                json.dumps(
                    {
                        "alto": alto_res,
                        "page_xml": page_res,
                        "csv": csv_res,
                        "iiif": iiif_res,
                        "userscript": str(us_path),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.cmd == "export-upstream":
            res = export_upstream_sdileni(db, exports_dir / "upstream_sdileni")
            print(json.dumps({"upstream_sdileni": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "export-htr":
            res = export_htr_dataset(
                db,
                exports_dir / "htr_groundtruth",
                min_tier=args.min_tier,
                include_t2=args.include_t2,
                extract_local_crops=args.extract_local_crops,
            )
            print(json.dumps({"htr_groundtruth": res}, ensure_ascii=False, indent=2))
            return 0

    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
