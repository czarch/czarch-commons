"""Integrační testy adaptérů, FFT lokalizace výřezu, Git Commons a všech 4 exportérů."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from lxml import etree
from PIL import Image, ImageDraw

from czarch.adapters import (
    ingest_ceske_petrovice_project,
    ingest_dlouhomilov_project,
    ingest_sarson_project,
    ingest_vzoha_project,
)
from czarch.bbox import locate_crop_in_page
from czarch.commons import export_to_commons, import_from_commons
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
from czarch.quality import recompute_consensus

FIXTURE_VZOHA = Path(__file__).parent / "fixtures" / "vzoha_ukazka"


class TestAdaptersAndExports(unittest.TestCase):
    def test_fft_crop_localization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            page_p = t / "page.jpg"
            crop_p = t / "crop.jpg"
            im = Image.new("L", (600, 400), color=235)
            draw = ImageDraw.Draw(im)
            # Nakresli unikátní nesymetrický vzor do oblasti [0.20, 0.30, 0.70, 0.65]
            rng = np.random.default_rng(42)
            for _ in range(30):
                x0 = int(rng.integers(130, 400))
                y0 = int(rng.integers(125, 250))
                draw.rectangle([x0, y0, x0 + 18, y0 + 8], fill=int(rng.integers(20, 120)))
            im.save(page_p, quality=95)
            im.crop((120, 120, 420, 260)).save(crop_p, quality=95)

            box, score = locate_crop_in_page(page_p, crop_p)
            self.assertIsNotNone(box)
            self.assertGreater(score, 0.80)
            self.assertAlmostEqual(box[0], 0.20, delta=0.05)
            self.assertAlmostEqual(box[1], 0.30, delta=0.05)
            self.assertAlmostEqual(box[2], 0.70, delta=0.05)
            self.assertAlmostEqual(box[3], 0.65, delta=0.05)

    def test_end_to_end_synthetic_ingest_commons_and_all_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 1) Vytvoř malý syntetický projekt Šaršon (vč. jedné soukromé živé matriky bez URL)
            sarson_dir = t / "sarson_demo"
            (sarson_dir / "data").mkdir(parents=True)
            (sarson_dir / "data" / "svazky.json").write_text(
                json.dumps(
                    {
                        "za_ii_7": {
                            "archiv": "ZA v Opavě",
                            "portal": "Digitální badatelna ZAO",
                            "svazek": "O, Z Dlouhomilov 1889–1929, inv. č. 11248, sign. Zá II 7",
                            "popis": "Dlouhomilov, Medelské",
                            "url": "https://digi.archives.cz/da/permalink/dd4acd7737c68136:35b157ca:120f9b45c5a:-7333",
                        },
                        "zabreh_n_1920": {
                            "archiv": "MěÚ Zábřeh / ŘKF Zábřeh",
                            "portal": "Farní matrika Zábřeh",
                            "svazek": "N Zábřeh 1920, sv. XIV",
                            "popis": "Zábřeh",
                            "url": "",
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (sarson_dir / "data" / "zaznamy.json").write_text(
                json.dumps(
                    [
                        {
                            "klic": "dlouhomilov_snatek_josef_dvorak_amalie_motykova_1907",
                            "svazek": "za_ii_7",
                            "snimek": 38,
                            "druh": "O",
                            "datum": "15. 7. 1907",
                            "nazev": "Sňatek Josefa Dvořáka a Amálie Motykové",
                            "shrnuti": "Dne 15. 7. 1907 oddáni Josef Dvořák (* 3. 6. 1879 Dlouhomilov) a Amálie Motyková (* 18. 7. 1888 Bludov), čp. 29.",
                            "odkaz": "https://digi.archives.cz/da/permalink/dd4acd7737c68136:35b157ca:120f9b45c5a:-7333",
                        },
                        {
                            "klic": "zabreh_krest_1920",
                            "svazek": "zabreh_n_1920",
                            "snimek": 96,
                            "druh": "N",
                            "datum": "15. 6. 1920",
                            "nazev": "Živá matrika Zábřeh",
                            "shrnuti": "Test živé matriky bez online archivu.",
                            "odkaz": "",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (sarson_dir / "data" / "prepisy.json").write_text(
                json.dumps(
                    {
                        "dlouhomilov_snatek_josef_dvorak_amalie_motykova_1907": {
                            "orig": "[Rok] 1907. červenec 15.\n[Ženich - číslo domu] 22\n[Ženich] Josef Dvořák, nar. 3. června 1879\n[Nevěsta - číslo domu] 29\n[Nevěsta] Amalie Motyková, nar. 18. července 1888 v Bludově",
                            "cs": "Sňatek 15. 7. 1907 v Dlouhomilově.",
                        },
                        "zabreh_krest_1920": {
                            "orig": "[Jméno] Test Zábřeh 1920",
                            "cs": "Test",
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 2) Vytvoř malý syntetický projekt Dlouhomilov (houses.js)
            dl_dir = t / "dlouhomilov_demo"
            (dl_dir / "data").mkdir(parents=True)
            (dl_dir / "data" / "houses.js").write_text(
                "const housesData = "
                + json.dumps(
                    [
                        {
                            "id": "medelske_cp35",
                            "number": "35",
                            "settlement": "Medelske",
                            "timeline": [],
                            "census": [
                                {
                                    "year": 1921,
                                    "censusDate": "15. února 1921",
                                    "settlement": "Medelske",
                                    "archiveSource": "SOkA Šumperk, inv. č. 1863, snímek 188",
                                    "inhabitants": [
                                        {"name": "Jan Lehar", "relation": "Majitel bytu", "birthDate": "1868", "birthPlace": "Medelske"}
                                    ],
                                }
                            ],
                        }
                    ],
                    ensure_ascii=False,
                )
                + ";\n",
                encoding="utf-8",
            )

            db = CzarchDB(t / "czarch.db")
            try:
                ingest_vzoha_project(db, FIXTURE_VZOHA, project_name="DejinyDomu", reference_year=2026)
                ingest_sarson_project(db, sarson_dir, project_name="Rodokmen", reference_year=2026)
                ingest_dlouhomilov_project(db, dl_dir, project_name="Obec", reference_year=2026)
                cons = recompute_consensus(db)

                # Živá matrika Zábřeh musí být odfiltrována z veřejných dat
                priv_row = db.conn.execute(
                    "SELECT is_public_eligible, privacy_reason FROM consensus_entries WHERE title LIKE '%Zábřeh%'"
                ).fetchone()
                self.assertEqual(priv_row["is_public_eligible"], 0)
                self.assertEqual(priv_row["privacy_reason"], "ziva_matrika_bez_digitalizace")

                # Zá II 7 sn. 38 se spojilo mezi DejinyDomu a Rodokmen na T2!
                t2_row = db.conn.execute("SELECT final_tier, settlement FROM consensus_entries WHERE scan_index = 38").fetchone()
                self.assertEqual(t2_row["final_tier"], "T2")

                # Osada Medelske musí být striktně normalizována na Medelské
                med_row = db.conn.execute("SELECT settlement, final_tier FROM consensus_entries WHERE scan_index = 188").fetchone()
                self.assertEqual(med_row["settlement"], "Medelské")
                self.assertEqual(med_row["final_tier"], "T2")

                # Commons roundtrip bez binárních obrázků a bez živých záznamů
                commons_dir = t / "commons"
                export_to_commons(db, commons_dir)
                self.assertEqual(list(commons_dir.rglob("*.jpg")) + list(commons_dir.rglob("*.png")), [])
                all_commons_txt = "\n".join(p.read_text(encoding="utf-8") for p in commons_dir.rglob("*.json*"))
                self.assertNotIn("zabreh_krest_1920", all_commons_txt)
                self.assertIn("Medelské", all_commons_txt)

                db2 = CzarchDB(t / "czarch_reimported.db")
                try:
                    imp = import_from_commons(db2, commons_dir)
                    self.assertGreaterEqual(imp["readings"], 3)
                finally:
                    db2.close()

                # Export ALTO-XML, PAGE-XML, CSV, IIIF, Userscript, Upstream, HTR
                exports_dir = t / "exports"
                alto_res = export_alto_xml(db, exports_dir / "alto", min_tier="T1")
                page_res = export_page_xml(db, exports_dir / "page_xml", min_tier="T1")
                csv_res = export_archive_csv(db, exports_dir / "indexes", min_tier="T1")
                iiif_res = export_iiif_annotations(db, exports_dir / "iiif")
                us_path = generate_userscript(exports_dir / "userscript" / "czarch.user.js")
                up_res = export_upstream_sdileni(db, exports_dir / "upstream")
                htr_res = export_htr_dataset(db, exports_dir / "htr", include_t2=True)

                self.assertGreaterEqual(alto_res["files"], 3)
                self.assertGreaterEqual(page_res["files"], 3)
                self.assertGreaterEqual(csv_res["matriky_rows"], 2)
                self.assertGreaterEqual(iiif_res["annotation_pages"], 2)
                self.assertTrue(us_path.exists())
                self.assertGreaterEqual(up_res["mapa_files"], 2)
                self.assertGreaterEqual(htr_res["samples"], 2)

                # Validace XML pomocí lxml.etree.parse
                for xml_file in (exports_dir / "alto").rglob("*.xml"):
                    tree = etree.parse(str(xml_file))
                    self.assertTrue(tree.getroot().tag.endswith("alto"))
                for xml_file in (exports_dir / "page_xml").rglob("*.xml"):
                    tree = etree.parse(str(xml_file))
                    self.assertTrue(tree.getroot().tag.endswith("PcGts"))
            finally:
                db.close()

    def test_ceske_petrovice_adapter_aliases_and_excluded_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cp_root = t / "cp_demo"
            (cp_root / "data").mkdir(parents=True)
            (cp_root / "pracovni").mkdir(parents=True)

            (cp_root / "data" / "archival_sources.json").write_text(
                json.dumps(
                    {
                        "aron_parish_registers": [
                            {
                                "sign": "23-1",
                                "apu_id": "1fe9c209-25bf-47d8-99b3-22adea3d960c",
                                "types": ["N"],
                                "dates": "1770-1784",
                                "scans": 40,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/1fe9c209-25bf-47d8-99b3-22adea3d960c",
                                "inspected_scans": [1, 2, 3, 15],
                            }
                        ],
                        "aron_censuses": [
                            {
                                "year": 1921,
                                "apu_id": "f60944b0-189c-4af2-a4c9-705055a84f4e",
                                "scans": 286,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/f60944b0-189c-4af2-a4c9-705055a84f4e",
                                "inspected_scans": [1, 2],
                            }
                        ],
                        "aron_civil_registers": [
                            {
                                "sign": "8272",
                                "apu_id": "4ea680df-ad99-48b9-adbc-0a244f641f6d",
                                "types": ["O civilní (1923–1935)"],
                                "scans": 273,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/4ea680df-ad99-48b9-adbc-0a244f641f6d",
                                "inspected_scans": [74],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "data" / "domy_1771_1921.json").write_text(
                json.dumps(
                    {
                        "metadata": {"municipality": "České Petrovice"},
                        "houses": [
                            {
                                "cp": 1,
                                "earliest_1771_1784": {"as_alte_entries": [{"date": "1775-01-17", "father": "Schroller Antonius"}]},
                                "census_1921": {
                                    "scan_order": 1,
                                    "cp": 1,
                                    "inhabited": True,
                                    "house_owner": "Umlaufová Marie",
                                    "head_name": "Umlaufová Marie",
                                    "total_present": 2,
                                    "residents_summary": [
                                        "Umlaufová Marie (*12.9.1876, majitelka bytu, vdova; č. 1)",
                                        "Umlaufová Emilie (*12.5.1886, dcera, svob.; č. 2)",
                                    ],
                                },
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "pracovni" / "m23_1_extracted.json").write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "scan": "s015_right.jpg",
                                "side": "right",
                                "date": "1775-01-17",
                                "cp": 1,
                                "father": "Schroller Antonius",
                                "mother": "Theresia",
                                "child": "Maria Theresia",
                                "status": "Rusticus",
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "pracovni" / "civil_mortality_findings.json").write_text(
                json.dumps(
                    {
                        "proof_scans_zdroje_vyrezy": [],
                        "civil_registers": {
                            "sign_8272": {
                                "entries": [
                                    {
                                        "section": "O (Oddaní)",
                                        "scan_order": 74,
                                        "folio_entry": "fol. 9, č. 45",
                                        "date": "1923-09-18",
                                        "groom": {"name": "Josef Schroller", "born": "16. února 1892"},
                                        "bride": {"name": "Marie Beierová", "born": "4. června 1896"},
                                        "aron_permalink": "https://aron.vychodoceskearchivy.cz/apu/4ea680df-ad99-48b9-adbc-0a244f641f6d",
                                    }
                                ]
                            }
                        },
                        "mortality_registers": {},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            db = CzarchDB(t / "cp.db")
            try:
                res = ingest_ceske_petrovice_project(db, cp_root, project_name="Obec-Ceske-Petrovice", reference_year=2026)
                self.assertEqual(res["readings"], 3)  # 1921 + 23-1 + 8272 (bez duplicitního earliest_1771_1784)

                # Přidej nearchivní lokální tištěnou knihu + rodinný název projektu pro test anonymizace
                loc_vol = db.resolve_or_register_volume(
                    archiv_text="Tištěná edice",
                    svazek_text="Půhonné knihy",
                    is_public_eligible=1,
                )
                loc_scan = db.upsert_scan(volume_uid=loc_vol, scan_index=1)
                db.upsert_reading(
                    {
                        "volume_uid": loc_vol,
                        "scan_uid": loc_scan,
                        "scan_index": 1,
                        "source_project": "Soukroma-Genealogie",
                        "source_adapter": "sarson",
                        "source_record_key": "printed_book_1",
                        "record_type": "J",
                        "orig_text": "Tištěná kniha",
                        "is_public_eligible": 1,
                    }
                )
                # Také přidej veřejný záznam od Soukroma-Genealogie pod ARON svazkem pro ověření aliasu v commons
                aron_scan = db.upsert_scan(volume_uid="czarch:soa-zamrsk:4ea680df-ad99-48b9-adbc-0a244f641f6d", scan_index=75)
                db.upsert_reading(
                    {
                        "volume_uid": "czarch:soa-zamrsk:4ea680df-ad99-48b9-adbc-0a244f641f6d",
                        "scan_uid": aron_scan,
                        "scan_index": 75,
                        "source_project": "Soukroma-Genealogie",
                        "source_adapter": "sarson",
                        "source_record_key": "public_aron_gb",
                        "record_type": "O",
                        "event_date_iso": "1924-01-10",
                        "event_year": 1924,
                        "settlement": "České Petrovice",
                        "orig_text": "Sňatek ARON test",
                        "is_public_eligible": 1,
                    }
                )
                recompute_consensus(db)

                commons_dir = t / "commons"
                exports_dir = t / "exports"
                export_to_commons(db, commons_dir, alias_map={"Soukroma-Genealogie": "rodokmen-demo"})
                export_alto_xml(db, exports_dir / "alto", min_tier="T1")
                export_page_xml(db, exports_dir / "page_xml", min_tier="T1")
                export_iiif_annotations(db, exports_dir / "iiif")
                export_archive_csv(db, exports_dir / "indexes", min_tier="T1")

                self.assertFalse((exports_dir / "alto" / "local").exists())
                self.assertFalse((exports_dir / "page_xml" / "local").exists())
                self.assertFalse((exports_dir / "iiif" / "local").exists())
                self.assertFalse((commons_dir / "volumes" / "local").exists())
                self.assertTrue((exports_dir / "alto" / "soa-zamrsk").exists())

                all_commons_txt = "\n".join(p.read_text(encoding="utf-8") for p in commons_dir.rglob("*.json*"))
                self.assertNotIn("Soukroma-Genealogie", all_commons_txt)
                self.assertIn("rodokmen-demo", all_commons_txt)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
