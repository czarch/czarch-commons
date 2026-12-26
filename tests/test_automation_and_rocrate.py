"""Testy pro komunitní contributions/, snapshot & pull, RO-Crate 1.1 a NRP InvenioRDM API."""

from __future__ import annotations

import json
import threading
import tempfile
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from czarch.adapters import ingest_vzoha_project
from czarch.config import export_configured_contributions, resolve_upstream_export_options, sync_all_on_db
from czarch.contributions import export_contribution, import_contributions, validate_contributions
from czarch.db import CzarchDB
from czarch.exporters import export_rocrate, validate_rocrate
from czarch.nrp import publish_to_nrp
from czarch.quality import recompute_consensus
from czarch.sync_remote import DEFAULT_SNAPSHOT_URL, build_public_snapshot, pull_public_snapshot

FIXTURE_VZOHA = Path(__file__).parent / "fixtures" / "vzoha_ukazka"


class TestAutomationAndRocrate(unittest.TestCase):
    def test_contributions_export_validate_and_import_consensus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            contrib_root = t / "contributions"

            vol_url = "https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6&scan=38"

            # 1) První přispěvatel (obsahuje i soukromý záznam a lokální cestu k náhledu)
            db1 = CzarchDB(t / "db1.db")
            v1 = db1.resolve_or_register_volume(url=vol_url, svazek_text="Zá II 7", settlement="Dlouhomilov", signature="Zá II 7")
            s1 = db1.upsert_scan(volume_uid=v1, scan_index=38, permalink=vol_url)
            db1.upsert_landmark(volume_uid=v1, scan_index=37, landmark_type="year_start", record_type="O", year_from=1907, place="Dlouhomilov", source_project="AliceInternal")
            db1.upsert_reading(
                {
                    "volume_uid": v1,
                    "scan_uid": s1,
                    "scan_index": 38,
                    "source_project": "AliceInternal",
                    "source_adapter": "vzoha",
                    "source_record_key": "a_1",
                    "model_id": "gemini-2.5-pro",
                    "record_type": "O",
                    "event_date_raw": "14.05.1907",
                    "event_date_iso": "1907-05-14",
                    "event_year": 1907,
                    "settlement": "Dlouhomilov",
                    "house_number": "12",
                    "title": "Sňatek Dvořák",
                    "orig_text": "Franz Dworzak und Maria Kucerova",
                    "cs_text": "František Dvořák a Marie Kučerová",
                    "summary_text": "Sňatek čp. 12",
                    "crop_box": [0.1, 0.2, 0.8, 0.45],
                    "local_preview_path": r"C:\Users\alice\Dropbox\tajne\vyrez.jpg",
                    "permalink": vol_url,
                    "is_public_eligible": 1,
                }
            )
            # Živý zápis z r. 2015 a ručně uzamčený zápis nesmí do contributions projít
            db1.upsert_reading(
                {
                    "volume_uid": v1,
                    "scan_uid": s1,
                    "scan_index": 38,
                    "source_project": "AliceInternal",
                    "source_adapter": "vzoha",
                    "source_record_key": "a_priv_2015",
                    "record_type": "N",
                    "event_year": 2015,
                    "settlement": "Dlouhomilov",
                    "orig_text": "Soukromý novodobý zápis",
                    "permalink": vol_url,
                    "is_public_eligible": 1,
                }
            )
            db1.upsert_reading(
                {
                    "entry_uid": "ent_locked_1",
                    "volume_uid": v1,
                    "scan_uid": s1,
                    "scan_index": 38,
                    "source_project": "AliceInternal",
                    "source_adapter": "vzoha",
                    "source_record_key": "a_locked",
                    "record_type": "O",
                    "event_year": 1908,
                    "settlement": "Dlouhomilov",
                    "orig_text": "Uzamčený zápis",
                    "permalink": vol_url,
                    "is_public_eligible": 1,
                }
            )
            db1.set_privacy_override("ent_locked_1", force_private=True, reason="rucne_soukrome")
            recompute_consensus(db1)
            res1 = export_contribution(
                db1,
                contrib_root,
                contributor="alice-public",
                alias_map={"AliceInternal": "alice-public"},
                reference_year=2026,
            )
            db1.close()
            self.assertEqual(res1["readings"], 1)
            self.assertGreaterEqual(res1["skipped_privacy"], 2)

            # 2) Druhý přispěvatel s nezávislým modelem pro tentýž snímek
            db2 = CzarchDB(t / "db2.db")
            v2 = db2.resolve_or_register_volume(url=vol_url, svazek_text="Zá II 7", settlement="Dlouhomilov", signature="Zá II 7")
            s2 = db2.upsert_scan(volume_uid=v2, scan_index=38, permalink=vol_url)
            db2.upsert_reading(
                {
                    "volume_uid": v2,
                    "scan_uid": s2,
                    "scan_index": 38,
                    "source_project": "bob-public",
                    "source_adapter": "sarson",
                    "source_record_key": "b_1",
                    "model_id": "claude-sonnet-4",
                    "record_type": "O",
                    "event_date_raw": "14.05.1907",
                    "event_date_iso": "1907-05-14",
                    "event_year": 1907,
                    "settlement": "Dlouhomilov",
                    "house_number": "12",
                    "title": "Sňatek Dvořák",
                    "orig_text": "Franz Dworzak und Maria Kucerova",
                    "cs_text": "František Dvořák a Marie Kučerová",
                    "summary_text": "Sňatek čp. 12",
                    "permalink": vol_url,
                    "is_public_eligible": 1,
                }
            )
            recompute_consensus(db2)
            export_contribution(db2, contrib_root, contributor="bob-public", reference_year=2026)
            db2.close()

            val_ok = validate_contributions(contrib_root, reference_year=2026)
            self.assertTrue(val_ok["ok"], val_ok["errors"])
            self.assertEqual(val_ok["stats"]["contributors"], 2)

            # Import do centrální DB -> musí povýšit záznam na T2 (multi_source_diverse)
            central = CzarchDB(t / "central.db")
            imp = import_contributions(central, contrib_root, reference_year=2026)
            self.assertEqual(imp["readings"], 2)
            row = central.conn.execute("SELECT final_tier, t2_reason, distinct_projects FROM consensus_entries").fetchone()
            self.assertEqual(row["final_tier"], "T2")
            self.assertEqual(row["t2_reason"], "multi_source_diverse")
            self.assertEqual(row["distinct_projects"], 2)
            central.close()

            # Negativní testy validátoru: binární obrázek + živý zápis + únik cesty
            bad_root = t / "bad_contrib"
            (bad_root / "alice-public").mkdir(parents=True)
            (bad_root / "alice-public" / "scan.jpg").write_bytes(b"fakejpg")
            (bad_root / "alice-public" / "bad.jsonl").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "license": "CC0-1.0",
                        "contributor": "alice-public",
                        "kind": "reading",
                        "volume_uid": v1,
                        "scan_uid": s1,
                        "record_type": "N",
                        "event_year": 2018,
                        "permalink": vol_url,
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "schema": 1,
                        "license": "CC0-1.0",
                        "contributor": "alice-public",
                        "kind": "reading",
                        "volume_uid": v1,
                        "scan_uid": s1,
                        "record_type": "O",
                        "event_year": 1900,
                        "local_preview_path": r"C:\Users\secret\a.jpg",
                        "permalink": vol_url,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            val_bad = validate_contributions(bad_root, reference_year=2026)
            self.assertFalse(val_bad["ok"])
            self.assertGreaterEqual(len(val_bad["errors"]), 3)

    def test_archive_location_type_tree_anonymization_and_consensus(self) -> None:
        self.assertEqual(
            DEFAULT_SNAPSHOT_URL,
            "https://github.com/czarch/czarch-data/releases/latest/download/czarch-public.db.gz",
        )
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "multi.db")
            v_plz = db.resolve_or_register_volume(
                url="https://www.portafontium.eu/register/soap-pn/nepomuk-33",
                svazek_text="Nepomuk 33, Matrika oddaných",
                signature="Nepomuk 33",
            )
            s_plz = db.upsert_scan(volume_uid=v_plz, scan_index=20, permalink="https://www.portafontium.eu/register/soap-pn/nepomuk-33")
            db.upsert_reading(
                {
                    "volume_uid": v_plz,
                    "scan_uid": s_plz,
                    "scan_index": 20,
                    "source_project": "RodokmenA",
                    "source_adapter": "sarson",
                    "source_record_key": "r_plz",
                    "model_id": "claude-sonnet-4",
                    "record_type": "O",
                    "event_date_raw": "24.11.1873",
                    "event_date_iso": "1873-11-24",
                    "event_year": 1873,
                    "settlement": "Soběsuky",
                    "house_number": "17",
                    "title": "Sňatek Vítovec",
                    "orig_text": "Karel Vitovec a Marie Nemeckova",
                    "cs_text": "Karel Vítovec a Marie Němečková",
                    "summary_text": "Sňatek Soběsuky čp. 17",
                    "permalink": "https://www.portafontium.eu/register/soap-pn/nepomuk-33",
                    "is_public_eligible": 1,
                }
            )
            # Druhý nezávislý projekt pro tentýž snímek -> po reimportu z anonymního stromu musí zůstat T2!
            db.upsert_reading(
                {
                    "volume_uid": v_plz,
                    "scan_uid": s_plz,
                    "scan_index": 20,
                    "source_project": "ObecNepomuk",
                    "source_adapter": "vzoha",
                    "source_record_key": "o_plz",
                    "model_id": "gemini-2.5-pro",
                    "record_type": "O",
                    "event_date_raw": "24.11.1873",
                    "event_date_iso": "1873-11-24",
                    "event_year": 1873,
                    "settlement": "Soběsuky",
                    "house_number": "17",
                    "title": "Sňatek Vítovec",
                    "orig_text": "Karel Vitovec a Marie Nemeckova",
                    "cs_text": "Karel Vítovec a Marie Němečková",
                    "summary_text": "Sňatek Soběsuky čp. 17",
                    "permalink": "https://www.portafontium.eu/register/soap-pn/nepomuk-33",
                    "is_public_eligible": 1,
                }
            )
            v_pha = db.resolve_or_register_volume(
                url="https://ebadatelna.soapraha.cz/d/4443/226",
                svazek_text="Buštěhrad 17, O 1889–1920",
                signature="Buštěhrad 17, O 1889–1920",
            )
            s_pha = db.upsert_scan(volume_uid=v_pha, scan_index=226, permalink="https://ebadatelna.soapraha.cz/d/4443/226")
            db.upsert_reading(
                {
                    "volume_uid": v_pha,
                    "scan_uid": s_pha,
                    "scan_index": 226,
                    "source_project": "RodokmenB",
                    "source_adapter": "sarson",
                    "source_record_key": "r_pha",
                    "record_type": "O",
                    "event_year": 1918,
                    "settlement": "Buštěhrad",
                    "orig_text": "Frantisek Lapacek a Marie Koulova",
                    "permalink": "https://ebadatelna.soapraha.cz/d/4443/226",
                    "is_public_eligible": 1,
                }
            )
            recompute_consensus(db)

            data_repo = t / "czarch-data"
            stale_file = data_repo / "soa-plzen" / "matriky" / "stara" / "legacy_stale.jsonl"
            stale_file.parent.mkdir(parents=True, exist_ok=True)
            stale_file.write_text("{}\n", encoding="utf-8")

            cfg = {
                "data_repo": str(data_repo),
                "projects": [
                    {"name": "RodokmenA", "public_alias": "rodokmen-tajny", "adapter": "sarson", "path": "x", "enabled": True},
                    {"name": "RodokmenB", "public_alias": "rodokmen-tajny", "adapter": "sarson", "path": "y", "enabled": True},
                    {"name": "ObecNepomuk", "public_alias": "obec-nepomuk", "adapter": "vzoha", "path": "z", "enabled": True},
                ],
            }
            exp = export_configured_contributions(db, cfg, reference_year=2026, clean=True)
            db.close()

            self.assertTrue(exp["validation"]["ok"], exp["validation"]["errors"])
            self.assertEqual(exp["validation"]["stats"]["layout"], "archive-type-location")
            self.assertFalse(stale_file.exists())
            self.assertEqual(exp["validation"]["stats"]["archives"], ["soa-plzen", "soa-praha"])
            self.assertEqual(exp["validation"]["stats"]["types"], ["matriky"])

            # Adresářová struktura: <archiv>/<typ>/<lokace>/<svazek>__<hash>.jsonl (bez rodokmenů!)
            self.assertTrue((data_repo / "soa-plzen" / "matriky" / "nepomuk").is_dir())
            self.assertTrue((data_repo / "soa-praha" / "matriky" / "bustehrad").is_dir())
            self.assertFalse((data_repo / "rodokmen-tajny").exists())
            manifest = json.loads((data_repo / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["layout"], "archive-type-location")
            self.assertEqual(sorted(manifest["archives"].keys()), ["soa-plzen", "soa-praha"])
            self.assertTrue(all(len(Path(f["path"]).parts) == 4 for f in manifest["files"]))

            # Ověřit, že žádný exportovaný soubor neobsahuje název rodokmenu
            for p in data_repo.rglob("*"):
                if p.is_file():
                    txt = p.read_text(encoding="utf-8")
                    self.assertNotIn("RodokmenA", txt)
                    self.assertNotIn("RodokmenB", txt)
                    self.assertNotIn("rodokmen-tajny", txt)

            # Reimport z anonymizovaného archivního stromu musí zachovat T2 konsenzus mezi 2 nezávislými zdroji
            reimp_db = CzarchDB(t / "reimp.db")
            try:
                imp = import_contributions(reimp_db, data_repo, reference_year=2026)
                self.assertEqual(imp["readings"], 3)
                plz_row = reimp_db.conn.execute(
                    "SELECT final_tier, t2_reason, distinct_projects FROM consensus_entries WHERE volume_uid = ?",
                    (v_plz,),
                ).fetchone()
                self.assertEqual(plz_row["final_tier"], "T2")
                self.assertEqual(plz_row["t2_reason"], "multi_source_diverse")
                self.assertEqual(plz_row["distinct_projects"], 2)
            finally:
                reimp_db.close()

            # Validátor zamítne nesprávný archiv i neplatný typ pramene
            bad_root = t / "bad_tree"
            plz_file = next((data_repo / "soa-plzen" / "matriky" / "nepomuk").glob("*.jsonl"))
            wrong_arch = bad_root / "za-opava" / "matriky" / "nepomuk"
            wrong_arch.mkdir(parents=True)
            (wrong_arch / plz_file.name).write_text(plz_file.read_text(encoding="utf-8"), encoding="utf-8")
            wrong_type = bad_root / "soa-plzen" / "neplatny-typ" / "nepomuk"
            wrong_type.mkdir(parents=True)
            (wrong_type / plz_file.name).write_text(plz_file.read_text(encoding="utf-8"), encoding="utf-8")
            val_bad = validate_contributions(bad_root, reference_year=2026)
            self.assertFalse(val_bad["ok"])
            self.assertTrue(any("neodpovídá archivu" in e for e in val_bad["errors"]))
            self.assertTrue(any("Neznámý typ pramene" in e for e in val_bad["errors"]))

    def test_excluded_data_repo_types_and_upstream_defaults(self) -> None:
        """Ověří `excluded_data_repo_types: ["matriky"]` (vyřazení matrik z czarch-data a vyčištění starých souborů) a výchozí `upstream_export`."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "split.db")
            try:
                v_mat = db.resolve_or_register_volume(
                    url="https://ebadatelna.soapraha.cz/d/4443/226",
                    svazek_text="Buštěhrad 17, O 1889–1920",
                    signature="Buštěhrad 17, O 1889–1920",
                )
                s_mat = db.upsert_scan(volume_uid=v_mat, scan_index=226, permalink="https://ebadatelna.soapraha.cz/d/4443/226")
                db.upsert_reading(
                    {
                        "volume_uid": v_mat,
                        "scan_uid": s_mat,
                        "scan_index": 226,
                        "source_project": "RodokmenA",
                        "source_adapter": "sarson",
                        "source_record_key": "m_1",
                        "model_id": "claude/rodokmen-skill",
                        "record_type": "O",
                        "event_date_iso": "1918-05-12",
                        "event_year": 1918,
                        "settlement": "Buštěhrad",
                        "orig_text": "[Ženich] František Lapáček\n[Nevěsta] Marie Koulová",
                        "permalink": "https://ebadatelna.soapraha.cz/d/4443/226",
                        "is_public_eligible": 1,
                        "matriky_index_eligible": 1,
                    }
                )

                v_sc = db.resolve_or_register_volume(
                    url="https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:262ea947:14854cd873e:-7e01",
                    svazek_text="Sčítání lidu 1921, Dlouhomilov",
                    signature="Sčítání lidu 1921, Dlouhomilov",
                )
                s_sc = db.upsert_scan(
                    volume_uid=v_sc,
                    scan_index=12,
                    permalink="https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:262ea947:14854cd873e:-7e01&scan=12",
                )
                db.upsert_reading(
                    {
                        "volume_uid": v_sc,
                        "scan_uid": s_sc,
                        "scan_index": 12,
                        "source_project": "ObecDlouhomilov",
                        "source_adapter": "dlouhomilov",
                        "source_record_key": "s_1",
                        "model_id": "gemini-3.8-flash/medium",
                        "record_type": "S",
                        "event_date_iso": "1921-02-15",
                        "event_year": 1921,
                        "settlement": "Dlouhomilov",
                        "house_number": "29",
                        "orig_text": "Josef Dvořák, rolník, čp. 29",
                        "permalink": "https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:262ea947:14854cd873e:-7e01&scan=12",
                        "is_public_eligible": 1,
                    }
                )
                recompute_consensus(db)

                data_repo = t / "czarch-data"
                old_mat = data_repo / "soa-praha" / "matriky" / "bustehrad" / "old_matrika.jsonl"
                old_mat.parent.mkdir(parents=True, exist_ok=True)
                old_mat.write_text("{}\n", encoding="utf-8")

                cfg = {
                    "data_repo": str(data_repo),
                    "excluded_data_repo_types": ["matriky"],
                    "upstream_export": {
                        "by": "KarelBerka",
                        "reader": "Karel Berka",
                        "default_model": "gemini-3.8-flash/medium",
                    },
                    "projects": [
                        {"name": "RodokmenA", "public_alias": "rodokmen-kb", "adapter": "sarson", "path": str(t / "neexistuje_a"), "enabled": True},
                        {"name": "ObecDlouhomilov", "public_alias": "obec-dlouhomilov", "adapter": "dlouhomilov", "path": str(t / "neexistuje_b"), "enabled": True},
                    ],
                }
                self.assertEqual(
                    resolve_upstream_export_options(cfg),
                    {"by": "KarelBerka", "reader": "Karel Berka", "default_model": "gemini-3.8-flash/medium"},
                )

                sync_res = sync_all_on_db(
                    db,
                    t / "commons",
                    t / "exports",
                    cfg,
                    export_contributions=True,
                )
                # 1) czarch-data obsahuje pouze nematriční sčítání a stará složka soa-praha/matriky byla odstraněna
                self.assertTrue(sync_res["contributions"]["validation"]["ok"], sync_res["contributions"]["validation"]["errors"])
                self.assertEqual(sync_res["contributions"]["validation"]["stats"]["types"], ["scitani"])
                self.assertEqual(sync_res["contributions"]["export"]["skipped_excluded_types"], 1)
                self.assertFalse(old_mat.exists())
                self.assertFalse((data_repo / "soa-praha").exists())
                self.assertTrue((data_repo / "za-opava" / "scitani" / "dlouhomilov").is_dir())
                manifest = json.loads((data_repo / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["excluded_types"], ["matriky"])

                # 2) Matrika naopak vyšla do upstream exportu pro matriky-index s výchozím reader/default_model a prošla validací
                self.assertTrue(sync_res["exports"]["upstream_validation"]["ok"], sync_res["exports"]["upstream_validation"]["errors"])
                tsv_path = t / "exports" / "upstream_sdileni" / "matriky-index" / "knihy" / "soapraha" / "4443" / "precteno.tsv"
                self.assertTrue(tsv_path.exists())
                tsv_txt = tsv_path.read_text(encoding="utf-8")
                self.assertIn("Karel Berka + gemini-3.8-flash/medium", tsv_txt)
            finally:
                db.close()

    def test_sync_all_preserves_configured_prefixes_and_purges_stale(self) -> None:
        """Ověří, že `preserved_project_prefixes` a `preserved_projects` chrání DB projekty (např. dlouhomilov-multi-*) před smazáním při sync-all."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "preserve.db")
            try:
                v_sc = db.resolve_or_register_volume(
                    url="https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:262ea947:14854cd873e:-7e01",
                    svazek_text="Sčítání lidu 1890, Dlouhomilov",
                    signature="Sčítání lidu 1890, Dlouhomilov",
                )
                s_sc = db.upsert_scan(volume_uid=v_sc, scan_index=5)
                for proj, adapter, key in (
                    ("Obec-Dlouhomilov", "dlouhomilov", "dl_1"),
                    ("dlouhomilov-multi-gemini-4-carbon-high", "dlouhomilov-multi", "multi_1"),
                    ("ExactPreservedBench", "bench", "exact_1"),
                    ("StarySmazatelnyTest", "test", "stale_1"),
                ):
                    db.upsert_reading(
                        {
                            "volume_uid": v_sc,
                            "scan_uid": s_sc,
                            "scan_index": 5,
                            "source_project": proj,
                            "source_adapter": adapter,
                            "source_record_key": key,
                            "record_type": "S",
                            "event_date_iso": "1890-12-31",
                            "event_year": 1890,
                            "settlement": "Medelské",
                            "house_number": "2",
                            "orig_text": f"Arch {proj}",
                            "is_public_eligible": 1,
                        }
                    )

                data_repo = t / "czarch-data"
                cfg = {
                    "data_repo": str(data_repo),
                    "excluded_data_repo_types": ["matriky"],
                    "preserved_projects": ["ExactPreservedBench"],
                    "preserved_project_prefixes": ["dlouhomilov-multi"],
                    "projects": [
                        {"name": "Obec-Dlouhomilov", "public_alias": "obec-dlouhomilov", "adapter": "dlouhomilov", "path": str(t / "neexistuje"), "enabled": True},
                    ],
                }
                res = sync_all_on_db(db, t / "commons", t / "exports", cfg, export_contributions=True)
                self.assertIn("StarySmazatelnyTest", res["purged_projects"])
                self.assertNotIn("dlouhomilov-multi-gemini-4-carbon-high", res["purged_projects"])
                self.assertNotIn("ExactPreservedBench", res["purged_projects"])

                remaining = {
                    r[0]
                    for r in db.conn.execute("SELECT DISTINCT source_project FROM readings").fetchall()
                }
                self.assertEqual(
                    remaining,
                    {"Obec-Dlouhomilov", "dlouhomilov-multi-gemini-4-carbon-high", "ExactPreservedBench"},
                )
                # Zachovaný multi-benchmark neuniká do czarch-data (tam jdou jen aktivní projekty z `projects`)
                exported_txt = "\n".join(p.read_text(encoding="utf-8") for p in data_repo.rglob("*.jsonl"))
                self.assertIn("Arch Obec-Dlouhomilov", exported_txt)
                self.assertNotIn("dlouhomilov-multi", exported_txt)
                self.assertNotIn("ExactPreservedBench", exported_txt)

                # Pokud je prefix explicitně uveden v `export_data_repo_project_prefixes`, multi-model čtení se do czarch-data zahrnou
                cfg["export_data_repo_project_prefixes"] = ["dlouhomilov-multi"]
                exp_multi = export_configured_contributions(db, cfg, reference_year=2026, clean=True)
                self.assertTrue(exp_multi["validation"]["ok"], exp_multi["validation"]["errors"])
                self.assertEqual(exp_multi["export"]["readings"], 2)
                exported_multi_txt = "\n".join(p.read_text(encoding="utf-8") for p in data_repo.rglob("*.jsonl"))
                self.assertIn("Arch Obec-Dlouhomilov", exported_multi_txt)
                self.assertIn("Arch dlouhomilov-multi-gemini-4-carbon-high", exported_multi_txt)
                self.assertNotIn("Arch ExactPreservedBench", exported_multi_txt)
            finally:
                db.close()

    def test_build_public_snapshot_and_pull_via_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_db = CzarchDB(t / "src.db")
            ingest_vzoha_project(src_db, FIXTURE_VZOHA, project_name="VzohaDemo", reference_year=2026)
            recompute_consensus(src_db)

            # Zamkneme jeden záznam ručně -> nesmí projít do veřejného snapshotu
            locked_uid = src_db.conn.execute("SELECT entry_uid FROM consensus_entries ORDER BY entry_uid LIMIT 1").fetchone()[0]
            src_db.set_privacy_override(locked_uid, force_private=True, reason="test_zamku")

            snap_path = t / "release" / "czarch-public.db.gz"
            snap_res = build_public_snapshot(src_db, snap_path, alias_map={"VzohaDemo": "demo-public"})
            src_db.close()

            self.assertTrue(snap_path.exists())
            self.assertTrue((t / "release" / "snapshot-manifest.json").exists())
            self.assertEqual(snap_res["readings"], 2)

            # Lokální DB uživatele má vlastní soukromý záznam
            local_db = CzarchDB(t / "local.db")
            loc_v = local_db.resolve_or_register_volume(archiv_text="local", svazek_text="Soukromý zápisník")
            loc_s = local_db.upsert_scan(volume_uid=loc_v, scan_index=1)
            local_db.upsert_reading(
                {
                    "volume_uid": loc_v,
                    "scan_uid": loc_s,
                    "scan_index": 1,
                    "source_project": "MojeSoukrome",
                    "source_adapter": "manual",
                    "source_record_key": "priv_1",
                    "record_type": "N",
                    "event_year": 1999,
                    "settlement": "Dlouhomilov",
                    "orig_text": "Soukromá poznámka rodiny",
                    "is_public_eligible": 0,
                    "privacy_reason": "soukromy_rodinny_pramen",
                }
            )
            recompute_consensus(local_db)

            snap_bytes = snap_path.read_bytes()

            class SnapHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:  # noqa: N802
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Length", str(len(snap_bytes)))
                    self.end_headers()
                    self.wfile.write(snap_bytes)

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

            srv = HTTPServer(("127.0.0.1", 0), SnapHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                url = f"http://127.0.0.1:{srv.server_address[1]}/czarch-public.db.gz"
                pull_res = pull_public_snapshot(local_db, source=url, expected_sha256=snap_res["sha256"])
                self.assertEqual(pull_res["readings_added"], 2)
                priv_cnt = local_db.conn.execute(
                    "SELECT COUNT(*) FROM readings WHERE source_record_key = 'priv_1'"
                ).fetchone()[0]
                self.assertEqual(priv_cnt, 1)
                self.assertEqual(local_db.conn.execute("SELECT COUNT(*) FROM consensus_entries").fetchone()[0], 3)
            finally:
                srv.shutdown()
                srv.server_close()
                local_db.close()

    def test_rocrate_export_and_nrp_publish_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "crate_src.db")
            ingest_vzoha_project(db, FIXTURE_VZOHA, project_name="VzohaDemo", reference_year=2026)
            recompute_consensus(db)

            crate_dir = t / "rocrate"
            res = export_rocrate(
                db,
                crate_dir,
                release_version="2026.12",
                creator_name="Karel Berka",
                alias_map={"VzohaDemo": "demo-public"},
                make_zip=True,
            )
            db.close()

            self.assertEqual(res["consensus_entries"], 3)
            self.assertTrue((crate_dir / "ro-crate-metadata.json").exists())
            self.assertTrue((crate_dir / "ro-crate-preview.html").exists())
            self.assertTrue((crate_dir / "nrp-metadata.json").exists())
            self.assertTrue((crate_dir / "czarch-rocrate.zip").exists())

            val = validate_rocrate(crate_dir)
            self.assertTrue(val["ok"], val["errors"])
            self.assertGreater(val["stats"]["files_in_crate"], 3)

            with zipfile.ZipFile(crate_dir / "czarch-rocrate.zip", "r") as zf:
                self.assertIn("ro-crate-metadata.json", zf.namelist())
                self.assertIn("nrp-metadata.json", zf.namelist())

            dry = publish_to_nrp(crate_dir, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["community"], "czarch-commons")
            self.assertGreaterEqual(len(dry["files"]), 4)

            # Test nahrání proti lokálnímu mock InvenioRDM API
            calls: list[tuple[str, str]] = []
            uploaded_sizes: dict[str, int] = {}

            class MockNRP(BaseHTTPRequestHandler):
                def _send_json(self, code: int, payload: Any) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    if length:
                        self.rfile.read(length)
                    calls.append(("POST", self.path))
                    if self.path == "/api/records":
                        self._send_json(201, {"id": "nrp-rec-123", "links": {"self_html": "https://data.narodni-repozitar.cz/uploads/nrp-rec-123"}})
                    elif self.path == "/api/records/nrp-rec-123/draft/files":
                        self._send_json(201, {"entries": []})
                    elif self.path.endswith("/commit"):
                        self._send_json(200, {"status": "completed"})
                    elif self.path == "/api/records/nrp-rec-123/draft/actions/submit-review":
                        self._send_json(202, {"status": "submitted"})
                    else:
                        self._send_json(404, {"error": self.path})

                def do_PUT(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length) if length else b""
                    calls.append(("PUT", self.path))
                    if self.path.endswith("/content"):
                        key = self.path.split("/")[-2]
                        uploaded_sizes[key] = len(body)
                        self._send_json(200, {"key": key, "size": len(body)})
                    elif self.path == "/api/records/nrp-rec-123/draft/review":
                        self._send_json(200, {"status": "created"})
                    else:
                        self._send_json(404, {"error": self.path})

                def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                    return

            srv = HTTPServer(("127.0.0.1", 0), MockNRP)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                api_url = f"http://127.0.0.1:{srv.server_address[1]}/api"
                pub_res = publish_to_nrp(crate_dir, api_url=api_url, token="test-secret-token", community="czarch-commons")
                self.assertEqual(pub_res["record_id"], "nrp-rec-123")
                self.assertTrue(pub_res["review_submitted"])
                self.assertIn("czarch-rocrate.zip", pub_res["uploaded_files"])
                self.assertIn(("POST", "/api/records/nrp-rec-123/draft/actions/submit-review"), calls)
                self.assertGreater(uploaded_sizes.get("czarch-rocrate.zip", 0), 100)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
