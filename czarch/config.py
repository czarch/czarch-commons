"""Konfigurace lokálních projektů, veřejných přezdívek přispěvatelů a hromadná synchronizace `sync-all`."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from .adapters import (
    ingest_ceske_petrovice_project,
    ingest_dlouhomilov_project,
    ingest_mapa_matrik,
    ingest_matriky_index,
    ingest_sarson_project,
    ingest_vzoha_project,
)
from .commons import export_to_commons
from .contributions import export_archive_tree, validate_contributions
from .db import CzarchDB
from .exporters import (
    export_alto_xml,
    export_archive_csv,
    export_htr_dataset,
    export_iiif_annotations,
    export_page_xml,
    export_upstream_sdileni,
    generate_userscript,
    validate_upstream_export,
)
from .privacy import DEFAULT_EXCLUDED_EXPORT_ARCHIVES
from .quality import recompute_consensus


def load_projects_config(config_path: str | Path) -> dict[str, Any]:
    """Načte JSON konfiguraci lokálních projektů (včetně mapování přezdívek)."""
    p = Path(config_path)
    if not p.exists():
        raise FileNotFoundError(f"Konfigurační soubor projektů neexistuje: {p}")
    return json.loads(p.read_text(encoding="utf-8-sig"))


def load_optional_alias_map(config_path: str | Path | None) -> dict[str, str]:
    """Bezpečně načte mapu přezdívek z `projects.json`, pokud soubor existuje."""
    if not config_path:
        return {}
    p = Path(config_path)
    if not p.exists():
        return {}
    try:
        return build_alias_map(load_projects_config(p))
    except Exception:
        return {}


def build_alias_map(cfg: dict[str, Any]) -> dict[str, str]:
    """Vrátí mapování `{interni_nazev_projektu: verejna_prezdivka}`."""
    alias_map: dict[str, str] = {}
    for proj in cfg.get("projects") or []:
        name = str(proj.get("name") or "").strip()
        alias = str(proj.get("public_alias") or "").strip()
        if name and alias:
            alias_map[name] = alias
    return alias_map


def public_contributor_name(project: str, alias_map: dict[str, str] | None = None) -> str:
    """Převede interní název projektu na veřejnou přezdívku přispěvatele (pokud je nastavena)."""
    if alias_map and project in alias_map:
        return alias_map[project]
    return project


def resolve_contributions_dir(
    cfg: dict[str, Any],
    contributions_dir: str | Path | None = None,
) -> Path | None:
    """Určí cílový kořen datového repozitáře (`czarch-data` -> `<archiv>/<typ>/<lokace>/`)."""
    if contributions_dir:
        return Path(contributions_dir)
    if cfg.get("data_repo"):
        return Path(str(cfg["data_repo"]))
    if cfg.get("contributions_dir"):
        return Path(str(cfg["contributions_dir"]))
    return None


def resolve_excluded_data_repo_types(
    cfg: dict[str, Any],
    override: set[str] | None = None,
) -> set[str]:
    """Určí typy pramenů vyloučené z exportu do `czarch-data` (např. `matriky`, které patří do `pe-pan/matriky-index`)."""
    if override is not None:
        return {str(t).strip().lower() for t in override if str(t).strip()}
    raw = cfg.get("excluded_data_repo_types") or []
    return {str(t).strip().lower() for t in raw if str(t).strip()}


def resolve_upstream_export_options(cfg: dict[str, Any]) -> dict[str, str]:
    """Načte výchozí parametry pro `export-upstream` (`by`, `reader`, `default_model`) z `projects.json`."""
    up = cfg.get("upstream_export") if isinstance(cfg.get("upstream_export"), dict) else {}
    return {
        "by": str(up.get("by") or "").strip(),
        "reader": str(up.get("reader") or "").strip(),
        "default_model": str(up.get("default_model") or "").strip(),
    }


def load_optional_upstream_options(config_path: str | Path | None) -> dict[str, str]:
    """Bezpečně načte `upstream_export` z `projects.json`, pokud soubor existuje."""
    if not config_path:
        return {"by": "", "reader": "", "default_model": ""}
    p = Path(config_path)
    if not p.exists():
        return {"by": "", "reader": "", "default_model": ""}
    try:
        return resolve_upstream_export_options(load_projects_config(p))
    except Exception:
        return {"by": "", "reader": "", "default_model": ""}


def export_configured_contributions(
    db: CzarchDB,
    cfg: dict[str, Any],
    *,
    contributions_dir: str | Path | None = None,
    excluded_types: set[str] | None = None,
    reference_year: int | None = None,
    clean: bool = True,
) -> dict[str, Any]:
    """Vyexportuje a zvaliduje všechny aktivní projekty z `projects.json` do `<data_repo>/<archiv>/<typ>/<lokace>/`."""
    target = resolve_contributions_dir(cfg, contributions_dir)
    if not target:
        raise ValueError("V projects.json není nastaveno 'data_repo' ani 'contributions_dir' a nebylo zadáno --out.")

    projects = [p for p in (cfg.get("projects") or []) if p.get("enabled", True)]
    alias_map = build_alias_map(cfg)
    raw_excl = cfg.get("excluded_export_archives")
    excluded_archives = set(raw_excl) if raw_excl is not None else set(DEFAULT_EXCLUDED_EXPORT_ARCHIVES)
    excl_types = resolve_excluded_data_repo_types(cfg, excluded_types)
    enabled_names = {str(p.get("name") or "").strip() for p in projects if str(p.get("name") or "").strip()}
    extra_export_names = {
        str(x).strip() for x in (cfg.get("export_data_repo_projects") or []) if str(x).strip()
    }
    extra_export_prefixes = tuple(
        str(x).strip() for x in (cfg.get("export_data_repo_project_prefixes") or []) if str(x).strip()
    )
    if extra_export_names or extra_export_prefixes:
        enabled_names.update(extra_export_names)
        if extra_export_prefixes:
            for (proj_name,) in db.conn.execute(
                "SELECT DISTINCT source_project FROM readings UNION SELECT DISTINCT source_project FROM landmarks"
            ).fetchall():
                if (
                    proj_name
                    and proj_name.startswith(extra_export_prefixes)
                    and not proj_name.startswith("matriky-index")
                    and proj_name != "mapa-matrik"
                    and not proj_name.startswith("mapa-matrik:")
                ):
                    enabled_names.add(proj_name)

    exported = export_archive_tree(
        db,
        target,
        alias_map=alias_map,
        excluded_archives=excluded_archives,
        excluded_types=excl_types,
        source_projects=enabled_names or None,
        reference_year=reference_year,
        clean=clean,
        anonymize_sources=True,
    )

    validation = validate_contributions(target, reference_year=reference_year)
    if not validation["ok"]:
        raise ValueError(
            "Validace exportovaného datového stromu selhala:\n- " + "\n- ".join(validation["errors"][:20])
        )
    return {
        "data_dir": str(target),
        "export": exported,
        "validation": validation,
    }


def _retry_fs(fn: Any, *args: Any, retries: int = 8, delay: float = 0.15) -> bool:
    """Spustí souborovou operaci s opakováním při přechodném zámku Dropboxu (WinError 5/32)."""
    for attempt in range(retries):
        try:
            fn(*args)
            return True
        except PermissionError:
            if attempt + 1 >= retries:
                return False
            time.sleep(delay * (attempt + 1))
        except FileNotFoundError:
            return True
    return False


def _clean_generated_dirs(dirs: list[Path]) -> None:
    """Smaže před novým exportem staré generované soubory a prázdné podadresáře (odolně vůči Dropboxu)."""
    for d in dirs:
        if not d.exists():
            continue
        # Nejprve smazat všechny soubory, pak zdola nahoru složky
        for p in sorted(d.rglob("*"), key=lambda x: len(x.parts), reverse=True):
            if p.is_file() or p.is_symlink():
                _retry_fs(p.unlink)
            elif p.is_dir():
                _retry_fs(p.rmdir)
        if not _retry_fs(d.rmdir):
            _retry_fs(shutil.rmtree, d)


def sync_all_on_db(
    db: CzarchDB,
    commons_dir: str | Path,
    exports_dir: str | Path,
    cfg: dict[str, Any],
    *,
    min_tier: str = "T1",
    api_base: str = "http://127.0.0.1:8765",
    contributions_dir: str | Path | None = None,
    export_contributions: bool = True,
) -> dict[str, Any]:
    """Provede úplnou synchronizaci projektů, odstraní neaktivní testovací zdroje a přegeneruje exporty."""
    cdir = Path(commons_dir)
    edir = Path(exports_dir)
    projects = [p for p in (cfg.get("projects") or []) if p.get("enabled", True)]
    configured_names = {str(p.get("name") or "").strip() for p in projects if p.get("name")}
    preserved_names = {
        str(x).strip() for x in (cfg.get("preserved_projects") or []) if str(x).strip()
    }
    preserved_prefixes = tuple(
        str(x).strip() for x in (cfg.get("preserved_project_prefixes") or []) if str(x).strip()
    )
    alias_map = build_alias_map(cfg)
    raw_excl = cfg.get("excluded_export_archives")
    excluded_archives = set(raw_excl) if raw_excl is not None else set(DEFAULT_EXCLUDED_EXPORT_ARCHIVES)

    # 1) Vyčistit staré/testovací projekty, které nejsou v konfiguraci (kromě mcp-*, upstream a preserved_projects*)
    existing_projects = {
        r[0]
        for r in db.conn.execute(
            "SELECT DISTINCT source_project FROM readings UNION SELECT DISTINCT source_project FROM landmarks"
        ).fetchall()
        if r[0]
    }
    purged: dict[str, Any] = {}
    for proj_name in sorted(existing_projects):
        if (
            proj_name in configured_names
            or proj_name in preserved_names
            or (preserved_prefixes and proj_name.startswith(preserved_prefixes))
            or proj_name.startswith("mcp-")
            or proj_name == "mapa-matrik"
            or proj_name.startswith("mapa-matrik:")
            or proj_name.startswith("matriky-index")
        ):
            continue
        purged[proj_name] = db.purge_project(proj_name)

    # 2) Dávkový ingest všech nakonfigurovaných projektů
    ingested: dict[str, Any] = {}
    for p in projects:
        name = str(p.get("name") or "").strip()
        adapter = str(p.get("adapter") or "").strip().lower()
        path = str(p.get("path") or "").strip()
        ref_year = p.get("reference_year")
        def_model = str(p.get("default_model") or p.get("model") or "").strip()
        if not name or not path:
            continue
        if not Path(path).exists():
            ingested[name] = {"skipped": f"cesta neexistuje: {path}"}
            continue
        if adapter == "sarson":
            ingested[name] = ingest_sarson_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
        elif adapter == "dlouhomilov":
            ingested[name] = ingest_dlouhomilov_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
        elif adapter in ("ceske_petrovice", "ceske-petrovice", "aron"):
            ingested[name] = ingest_ceske_petrovice_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
        elif adapter == "vzoha":
            ingested[name] = ingest_vzoha_project(db, path, project_name=name, reference_year=ref_year)
        elif adapter in ("mapa_matrik", "mapa-matrik"):
            ingested[name] = ingest_mapa_matrik(db, path, archives=p.get("archives"), limit_volumes=p.get("limit"))
        elif adapter in ("matriky_index", "matriky-index"):
            ingested[name] = ingest_matriky_index(
                db,
                path,
                archives=p.get("archives"),
                limit_books=p.get("limit"),
                only_disputes=bool(p.get("only_disputes", False)),
                reference_year=ref_year,
            )
        else:
            raise ValueError(f"Neznámý adaptér pro projekt {name}: {adapter}")

    # 3) Přepočet konsenzu, T2 a triangulace + aktualizace strukturovaných citací svazků
    db.refresh_volume_citations()
    consensus = recompute_consensus(db)

    # 4) Vyčistit staré generované soubory a vyexportovat čistý stav
    _clean_generated_dirs(
        [
            cdir / "volumes",
            cdir / "readings",
            edir / "alto",
            edir / "page_xml",
            edir / "iiif",
            edir / "upstream_sdileni",
            edir / "htr_groundtruth",
        ]
    )

    commons_res = export_to_commons(db, cdir, alias_map=alias_map, excluded_archives=excluded_archives)
    alto_res = export_alto_xml(db, edir / "alto", min_tier=min_tier, excluded_archives=excluded_archives)
    page_res = export_page_xml(db, edir / "page_xml", min_tier=min_tier, excluded_archives=excluded_archives)
    csv_res = export_archive_csv(db, edir / "indexes", min_tier=min_tier, excluded_archives=excluded_archives)
    iiif_res = export_iiif_annotations(db, edir / "iiif", excluded_archives=excluded_archives)
    us_path = generate_userscript(edir / "userscript" / "czarch.user.js", api_base=api_base)
    up_opts = resolve_upstream_export_options(cfg)
    upstream_res = export_upstream_sdileni(
        db,
        edir / "upstream_sdileni",
        excluded_archives=excluded_archives,
        contributor_by=up_opts["by"] or "czarch",
        reader_name=up_opts["reader"],
        default_model_effort=up_opts["default_model"],
    )
    upstream_val = validate_upstream_export(edir / "upstream_sdileni")
    htr_res = export_htr_dataset(
        db,
        edir / "htr_groundtruth",
        min_tier="T3",
        include_t2=True,
        excluded_archives=excluded_archives,
    )

    contrib_res: dict[str, Any] | None = None
    if export_contributions:
        target_contrib = resolve_contributions_dir(cfg, contributions_dir)
        if target_contrib is not None:
            if target_contrib.exists() or target_contrib.parent.exists():
                contrib_res = export_configured_contributions(
                    db,
                    cfg,
                    contributions_dir=target_contrib,
                    clean=True,
                )
            else:
                contrib_res = {"skipped": f"cílový datový repozitář neexistuje: {target_contrib.parent}"}

    result: dict[str, Any] = {
        "purged_projects": purged,
        "ingested": ingested,
        "consensus": consensus,
        "commons": commons_res,
        "exports": {
            "alto": alto_res,
            "page_xml": page_res,
            "csv": csv_res,
            "iiif": iiif_res,
            "userscript": str(us_path),
            "upstream": upstream_res,
            "upstream_validation": {
                "ok": upstream_val["ok"],
                "mapa_checked": upstream_val["mapa_checked"],
                "index_checked": upstream_val["index_checked"],
                "errors": upstream_val["errors"],
                "warnings_count": len(upstream_val["warnings"]),
            },
            "htr": htr_res,
        },
    }
    if contrib_res is not None:
        result["contributions"] = contrib_res
    return result


def run_sync_all(
    db_path: str | Path,
    commons_dir: str | Path,
    exports_dir: str | Path,
    config_path: str | Path,
    *,
    min_tier: str = "T1",
    api_base: str = "http://127.0.0.1:8765",
    contributions_dir: str | Path | None = None,
    export_contributions: bool = True,
) -> dict[str, Any]:
    """CLI vstupní bod pro úplnou synchronizaci projektů ze souboru `projects.json`."""
    cfg = load_projects_config(config_path)
    db = CzarchDB(db_path)
    try:
        return sync_all_on_db(
            db,
            commons_dir,
            exports_dir,
            cfg,
            min_tier=min_tier,
            api_base=api_base,
            contributions_dir=contributions_dir,
            export_contributions=export_contributions,
        )
    finally:
        db.close()


def run_export_data(
    db_path: str | Path,
    config_path: str | Path,
    *,
    contributions_dir: str | Path | None = None,
    excluded_types: set[str] | None = None,
    ingest: bool = True,
    reference_year: int | None = None,
    clean: bool = True,
) -> dict[str, Any]:
    """Načte aktivní projekty z `projects.json` (volitelně) a vyexportuje je do `czarch-data` (`<archiv>/<typ>/<lokace>/`)."""
    cfg = load_projects_config(config_path)
    db = CzarchDB(db_path)
    try:
        ingested: dict[str, Any] = {}
        consensus: dict[str, Any] | None = None
        if ingest:
            projects = [p for p in (cfg.get("projects") or []) if p.get("enabled", True)]
            for p in projects:
                name = str(p.get("name") or "").strip()
                adapter = str(p.get("adapter") or "").strip().lower()
                path = str(p.get("path") or "").strip()
                ref_year = p.get("reference_year", reference_year)
                def_model = str(p.get("default_model") or p.get("model") or "").strip()
                if not name or not path:
                    continue
                if adapter in ("mapa_matrik", "mapa-matrik", "matriky_index", "matriky-index"):
                    ingested[name] = {"skipped": "read-only upstream zrcadlo se neexportuje do czarch-data"}
                    continue
                if not Path(path).exists():
                    ingested[name] = {"skipped": f"cesta neexistuje: {path}"}
                    continue
                if adapter == "sarson":
                    ingested[name] = ingest_sarson_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
                elif adapter == "dlouhomilov":
                    ingested[name] = ingest_dlouhomilov_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
                elif adapter in ("ceske_petrovice", "ceske-petrovice", "aron"):
                    ingested[name] = ingest_ceske_petrovice_project(db, path, project_name=name, reference_year=ref_year, default_model=def_model)
                elif adapter == "vzoha":
                    ingested[name] = ingest_vzoha_project(db, path, project_name=name, reference_year=ref_year)
                else:
                    raise ValueError(f"Neznámý adaptér pro projekt {name}: {adapter}")
            db.refresh_volume_citations()
            consensus = recompute_consensus(db)
        else:
            db.refresh_volume_citations()

        contrib_res = export_configured_contributions(
            db,
            cfg,
            contributions_dir=contributions_dir,
            excluded_types=excluded_types,
            reference_year=reference_year,
            clean=clean,
        )
        out: dict[str, Any] = {"contributions": contrib_res}
        if ingest:
            out["ingested"] = ingested
            out["consensus"] = consensus
        return out
    finally:
        db.close()
