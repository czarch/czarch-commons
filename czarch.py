#!/usr/bin/env python3
"""czarch (`czarch.py`) — centrální CLI pro sběr, hodnocení kvality, MCP a archivní exporty."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from czarch.adapters import (
    ingest_ceske_petrovice_project,
    ingest_dlouhomilov_project,
    ingest_mapa_matrik,
    ingest_matriky_index,
    ingest_sarson_project,
    ingest_vzoha_project,
)
from czarch.benchmark import evaluate_benchmark_dataset, format_benchmark_markdown
from czarch.commons import export_to_commons, import_from_commons
from czarch.config import load_optional_alias_map, load_optional_upstream_options, run_export_data, run_sync_all
from czarch.contributions import export_contribution, import_contributions, validate_contributions
from czarch.db import CzarchDB
from czarch.exporters import (
    export_alto_xml,
    export_archive_csv,
    export_htr_dataset,
    export_iiif_annotations,
    export_page_xml,
    export_rocrate,
    export_upstream_sdileni,
    generate_userscript,
    validate_rocrate,
    validate_upstream_export,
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
from czarch.nrp import DEFAULT_NRP_API_URL, DEFAULT_NRP_COMMUNITY, publish_to_nrp
from czarch.quality import recompute_consensus
from czarch.reports import build_corrections_data, format_corrections_markdown
from czarch.review_cards import build_review_card_data, render_review_card_html, render_review_card_markdown
from czarch.sync_remote import DEFAULT_SNAPSHOT_URL, build_public_snapshot, pull_public_snapshot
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

    sa = sub.add_parser("sync-all", help="Synchronizuje všechny projekty z projects.json, vyčistí staré zdroje, přegeneruje exporty a (pokud je nastaveno data_repo) exportuje do czarch-data (<archiv>/<typ>/<lokace>/)")
    sa.add_argument("--config", default=str(DEFAULT_CONFIG), help="Cesta ke konfiguraci projects.json")
    sa.add_argument("--min-tier", default="T1", choices=("T1", "T2", "T3", "T4"))
    sa.add_argument("--api-base", default="http://127.0.0.1:8765")
    sa.add_argument("--contributions-dir", default=None, help="Volitelný cílový kořen datového repozitáře (přepíše data_repo z projects.json)")
    sa.add_argument("--no-contributions", action="store_true", help="Přeskočí automatický export do datového repozitáře czarch-data")

    ed = sub.add_parser("export-data", help="Synchronizuje aktivní projekty z projects.json a vyexportuje je do czarch-data (<archiv>/<typ>/<lokace>/) včetně validace Privacy Gate")
    ed.add_argument("--config", default=str(DEFAULT_CONFIG), help="Cesta ke konfiguraci projects.json")
    ed.add_argument("--out", default=None, help="Volitelný cílový kořen datového repozitáře (výchozí data_repo z projects.json)")
    ed.add_argument("--no-ingest", action="store_true", help="Pouze vyexportuje aktuální obsah lokální DB bez nového ingestu zdrojových projektů")
    ed.add_argument("--no-clean", action="store_true", help="Nemazat staré .jsonl soubory v archivních složkách")
    ed.add_argument("--exclude-types", nargs="*", default=None, help="Volitelný seznam typů pramenů vyřazených z czarch-data (např. matriky; 'none' filtr vypne)")
    ed.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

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

    rc = sub.add_parser("export-review-card", help="Vyexportuje samostatnou kartu jednoho záznamu pro externí archivní revizi (T4)")
    rc.add_argument("entry_uid")
    rc.add_argument("--format", choices=("html", "markdown", "json"), default="html")
    rc.add_argument("--question", default="", help="Volitelný paleografický dotaz ke kontrole")
    rc.add_argument("--out", default=None, help="Výstupní cesta (výchozí exports/review_cards/<entry_uid>.<ext>)")

    bm = sub.add_parser("benchmark", help="Vyhodnotí evaluační benchmark přepisu archiválií (CER / WER)")
    bm.add_argument("dataset", help="Cesta k JSON souboru benchmarku")
    bm.add_argument("--format", choices=("markdown", "json"), default="markdown")
    bm.add_argument("--out", default=None, help="Volitelná výstupní cesta souboru")

    ea = sub.add_parser("export-archive", help="Export ALTO-XML, PAGE-XML, CSV rejstříků, IIIF a Userscriptu")
    ea.add_argument("--min-tier", default="T1", choices=("T1", "T2", "T3", "T4"))
    ea.add_argument("--api-base", default="http://127.0.0.1:8765")

    eu = sub.add_parser("export-upstream", help="Export kompatibilních dat pro ondrnovy/mapa-matrik a pe-pan/matriky-index")
    eu.add_argument("--config", default=str(DEFAULT_CONFIG), help="Volitelná cesta k projects.json pro výchozí parametry upstream_export")
    eu.add_argument("--out", default=None, help="Volitelná výstupní složka (výchozí exports/upstream_sdileni)")
    eu.add_argument("--volumes", nargs="*", default=None, help="Volitelný filtr svazků (podřetězec URI, signatury nebo URL)")
    eu.add_argument("--by", default=None, help="Identifikátor přispěvatele pro mapa-matrik (`by`; výchozí z projects.json nebo 'czarch')")
    eu.add_argument("--reader", default=None, help="Jméno čtenáře do sloupce `cetl` v matriky-index (výchozí z projects.json)")
    eu.add_argument("--default-model", default=None, help="Výchozí id/effort modelu pro neúplné záznamy modelu (výchozí z projects.json)")
    eu.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")
    eu.add_argument("--validate", action="store_true", help="Zkontroluje vyexportované soubory proti pravidlům upstream repozitářů")

    iu = sub.add_parser("import-upstream", help="Read-only načtení lokálních klonů ondrnovy/mapa-matrik (CC0) a pe-pan/matriky-index (CC BY 4.0) do lokální cache")
    iu.add_argument("--mapa-matrik", default="", help="Cesta k lokálnímu klonu ondrnovy/mapa-matrik")
    iu.add_argument("--matriky-index", default="", help="Cesta k lokálnímu klonu pe-pan/matriky-index")
    iu.add_argument("--archives", nargs="*", default=None, help="Volitelný filtr archivů")
    iu.add_argument("--only-disputes", action="store_true", help="Z matriky-index načte jen zápisy s >= 2 nezávislými čtenáři pro Korektovnu")
    iu.add_argument("--limit", type=int, default=None, help="Volitelný limit svazků / knih")
    iu.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

    eh = sub.add_parser("export-htr", help="Export HTR Ground-Truth datasetu (Kraken + Transkribus)")
    eh.add_argument("--min-tier", default="T3", choices=("T1", "T2", "T3", "T4"))
    eh.add_argument("--include-t2", action="store_true")
    eh.add_argument("--extract-local-crops", action="store_true")

    ct = sub.add_parser("contribute", help="Export append-only příspěvku po Privacy Gate pro Pull Request do contributions/<přispěvatel>/<archiv>/")
    ct.add_argument("--contributor", required=True, help="Veřejná přezdívka přispěvatele (např. obec-dlouhomilov)")
    ct.add_argument("--out", default=str(ROOT / "contributions"), help="Cílový kořen contributions/")
    ct.add_argument("--config", default=str(DEFAULT_CONFIG), help="Volitelná cesta k projects.json pro mapování přezdívek")
    ct.add_argument("--projects", nargs="*", default=None, help="Volitelný filtr zdrojových projektů")
    ct.add_argument("--no-clean", action="store_true", help="Nemazat staré .jsonl soubory ve složce přispěvatele")
    ct.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

    vc = sub.add_parser("validate-contributions", help="CI validace datového repozitáře (<archiv>/<typ>/<lokace>/ i starší contributions/): Privacy Gate, 0 skenů, schémata")
    vc.add_argument("--dir", default=str(ROOT / "contributions"), help="Cesta ke kořenu datového repozitáře (nebo contributions/)")
    vc.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

    ic = sub.add_parser("import-contributions", help="Zvaliduje a načte datový strom (<archiv>/<typ>/<lokace>/ i starší contributions/) do databáze czarch")
    ic.add_argument("--dir", default=str(ROOT / "contributions"), help="Cesta ke kořenu datového repozitáře (nebo contributions/)")
    ic.add_argument("--reference-year", type=int, default=None, help="Referenční rok pro kontrolu lhůt")

    bs = sub.add_parser("build-snapshot", help="Sestaví veřejný gzipovaný SQLite snapshot (czarch-public.db.gz)")
    bs.add_argument("--out", default=str(DEFAULT_EXPORTS / "release" / "czarch-public.db.gz"), help="Výstupní .db.gz")
    bs.add_argument("--config", default=str(DEFAULT_CONFIG), help="Volitelná cesta k projects.json")

    pl = sub.add_parser("pull", help="Stáhne veřejný snapshot (GitHub Release / lokální .db.gz) a bezpečně ho sloučí do lokální DB")
    pl.add_argument("--url", default=DEFAULT_SNAPSHOT_URL, help="URL nebo cesta k czarch-public.db.gz")
    pl.add_argument("--sha256", default="", help="Volitelný očekávaný SHA-256 hash snapshotu")

    er = sub.add_parser("export-rocrate", help="Exportuje veřejnou sadu jako RO-Crate 1.1 + NRP metadata")
    er.add_argument("--out", default=str(DEFAULT_EXPORTS / "rocrate"), help="Cílová složka RO-Crate balíčku")
    er.add_argument("--version", default="", help="Verze vydání (výchozí YYYY.MM)")
    er.add_argument("--title", default="", help="Název datové sady")
    er.add_argument("--creator", default="Karel Berka", help="Jméno kurátora / autora balíčku")
    er.add_argument("--orcid", default="", help="Volitelné ORCID kurátora")
    er.add_argument("--min-tier", default="T1", choices=("T1", "T2", "T3", "T4"))
    er.add_argument("--volume", default="", help="Volitelný filtr konkrétního svazku (URI, URL nebo signatura)")
    er.add_argument("--community", default=DEFAULT_NRP_COMMUNITY, help="Slug komunity v NRP")
    er.add_argument("--no-zip", action="store_true", help="Nevytvářet zabalený archiv czarch-rocrate.zip")
    er.add_argument("--config", default=str(DEFAULT_CONFIG), help="Volitelná cesta k projects.json pro mapování přezdívek")

    vr = sub.add_parser("validate-rocrate", help="Zkontroluje RO-Crate 1.1 balíček (schéma, CC0-1.0, 0 skenů, 0 soukromých cest)")
    vr.add_argument("crate_dir", nargs="?", default=str(DEFAULT_EXPORTS / "rocrate"), help="Složka RO-Crate balíčku")

    pn = sub.add_parser("publish-nrp", help="Nahraje RO-Crate 1.1 balíček do komunity NRP přes InvenioRDM REST API")
    pn.add_argument("crate_dir", nargs="?", default=str(DEFAULT_EXPORTS / "rocrate"), help="Složka RO-Crate balíčku")
    pn.add_argument("--api-url", default=DEFAULT_NRP_API_URL, help="Základní URL InvenioRDM REST API")
    pn.add_argument("--token", default="", help="API token (výchozí proměnná prostředí NRP_API_TOKEN)")
    pn.add_argument("--community", default="", help="Slug komunity (výchozí z nrp-metadata.json)")
    pn.add_argument("--record-id", default="", help="ID existujícího záznamu pro vytvoření nové verze")
    pn.add_argument("--no-submit-review", action="store_true", help="Pouze nahrát draft bez odeslání do kurátorského schválení komunity")
    pn.add_argument("--dry-run", action="store_true", help="Pouze ověří balíček a vypíše kroky API bez odeslání")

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
            contributions_dir=args.contributions_dir,
            export_contributions=not args.no_contributions,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export-data":
        excl_types_arg: set[str] | None = None
        if args.exclude_types is not None:
            if len(args.exclude_types) == 1 and args.exclude_types[0].strip().lower() == "none":
                excl_types_arg = set()
            else:
                excl_types_arg = {t.strip().lower() for t in args.exclude_types if t.strip()}
        res = run_export_data(
            args.db,
            args.config,
            contributions_dir=args.out,
            excluded_types=excl_types_arg,
            ingest=not args.no_ingest,
            reference_year=args.reference_year,
            clean=not args.no_clean,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "validate-contributions":
        res = validate_contributions(args.dir, reference_year=args.reference_year)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "validate-rocrate":
        res = validate_rocrate(args.crate_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "publish-nrp":
        res = publish_to_nrp(
            args.crate_dir,
            api_url=args.api_url,
            token=args.token,
            community=args.community,
            existing_record_id=args.record_id,
            submit_review=not args.no_submit_review,
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "benchmark":
        rep = evaluate_benchmark_dataset(args.dataset)
        if args.format == "json":
            rendered = json.dumps(rep, ensure_ascii=False, indent=2) + "\n"
        else:
            rendered = format_benchmark_markdown(rep)
        if args.out:
            safe_write_text(Path(args.out), rendered)
            print(json.dumps({"output": str(args.out), "samples_count": rep["samples_count"], "systems": rep["systems"]}, ensure_ascii=False, indent=2))
        else:
            print(rendered)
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

        if args.cmd == "export-review-card":
            card = build_review_card_data(db, args.entry_uid, question=args.question, anonymize_sources=True)
            ext = "json" if args.format == "json" else ("md" if args.format == "markdown" else "html")
            out_path = Path(args.out) if args.out else (exports_dir / "review_cards" / f"{args.entry_uid}.{ext}")
            if args.format == "json":
                content = json.dumps(card, ensure_ascii=False, indent=2) + "\n"
            elif args.format == "markdown":
                content = render_review_card_markdown(card)
            else:
                content = render_review_card_html(card)
            safe_write_text(out_path, content)
            print(json.dumps({"output": str(out_path), "entry_uid": args.entry_uid, "archival_citation": card["archival_citation"]}, ensure_ascii=False, indent=2))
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
            up_out = Path(args.out) if args.out else (exports_dir / "upstream_sdileni")
            up_opts = load_optional_upstream_options(args.config)
            by_val = args.by if args.by is not None else (up_opts["by"] or "czarch")
            reader_val = args.reader if args.reader is not None else up_opts["reader"]
            model_val = args.default_model if args.default_model is not None else up_opts["default_model"]
            res = export_upstream_sdileni(
                db,
                up_out,
                volume_filters=args.volumes,
                contributor_by=by_val,
                reader_name=reader_val,
                default_model_effort=model_val,
                reference_year=args.reference_year,
            )
            payload: dict[str, object] = {"upstream_sdileni": res, "out": str(up_out)}
            if args.validate:
                payload["validation"] = validate_upstream_export(up_out, reference_year=args.reference_year)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if (not args.validate or payload["validation"]["ok"]) else 1

        if args.cmd == "import-upstream":
            if not (args.mapa_matrik or args.matriky_index):
                print(json.dumps({"error": "Zadejte alespoň --mapa-matrik nebo --matriky-index"}, ensure_ascii=False))
                return 2
            imp_out: dict[str, object] = {}
            if args.mapa_matrik:
                imp_out["mapa_matrik"] = ingest_mapa_matrik(
                    db,
                    args.mapa_matrik,
                    archives=args.archives,
                    limit_volumes=args.limit,
                )
            if args.matriky_index:
                imp_out["matriky_index"] = ingest_matriky_index(
                    db,
                    args.matriky_index,
                    archives=args.archives,
                    limit_books=args.limit,
                    only_disputes=args.only_disputes,
                    reference_year=args.reference_year,
                )
            imp_out["consensus"] = recompute_consensus(db)
            print(json.dumps(imp_out, ensure_ascii=False, indent=2))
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

        if args.cmd == "contribute":
            alias_map = load_optional_alias_map(args.config)
            res = export_contribution(
                db,
                args.out,
                contributor=args.contributor,
                alias_map=alias_map,
                source_projects=set(args.projects) if args.projects else None,
                reference_year=args.reference_year,
                clean=not args.no_clean,
            )
            print(json.dumps({"contribute": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "import-contributions":
            res = import_contributions(db, args.dir, reference_year=args.reference_year)
            print(json.dumps({"import_contributions": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "build-snapshot":
            alias_map = load_optional_alias_map(args.config)
            res = build_public_snapshot(db, args.out, alias_map=alias_map)
            print(json.dumps({"build_snapshot": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "pull":
            res = pull_public_snapshot(db, source=args.url, expected_sha256=args.sha256)
            print(json.dumps({"pull": res}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "export-rocrate":
            alias_map = load_optional_alias_map(args.config)
            res = export_rocrate(
                db,
                args.out,
                release_version=args.version,
                title=args.title,
                creator_name=args.creator,
                creator_orcid=args.orcid,
                min_tier=args.min_tier,
                volume_uid=args.volume,
                alias_map=alias_map,
                community_slug=args.community,
                make_zip=not args.no_zip,
            )
            print(json.dumps({"export_rocrate": res}, ensure_ascii=False, indent=2))
            return 0

    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
