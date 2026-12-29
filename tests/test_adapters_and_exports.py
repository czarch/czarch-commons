"""Integrační testy adaptérů, FFT lokalizace výřezu, Git Commons a všech 4 exportérů."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
from lxml import etree
from PIL import Image, ImageDraw

from czarch.adapters.common import extract_house_numbers, extract_settlement_from_texts
from czarch.adapters import (
    ingest_ceske_petrovice_project,
    ingest_dlouhomilov_project,
    ingest_mapa_matrik,
    ingest_matriky_index,
    ingest_sarson_project,
    ingest_vzoha_project,
)
from czarch.bbox import locate_crop_in_page
from czarch.commons import export_to_commons, import_from_commons
from czarch.contributions import export_archive_tree
from czarch.db import CzarchDB
from czarch.exporters import (
    build_matriky_index_tsv_rows,
    export_alto_xml,
    export_archive_csv,
    export_htr_dataset,
    export_iiif_annotations,
    export_page_xml,
    export_rocrate,
    export_upstream_sdileni,
    generate_userscript,
    validate_upstream_export,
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

    def test_upstream_sdileni_validation_and_compliance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "upstream.db")
            try:
                # 1) SOA Zámrsk (vca) matrika s `Doloženo zápisem ...` v landmarku a verifikací
                v_vca = db.resolve_or_register_volume(
                    archiv_text="SOA Zámrsk",
                    svazek_text="Farní úřad České Petrovice, sign. 23-5 (1783-1844)",
                    url="https://aron.vychodoceskearchivy.cz/apu/cb9cbdda-5e69-49d4-a2db-62e9b3987aae",
                    signature="sign. 23-5",
                    places=["České Petrovice"],
                    records={"Z": "1783–1844"},
                    scan_count=108,
                )
                db.upsert_landmark(
                    volume_uid=v_vca,
                    scan_index=30,
                    landmark_type="year_start",
                    record_type="Z",
                    year_from=1806,
                    place="České Petrovice",
                    note="Doloženo zápisem tajny_klic_osoby",
                )
                # Bezobsažný inspected_range nesmí projít do mapy
                db.upsert_landmark(
                    volume_uid=v_vca,
                    scan_index=1,
                    landmark_type="inspected_range",
                    note="",
                )
                s_vca = db.upsert_scan(volume_uid=v_vca, scan_index=30)
                r_vca = db.upsert_reading(
                    {
                        "volume_uid": v_vca,
                        "scan_uid": s_vca,
                        "scan_index": 30,
                        "source_project": "CeskePetrovice",
                        "source_adapter": "ceske_petrovice",
                        "source_record_key": "cp_z_1806",
                        "model_id": "claude/rodokmen-skill",
                        "record_type": "Z",
                        "event_date_iso": "1806-06-22",
                        "event_year": 1806,
                        "settlement": "České Petrovice",
                        "house_number": "137",
                        "orig_text": "1806 Juni 22. | 137 | Veronika Wagnerin",
                        "summary_text": "Veronika Wagnerová, 22. 6. 1806",
                        "structured": {"persons": [{"name": "Veronika Wagnerová", "role": "zemřelý"}]},
                        "matriky_index_eligible": 1,
                    }
                )

                # 2) ZA Opava Vademecum sčítání 1921 (kind=census, years bez records) a Sčítání 1927 (blokováno lhůtou 100 let v 2026)
                v_zao = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="Sčítání lidu 1921, Dlouhomilov",
                    url="https://digi.archives.cz/da/permalink/d36c5f62-da62-11e2-ae1c-0019d13f29db",
                    signature="Sčítání lidu 1921 Dlouhomilov",
                    places=["Dlouhomilov"],
                )
                db.upsert_landmark(
                    volume_uid=v_zao,
                    scan_index=12,
                    landmark_type="house_start",
                    record_type="S",
                    year_from=1921,
                    place="Dlouhomilov",
                    house_number="22",
                )

                # 3) MZA Brno matrika + SOA Plzeň matrika
                v_mza = db.resolve_or_register_volume(
                    archiv_text="MZA Brno",
                    svazek_text="Matrika narozených 7008",
                    url="https://www.mza.cz/actapublica/matrika/detail/7008",
                    signature="Brno 7008",
                    places=["Brno"],
                    records={"N": "1880–1900"},
                )
                s_mza = db.upsert_scan(volume_uid=v_mza, scan_index=5)
                db.upsert_reading(
                    {
                        "volume_uid": v_mza,
                        "scan_uid": s_mza,
                        "scan_index": 5,
                        "source_project": "Rodokmen",
                        "source_adapter": "sarson",
                        "source_record_key": "mza_1890",
                        "model_id": "claude-opus-4-6/high",
                        "record_type": "N",
                        "event_date_iso": "1890-03-10",
                        "event_year": 1890,
                        "settlement": "Brno",
                        "orig_text": "1890 März 10. | Jan Novák",
                        "summary_text": "Narození Jan Novák",
                        "structured": {"persons": [{"name": "Jan Novák", "role": "dítě"}]},
                        "matriky_index_eligible": 1,
                    }
                )

                v_pf = db.resolve_or_register_volume(
                    archiv_text="SOA Plzeň",
                    svazek_text="Myslív 39, Matrika zemřelých",
                    url="https://www.portafontium.eu/register/soap-pn/mysliv-39",
                    signature="Myslív 39",
                    places=["Štipoklasy"],
                    records={"Z": "1800–1890"},
                )
                s_pf = db.upsert_scan(volume_uid=v_pf, scan_index=15)
                db.upsert_reading(
                    {
                        "volume_uid": v_pf,
                        "scan_uid": s_pf,
                        "scan_index": 15,
                        "source_project": "Rodokmen",
                        "source_adapter": "sarson",
                        "source_record_key": "pf_1809",
                        "model_id": "claude/rodokmen-skill",
                        "record_type": "Z",
                        "event_date_iso": "1809-03-06",
                        "event_year": 1809,
                        "settlement": "Štipoklasy",
                        "house_number": "32",
                        "orig_text": "1809 März 6. | 32 | Dorota Tůmová",
                        "summary_text": "Dorota Tůmová",
                        "structured": {"persons": [{"name": "Dorota Tůmová"}]},
                        "matriky_index_eligible": 1,
                    }
                )

                recompute_consensus(db)
                e_vca = db.conn.execute("SELECT entry_uid FROM readings WHERE reading_id = ?", (r_vca,)).fetchone()["entry_uid"]
                db.save_verification(
                    entry_uid=e_vca,
                    target_tier="T3",
                    reviewer="Karel Berka",
                    chosen_summary="Veronika Wagnerová, 22. 6. 1806",
                )
                recompute_consensus(db)

                out_all = t / "upstream_all"
                res = export_upstream_sdileni(
                    db,
                    out_all,
                    contributor_by="KarelBerka",
                    reader_name="Karel Berka",
                    default_model_effort="claude-opus-4-6/high",
                    reference_year=2026,
                )
                self.assertEqual(res["mapa_files"], 2)  # vca + za-opava (mza/pf nemají landmarky)
                self.assertEqual(res["index_books"], 3)  # vca + mza + portafontium

                val = validate_upstream_export(out_all, reference_year=2026)
                self.assertTrue(val["ok"], val["errors"])

                # Ověř konkrétní soubory a formát
                vca_json = json.loads((out_all / "mapa-matrik" / "data" / "soa-zamrsk" / "cb9cbdda-5e69-49d4-a2db-62e9b3987aae.json").read_text(encoding="utf-8"))
                self.assertEqual(vca_json["parish"], "České Petrovice")
                self.assertEqual(vca_json["sources"][0]["by"], "KarelBerka")
                self.assertEqual(len(vca_json["points"]), 1)
                self.assertNotIn("note", vca_json["points"][0])

                zao_json = json.loads((out_all / "mapa-matrik" / "data" / "za-opava" / "d36c5f62-da62-11e2-ae1c-0019d13f29db.json").read_text(encoding="utf-8"))
                self.assertEqual(zao_json["kind"], "census")
                self.assertEqual(zao_json["years"], "1921")
                self.assertNotIn("records", zao_json)
                self.assertNotIn("type", zao_json["points"][0])

                vca_tsv = (out_all / "matriky-index" / "knihy" / "vca" / "cb9cbdda" / "precteno.tsv").read_text(encoding="utf-8")
                self.assertIn("Karel Berka + claude-opus-4-6/high", vca_tsv)
                self.assertIn(", ověřil Karel Berka ", vca_tsv)
                self.assertIn("https://aron.vychodoceskearchivy.cz/apu/cb9cbdda-5e69-49d4-a2db-62e9b3987aae", vca_tsv)
                self.assertNotIn("claude/rodokmen-skill", vca_tsv)
                self.assertTrue((out_all / "matriky-index" / "knihy" / "mza" / "7008" / "precteno.tsv").exists())

                # Ověř volume_filters
                out_filtered = t / "upstream_filtered"
                f_res = export_upstream_sdileni(db, out_filtered, volume_filters=["mysliv-39"], reference_year=2026)
                self.assertEqual(f_res["index_books"], 1)
                self.assertEqual(f_res["mapa_files"], 0)
            finally:
                db.close()

    def test_upstream_export_deep_cleaning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "clean.db")
            try:
                v_zao = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="N Březová, Lesní Albrechtice 1865–1903, inv. č. 642, sign. Hr II 12",
                    url="https://digi.archives.cz/da/permalink/be84625c-f13c-102f-8255-0050568c0263?actualDetailTab=attachmentsImg",
                    signature="N Březová, Lesní Albrechtice 1865–1903, inv. č. 642, sign. Hr II 12",
                    places=["1874 sn. 391", "II/44).", "Na"],
                    records={"N": "11.1865-1903"},
                )
                # Holý bod na (384, 1869) + bohatší bod na (384, 1869) s house_number (ten se u matriky nesmí vypsat)
                db.upsert_landmark(
                    volume_uid=v_zao,
                    scan_index=384,
                    landmark_type="year_start",
                    year_from=1869,
                    note="1869 = sn. 384",
                )
                db.upsert_landmark(
                    volume_uid=v_zao,
                    scan_index=384,
                    landmark_type="year_start",
                    record_type="N",
                    year_from=1869,
                    place="Lesní Albrechtice",
                    house_number="18",
                    page_label="fol. 14",
                    note="Doloženo zápisem klic",
                )
                # Bod s předložkovým neplatným `place` a `inspected_range`
                db.upsert_landmark(
                    volume_uid=v_zao,
                    scan_index=167,
                    landmark_type="section_start",
                    place="Na",
                    year_from=1868,
                    note="Na sn. 167",
                )
                db.upsert_landmark(
                    volume_uid=v_zao,
                    scan_index=5,
                    landmark_type="inspected_range",
                    place="Březová",
                    note="Prohlédnuto sn. 5",
                )

                s1 = db.upsert_scan(volume_uid=v_zao, scan_index=384)
                db.upsert_reading(
                    {
                        "volume_uid": v_zao,
                        "scan_uid": s1,
                        "scan_index": 384,
                        "source_project": "DejinyDomu",
                        "source_adapter": "vzoha",
                        "source_record_key": "zao_orig_pref",
                        "record_type": "N",
                        "event_date_iso": "1869-03-21",
                        "event_year": 1869,
                        "settlement": "Lesní Albrechtice",
                        "house_number": "18",
                        "orig_text": "1869 März 21. geboren; Maria Anna\nVater: Vinzenz Wicha",
                        "summary_text": "Výkladová poznámka z rodokmenu: bratr předchozího (318)",
                        "structured": {
                            "persons": [
                                {"name": "Maria Anna"},
                                {"name": "Lesních Albrechticích"},
                                {"name": "Hitziges Fieber"},
                            ]
                        },
                        "matriky_index_eligible": 1,
                    }
                )
                s2 = db.upsert_scan(volume_uid=v_zao, scan_index=389)
                db.upsert_reading(
                    {
                        "volume_uid": v_zao,
                        "scan_uid": s2,
                        "scan_index": 389,
                        "source_project": "DejinyDomu",
                        "source_adapter": "vzoha",
                        "source_record_key": "zao_fallback_ids",
                        "record_type": "N",
                        "event_date_iso": "1873-03-10",
                        "event_year": 1873,
                        "settlement": "Lesní Albrechtice",
                        "house_number": "16",
                        "orig_text": "",
                        "summary_text": "Josef Gebauer (318, syn Jana (155))",
                        "structured": {"persons": [{"name": "Josef Gebauer", "role": "Otec"}]},
                        "matriky_index_eligible": 1,
                    }
                )
                recompute_consensus(db)

                out = t / "clean_out"
                res = export_upstream_sdileni(db, out, contributor_by="KarelBerka", reader_name="Karel Berka", reference_year=2026)
                self.assertEqual(res["mapa_files"], 1)
                self.assertEqual(res["index_books"], 1)
                val = validate_upstream_export(out, reference_year=2026)
                self.assertTrue(val["ok"], val["errors"])

                mapa_json = json.loads((out / "mapa-matrik" / "data" / "za-opava" / "be84625c-f13c-102f-8255-0050568c0263.json").read_text(encoding="utf-8"))
                self.assertEqual(mapa_json["url"], "https://digi.archives.cz/da/permalink/be84625c-f13c-102f-8255-0050568c0263")
                self.assertEqual(mapa_json["places"], ["Březová", "Lesní Albrechtice"])
                self.assertEqual(mapa_json["records"], {"N": "1865–1903"})
                # inspected_range (scan 5) i holý bod na scan 384 jsou vyřazeny; bod na scan 167 má odstraněné neplatné `place: Na` a redundantní `note`
                self.assertEqual(len(mapa_json["points"]), 2)
                p384 = next(p for p in mapa_json["points"] if p["scan"] == 384)
                self.assertEqual(p384["place"], "Lesní Albrechtice")
                self.assertNotIn("house", p384)
                self.assertNotIn("note", p384)
                p167 = next(p for p in mapa_json["points"] if p["scan"] == 167)
                self.assertNotIn("place", p167)
                self.assertNotIn("note", p167)

                tsv_txt = (out / "matriky-index" / "knihy" / "zaopava" / "be84625c" / "precteno.tsv").read_text(encoding="utf-8")
                self.assertIn("1869 März 21. geboren; Maria Anna; Vater: Vinzenz Wicha", tsv_txt)
                self.assertNotIn("bratr předchozího", tsv_txt)
                self.assertNotIn("Lesních Albrechticích", tsv_txt)
                self.assertNotIn("Hitziges Fieber", tsv_txt)
                self.assertNotIn("(318", tsv_txt)
                self.assertNotIn("(155)", tsv_txt)
                self.assertIn("Josef Gebauer (syn Jana)", tsv_txt)
            finally:
                db.close()

    def test_upstream_read_only_ingest_and_license_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 1) Syntetický klon mapa-matrik (CC0-1.0)
            mapa_dir = t / "mapa_clone" / "data" / "soa-plzen"
            mapa_dir.mkdir(parents=True)
            (mapa_dir / "kozlany-22.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "archive": "soa-plzen",
                        "portal": "portafontium",
                        "portal_id": "kozlany-22",
                        "url": "https://www.portafontium.eu/register/soap-pn/kozlany-22",
                        "signature": "Kožlany 22",
                        "parish": "Kožlany",
                        "places": ["Kožlany"],
                        "records": {"Z": "1890–1920"},
                        "points": [
                            {"scan": 40, "type": "Z", "year": 1914, "by": "ondrnovy"},
                        ],
                        "sources": [{"by": "ondrnovy", "date": "2026-11-10"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # 2) Syntetický klon matriky-index (CC-BY-4.0) s jednou knihou se 2 čtenáři (rozpor) a jednou s 1 čtenářem
            idx_root = t / "index_clone" / "knihy" / "portafontium"
            b1 = idx_root / "kozlany-22"
            b1.mkdir(parents=True)
            (b1 / "kniha.yaml").write_text(
                'archiv: "portafontium"\nkniha: "kozlany-22"\nnazev: "Kožlany 22"\nfarnost: "Kožlany"\nroky: "1890–1920"\nurl: "https://www.portafontium.eu/register/soap-pn/kozlany-22"\n',
                encoding="utf-8",
            )
            (b1 / "precteno.tsv").write_text(
                "\n".join(
                    [
                        "snimek\tdatum\ttyp\tobec\tosoby\tostatni\tjistota\tcetl\todkaz",
                        "74\t1918-01-17\tZ\tKožlany 303\tzemřelý: Josef Novák\t50 let\tvysoká\tJan Novák + claude-opus-5-5/high 2026-11-11\thttps://www.portafontium.eu/register/soap-pn/kozlany-22",
                        "74\t1918-01-17\tZ\tKožlany 303\tzemřelý: Josef Kovář\t50 let\tstřední\tpe-pan + claude-sonnet-5-5/high 2026-11-12\thttps://www.portafontium.eu/register/soap-pn/kozlany-22",
                        "75\t1919-02-01\tZ\tKožlany 10\tzemřelý: Marie Dvořáková\t60 let\tvysoká\tpe-pan 2026-11-12\thttps://www.portafontium.eu/register/soap-pn/kozlany-22",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            db = CzarchDB(t / "isolated.db")
            try:
                # Nejdřív pouze spory (`only_disputes=True`): ze 3 řádků se načtou jen 2 řádky ze sn. 74
                res_disp = ingest_matriky_index(db, t / "index_clone", only_disputes=True, reference_year=2026)
                self.assertEqual(res_disp["readings"], 2)
                self.assertEqual(res_disp["license"], "CC-BY-4.0")

                # Plný ingest obou upstreamů + lokální CC0 projekt
                res_mapa = ingest_mapa_matrik(db, t / "mapa_clone")
                self.assertEqual(res_mapa["landmarks"], 1)
                res_full = ingest_matriky_index(db, t / "index_clone", only_disputes=False, reference_year=2026)
                self.assertEqual(res_full["readings"], 3)
                ingest_vzoha_project(db, FIXTURE_VZOHA, project_name="VzohaCC0", reference_year=2026)
                cons = recompute_consensus(db)
                self.assertGreaterEqual(cons["disputes"], 1)

                # Licenční stráž: export do czarch-data a commons NESMÍ obsahovat CC-BY-4.0 ani mirror upstreamu
                czdata_dir = t / "czarch_data"
                commons_dir = t / "commons"
                tree_res = export_archive_tree(db, czdata_dir, reference_year=2026)
                comm_res = export_to_commons(db, commons_dir)
                self.assertGreaterEqual(tree_res["readings"], 1)
                self.assertGreaterEqual(comm_res["readings"], 1)

                all_tree_txt = "\n".join(p.read_text(encoding="utf-8") for p in czdata_dir.rglob("*.jsonl"))
                all_comm_txt = "\n".join(p.read_text(encoding="utf-8") for p in commons_dir.rglob("*.json*"))
                for txt in (all_tree_txt, all_comm_txt):
                    self.assertNotIn("CC-BY-4.0", txt)
                    self.assertNotIn("kozlany-22", txt)
                    self.assertNotIn("mapa-matrik", txt)
                    self.assertNotIn("matriky-index", txt)
                    self.assertIn("Holice", txt)

                # Licenční stráž v RO-Crate 1.1 a HTR Ground-Truth
                rocrate_dir = t / "rocrate_out"
                htr_dir = t / "htr_out"
                export_rocrate(db, rocrate_dir, release_version="2026.12", make_zip=False)
                export_htr_dataset(db, htr_dir, min_tier="T1", include_t2=True)
                rc_txt = "\n".join(p.read_text(encoding="utf-8") for p in rocrate_dir.rglob("*") if p.is_file())
                htr_txt = "\n".join(p.read_text(encoding="utf-8") for p in htr_dir.rglob("*") if p.is_file())
                for txt in (rc_txt, htr_txt):
                    self.assertNotIn("kozlany-22", txt)
                    self.assertNotIn("CC-BY-4.0", txt)

                # Ochrana proti smyčce v export_upstream_sdileni: neověřené upstream importy se nere-exportují
                up_loop = t / "upstream_no_loop"
                loop_res = export_upstream_sdileni(db, up_loop, reference_year=2026)
                self.assertFalse((up_loop / "mapa-matrik" / "data" / "soa-plzen" / "kozlany-22.json").exists())
                self.assertFalse((up_loop / "matriky-index" / "knihy" / "portafontium" / "kozlany-22").exists())
                self.assertEqual(loop_res["index_books"], 2)  # pouze lokální VzohaCC0 (ARON + ZAO)

                # Po lidském ověření (T3) v Korektovně se vyřešený záznam z kozlany-22 smí exportovat zpět do matriky-index
                ce_koz = db.conn.execute(
                    "SELECT entry_uid FROM consensus_entries WHERE volume_uid = ? AND scan_index = 74",
                    ("czarch:soa-plzen:kozlany-22",),
                ).fetchone()
                db.save_verification(
                    entry_uid=ce_koz["entry_uid"],
                    target_tier="T3",
                    reviewer="Karel Berka",
                    chosen_orig="zemřelý: Josef Novák | 50 let",
                )
                recompute_consensus(db)
                up_verified = t / "upstream_verified"
                export_upstream_sdileni(db, up_verified, volume_filters=["kozlany-22"], reference_year=2026)
                koz_tsv = (up_verified / "matriky-index" / "knihy" / "portafontium" / "kozlany-22" / "precteno.tsv").read_text(encoding="utf-8")
                self.assertIn(", ověřil Karel Berka ", koz_tsv)
            finally:
                db.close()

    def test_upstream_export_review_fixes(self) -> None:
        # 1) `číslo domovní 13` musí mít přednost před `[Přípisy] ... čp. 117a`
        spalov_218_orig = (
            "[N Spálov 1851–1883, Sv. IV, str. 714] 1876 listopádu 22. narozena; číslo domovní 13; Juliana Jakubec – kat.\n"
            "[Otec] František Jakubec, povětrný mlynář z Spálova, syn + Jána Jakubce z Malého Klokočova, "
            "a manželky jeho Marianny rozené Seidler z Malého Klokočova\n"
            "[Matka] Marianna, dcera + Ondřeje Krála z Spálova, a manželky jeho Theresie rozené Ambrož z Spálova\n"
            "[Kmotři] Josef Strýk, rolník z Spálova; Karolina, jeho manželka\n"
            "[Přípisy] Zemřela dne 8. srpna 1960 ve Spálově čp. 117a."
        )
        self.assertEqual(extract_house_numbers(spalov_218_orig), ["13", "117a"])

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "review.db")
            try:
                # 2) _infer_parish musí správně určit „Spálov“ u obou typů svazků
                v_sp_n = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="N Spálov 1851–1883, Sv. IV",
                    url="https://digi.archives.cz/da/permalink/be949c80-f13c-102f-8255-0050568c0263",
                    signature="N Spálov 1851–1883, Sv. IV",
                    records={"N": "1851–1883"},
                )
                v_sp_o = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="O, I-O Heltínov, Luboměř, Spálov 1845–1890, Tom. IV",
                    url="https://digi.archives.cz/da/permalink/be949a32-f13c-102f-8255-0050568c0263",
                    signature="O, I-O Heltínov, Luboměř, Spálov 1845–1890, Tom. IV",
                    places=["Heltínov", "Luboměř", "Spálov"],
                    records={"O": "1845–1890"},
                    notes=["Farní úřad Spálov. 204 snímků."],
                )
                db.upsert_landmark(volume_uid=v_sp_n, scan_index=218, landmark_type="year_start", record_type="N", year_from=1876, place="Spálov")
                db.upsert_landmark(volume_uid=v_sp_o, scan_index=49, landmark_type="year_start", record_type="O", year_from=1863, place="Spálov")

                # Dlouhý zápis N (> 650 znaků) se dvěma modely v konsenzu (ověřuje neuseknuté `ostatni`, strukturované `osoby` a více modelů v `cetl`)
                long_n_orig = (
                    "[N Spálov 1851–1883, Sv. IV, str. 714] 1876 listopádu 22. narozena, 23. pokřtena; "
                    "Klement Doleček, farář; číslo domovní 13; Juliana Jakubec – kat., děvče, manželské; "
                    "babka Josefa Ondřej, číslo 141 v Spálově\n"
                    "[Otec] František Jakubec, povětrný mlynář z Spálova, syn + Jána Jakubce, rolníka z Malého Klokočova, "
                    "a manželky jeho Marianny rozené Seidler z Malého Klokočova\n"
                    "[Matka] Marianna, dcera + Ondřeje Krála, výměnkáře z Spálova, "
                    "a manželky jeho Theresie rozené Ambrož z Spálova\n"
                    "[Kmotři] Josef Strýk, rolník z Spálova; Karolina, jeho manželka; Klement Doleček, podpisatel jmena\n"
                    "[Přípisy] copul. cum Ernesto Rambossek am 23. 11. 1897 in Bernhau, Pf. Amt II/44. "
                    "– Zemřela dne 8. srpna 1960 ve Spálově čp. 117a."
                )
                s_n = db.upsert_scan(volume_uid=v_sp_n, scan_index=218)
                db.upsert_reading(
                    {
                        "volume_uid": v_sp_n,
                        "scan_uid": s_n,
                        "scan_index": 218,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "sp_218_a",
                        "model_id": "gemini-3.8-flash/medium",
                        "record_type": "N",
                        "event_date_iso": "1876-11-22",
                        "event_year": 1876,
                        "settlement": "Spálov",
                        "house_number": "13",
                        "orig_text": long_n_orig,
                        "matriky_index_eligible": 1,
                    }
                )
                db.upsert_reading(
                    {
                        "volume_uid": v_sp_n,
                        "scan_uid": s_n,
                        "scan_index": 218,
                        "source_project": "ProjB",
                        "source_adapter": "vzoha",
                        "source_record_key": "sp_218_b",
                        "model_id": "claude-opus-5-5/xhigh",
                        "record_type": "N",
                        "event_date_iso": "1876-11-22",
                        "event_year": 1876,
                        "settlement": "Spálov",
                        "house_number": "13",
                        "orig_text": long_n_orig,
                        "matriky_index_eligible": 1,
                    }
                )

                # Zápis sňatku O
                o_orig = (
                    "[O Spálov 1845–1890, Tom. IV, Pag. 169] 1863 September 1. ten; Josef Tichý, Cooperator\n"
                    "[Bräutigam] Haus Nro 110; Jakob Kral, Gärtler in Sponau, Sohn des + Andreas Kral, Bauers in Sponau, "
                    "und dessen Eheweibes Theresia gebornen Ambrož in Sponau; kath., 23 J., ledig\n"
                    "[Braut] Haus Nro 114; Karolina, Tochter des Simon Šustek, Ausgedingers in Sponau, "
                    "und dessen Eheweibes Josefa gebornen Biskup in Laudmer; kath., 30 J., ledig\n"
                    "[Beystaende] Josef Stryk, Bauer in Sponau; Georg Löw, Bauer in Sponau\n"
                    "[Doklady] Die Ehelizenz vom k. k. Bezirksamte zu Weißkirchen dtto 14. August 1863 Nro 171."
                )
                s_o = db.upsert_scan(volume_uid=v_sp_o, scan_index=49)
                db.upsert_reading(
                    {
                        "volume_uid": v_sp_o,
                        "scan_uid": s_o,
                        "scan_index": 49,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "sp_49",
                        "model_id": "claude/rodokmen-skill",
                        "record_type": "O",
                        "event_date_iso": "1863-09-01",
                        "event_year": 1863,
                        "settlement": "Spálov",
                        "house_number": "110",
                        "orig_text": o_orig,
                        "matriky_index_eligible": 1,
                    }
                )

                recompute_consensus(db)
                out = t / "review_out"
                res = export_upstream_sdileni(
                    db,
                    out,
                    contributor_by="KarelBerka",
                    reader_name="Karel Berka",
                    default_model_effort="gemini-3.8-flash/medium",
                    reference_year=2026,
                )
                self.assertEqual(res["index_books"], 2)
                self.assertEqual(res["mapa_files"], 2)
                val = validate_upstream_export(out, reference_year=2026)
                self.assertTrue(val["ok"], val["errors"])

                # Ověř kniha.yaml (farnost Spálov, obsah popisuje snimek, poznamka zmiňuje czarch)
                ky_n = (out / "matriky-index" / "knihy" / "zaopava" / "be949c80" / "kniha.yaml").read_text(encoding="utf-8")
                ky_o = (out / "matriky-index" / "knihy" / "zaopava" / "be949a32" / "kniha.yaml").read_text(encoding="utf-8")
                self.assertIn('farnost: "Spálov"', ky_n)
                self.assertIn('farnost: "Spálov"', ky_o)
                self.assertIn("snímek = pořadové číslo skenu", ky_n)
                self.assertIn('poznamka: "Exportováno z czarch', ky_n)

                mapa_n = json.loads((out / "mapa-matrik" / "data" / "za-opava" / "be949c80-f13c-102f-8255-0050568c0263.json").read_text(encoding="utf-8"))
                mapa_o = json.loads((out / "mapa-matrik" / "data" / "za-opava" / "be949a32-f13c-102f-8255-0050568c0263.json").read_text(encoding="utf-8"))
                self.assertEqual(mapa_n["parish"], "Spálov")
                self.assertEqual(mapa_o["parish"], "Spálov")

                # Ověř precteno.tsv (celé ostatni bez useknutí, strukturované osoby, všechny modely v cetl)
                tsv_n = (out / "matriky-index" / "knihy" / "zaopava" / "be949c80" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                cols_n = tsv_n[1].split("\t")
                self.assertEqual(cols_n[3], "Spálov 13")
                self.assertTrue(cols_n[4].startswith("dítě: Juliana Jakubec; otec: František Jakubec"))
                self.assertIn("; matka: Marianna, dcera + Ondřeje Krála", cols_n[4])
                self.assertIn("Zemřela dne 8. srpna 1960 ve Spálově čp. 117a.", cols_n[5])
                self.assertIn("Josef Strýk", cols_n[5])
                self.assertIn("gemini-3.8-flash/medium", cols_n[7])
                self.assertIn("claude-opus-5-5/xhigh", cols_n[7])

                tsv_o = (out / "matriky-index" / "knihy" / "zaopava" / "be949a32" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                cols_o = tsv_o[1].split("\t")
                self.assertTrue(cols_o[4].startswith("ženich: Jakob Kral, Gärtler in Sponau"))
                self.assertIn("; nevěsta: Karolina, Tochter des Simon Šustek", cols_o[4])
                self.assertNotIn("Haus Nro 110", cols_o[4])
                self.assertIn("Die Ehelizenz vom k. k. Bezirksamte zu Weißkirchen dtto 14. August 1863 Nro 171.", cols_o[5])
                self.assertIn("Karel Berka + gemini-3.8-flash/medium", cols_o[7])
            finally:
                db.close()

    def test_upstream_export_pr161_osoby_and_attachments(self) -> None:
        """Ověří připomínky z PR #161 (pe-pan/matriky-index): bez náboženství/dat a středníků v `osoby` + samostatné řádky `J` pro přílohy na jiném snímku."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "pr161.db")
            try:
                v_hr = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="N Březová, Lesní Albrechtice 1865–1903, sign. Hr II 12",
                    url="https://digi.archives.cz/da/permalink/be84625c-f13c-102f-8255-0050568c0263",
                    signature="N Březová, Lesní Albrechtice 1865–1903, sign. Hr II 12",
                    records={"N": "1865–1903"},
                )
                v_sp = db.resolve_or_register_volume(
                    archiv_text="ZA Opava",
                    svazek_text="N Spálov 1851–1883, Sv. IV",
                    url="https://digi.archives.cz/da/permalink/be949c80-f13c-102f-8255-0050568c0263",
                    signature="N Spálov 1851–1883, Sv. IV",
                    records={"N": "1851–1883"},
                )
                v_pf = db.resolve_or_register_volume(
                    archiv_text="SOA Plzeň",
                    svazek_text="O Neurazy 1808–1856, Neurazy 11",
                    url="https://www.portafontium.eu/register/soap-kt/neurazy-11",
                    signature="O Neurazy 1808–1856, Neurazy 11",
                    records={"O": "1808–1856"},
                )

                # 1) Hr II 12 sn. 441 (; kath.; nar. ...) a sn. 443 (– nar. ... Sezdáni byli ...)
                s441 = db.upsert_scan(volume_uid=v_hr, scan_index=441)
                db.upsert_reading(
                    {
                        "volume_uid": v_hr,
                        "scan_uid": s441,
                        "scan_index": 441,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "hr_441",
                        "model_id": "claude-opus-4-6/neuvedeno",
                        "record_type": "N",
                        "event_date_iso": "1901-02-22",
                        "event_year": 1901,
                        "settlement": "Lesní Albrechtice",
                        "house_number": "15",
                        "orig_text": (
                            "[Geburtsbuch Albrechtice 1901] 1901 února 22. narozena; Haus-Nr. 15; Anna – kath.\n"
                            "[Vater] František Vícha, sedlák v Albrechticích, syn Františka Víchy; kath.; nar. 18/8 1861\n"
                            "[Mutter] Marie, dcera Vincence Víchy, rolníka v Albrechticích; kath.; nar. 21/3 1869\n"
                            "[Pozn.] Sezdáni byli 23/1 1893."
                        ),
                        "matriky_index_eligible": 1,
                    }
                )
                s443 = db.upsert_scan(volume_uid=v_hr, scan_index=443)
                db.upsert_reading(
                    {
                        "volume_uid": v_hr,
                        "scan_uid": s443,
                        "scan_index": 443,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "hr_443",
                        "model_id": "claude-opus-4-6/neuvedeno",
                        "record_type": "N",
                        "event_date_iso": "1901-10-02",
                        "event_year": 1901,
                        "settlement": "Lesní Albrechtice",
                        "house_number": "16",
                        "orig_text": (
                            "[Jméno] Josef – kat., muž., manž.\n"
                            "[Otec] Josef Gebauer, sedlák v Albrechticích – nar. 10/3 1873\n"
                            "[Matka] Marie, dcera Josefa Scholastra, sedláka v Albrechticích – nar. 9/5 1878. Sezdáni byli 19/9 1899."
                        ),
                        "matriky_index_eligible": 1,
                    }
                )

                # 2) Spálov Sv. IV sn. 168 s vloženým [Farní lístek na sn. 167] -> samostatný řádek typu `J` na sn. 167 před sn. 168
                s168 = db.upsert_scan(
                    volume_uid=v_sp,
                    scan_index=168,
                    permalink="https://digi.archives.cz/da/permalink/be949c80-f13c-102f-8255-0050568c0263?scan=168",
                )
                db.upsert_reading(
                    {
                        "volume_uid": v_sp,
                        "scan_uid": s168,
                        "scan_index": 168,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "sp_168",
                        "model_id": "claude-opus-4-6/neuvedeno",
                        "record_type": "N",
                        "event_date_iso": "1868-07-28",
                        "event_year": 1868,
                        "settlement": "Spálov",
                        "house_number": "202",
                        "permalink": "https://digi.archives.cz/da/permalink/be949c80-f13c-102f-8255-0050568c0263?scan=168",
                        "orig_text": (
                            "[N Spálov 1851–1883, Sv. IV, str. 616] 1868 července 28. narozen; číslo domovní 202; Ernest Rambossek – kat.\n"
                            "[Otec] Ján Rambossek, domkař z Spálova\n"
                            "[Matka] Josefa, dcera + Matěje Krála z Spálova\n"
                            "[Farní lístek na sn. 167] Rambossek Arnošt oo Juliana Jakubec 23. 11. 1897 in Bernhau II/44 | Rambossek Arnošt * 28/VII. 1868"
                        ),
                        "matriky_index_eligible": 1,
                    }
                )

                # 3) Tabulkové sloupce s číslem domu před `|` ("16 | Kateřina ... | kat. | 22 | svob.")
                s23 = db.upsert_scan(volume_uid=v_pf, scan_index=23)
                db.upsert_reading(
                    {
                        "volume_uid": v_pf,
                        "scan_uid": s23,
                        "scan_index": 23,
                        "source_project": "ProjA",
                        "source_adapter": "sarson",
                        "source_record_key": "pf_23",
                        "model_id": "claude-opus-4-6/neuvedeno",
                        "record_type": "O",
                        "event_date_iso": "1850-01-29",
                        "event_year": 1850,
                        "settlement": "Neurazy",
                        "house_number": "41",
                        "orig_text": (
                            "[Ženich] Jakub Wítowec, syn Bartoloměge Wítowce | kat. | 36 | svob.\n"
                            "[Nevěsta] 16 | Kateřina Dcera + Frantisska Brožjka z Neuraz N. 16 | kat. | 22 | svob."
                        ),
                        "matriky_index_eligible": 1,
                    }
                )

                recompute_consensus(db)
                out = t / "pr161_out"
                res = export_upstream_sdileni(db, out, contributor_by="KarelBerka", reader_name="Karel Berka", reference_year=2026)
                self.assertEqual(res["index_books"], 3)
                self.assertEqual(res["index_rows"], 5)  # 4 hlavní + 1 příloha `J` na sn. 167
                val = validate_upstream_export(out, reference_year=2026)
                self.assertTrue(val["ok"], val["errors"])

                # Kontrola Hr II 12 sn. 441 a 443 (vč. povinného 10. sloupce `text` s oddělovačem `|`)
                hr_lines = (out / "matriky-index" / "knihy" / "zaopava" / "be84625c" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                self.assertEqual(hr_lines[0].split("\t")[-1], "text")
                c441 = hr_lines[1].split("\t")
                self.assertEqual(len(c441), 10)
                self.assertIn("|", c441[9])
                self.assertIn("František Vícha", c441[9])
                self.assertNotIn("[Vater]", c441[9])
                self.assertEqual(
                    c441[4],
                    "dítě: Anna; otec: František Vícha, sedlák v Albrechticích, syn Františka Víchy; "
                    "matka: Marie, dcera Vincence Víchy, rolníka v Albrechticích",
                )
                self.assertNotIn("kath.", c441[4])
                self.assertNotIn("nar.", c441[4])
                self.assertIn("otec: kath., nar. 18/8 1861", c441[5])
                self.assertIn("matka: kath., nar. 21/3 1869", c441[5])

                c443 = hr_lines[2].split("\t")
                self.assertEqual(
                    c443[4],
                    "dítě: Josef; otec: Josef Gebauer, sedlák v Albrechticích; matka: Marie, dcera Josefa Scholastra, sedláka v Albrechticích",
                )
                self.assertNotIn("nar.", c443[4])
                self.assertNotIn("Sezdáni", c443[4])
                self.assertIn("otec: nar. 10/3 1873", c443[5])
                self.assertIn("matka: nar. 9/5 1878. Sezdáni byli 19/9 1899.", c443[5])

                # Kontrola Spálov Sv. IV: sn. 167 (typ J) řazen před sn. 168 (typ N) s přepsaným scan=167 v odkazu
                sp_lines = (out / "matriky-index" / "knihy" / "zaopava" / "be949c80" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(sp_lines), 3)
                c167 = sp_lines[1].split("\t")
                c168 = sp_lines[2].split("\t")
                self.assertEqual(c167[0], "167")
                self.assertEqual(c167[1], "")
                self.assertEqual(c167[2], "J")
                self.assertEqual(c167[4], "Rambossek Arnošt; Juliana Jakubec")
                self.assertTrue(c167[5].startswith("Farní lístek: Rambossek Arnošt oo Juliana Jakubec"))
                self.assertIn("scan=167", c167[8])
                self.assertEqual(c168[0], "168")
                self.assertEqual(c168[2], "N")
                self.assertNotIn("Farní lístek", c168[5])

                # Ověř i `build_matriky_index_tsv_rows` (včetně přiloženého `J` řádku)
                tsv_items = [
                    it for it in build_matriky_index_tsv_rows(db, only_verified=False, reference_year=2026)
                    if it["book_path"] == "knihy/zaopava/be949c80/precteno.tsv"
                ]
                self.assertEqual(len(tsv_items), 2)
                self.assertTrue(any(item["line"].startswith("167\t\tJ\t") for item in tsv_items))

                # Kontrola Porta fontium (úvodní `16 | Kateřina ...`)
                pf_lines = (out / "matriky-index" / "knihy" / "portafontium" / "neurazy-11" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                c23 = pf_lines[1].split("\t")
                self.assertIn("nevěsta: Kateřina Dcera + Frantisska Brožjka z Neuraz N. 16", c23[4])
                self.assertIn("nevěsta: 16, kat., 22, svob.", c23[5])

                # Validátor musí odhalit pokus o samostatné `; kath.; nar. 1861` v `osoby`
                bad_tsv = out / "matriky-index" / "knihy" / "zaopava" / "be84625c" / "precteno.tsv"
                bad_tsv.write_text(
                    bad_tsv.read_text(encoding="utf-8").replace("dítě: Anna;", "dítě: Anna; kath.; nar. 1861;"),
                    encoding="utf-8",
                )
                val_bad = validate_upstream_export(out, reference_year=2026)
                self.assertFalse(val_bad["ok"])
                self.assertTrue(any("náboženstvím/datem" in e for e in val_bad["errors"]), val_bad["errors"])

                # Dva starší ZAO Opava xid se stejným serverovým prefixem `29e3f91ac933f2f4:` se nesmí přepsat v jedné složce
                from czarch.exporters.csv_index import _resolve_index_book_id

                id_a = _resolve_index_book_id(
                    "zaopava",
                    "29e3f91ac933f2f4:-2f6a35b5:1416dd44d60:-7ef6",
                    {"url": "https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:-2f6a35b5:1416dd44d60:-7ef6", "signature": "Z Spálov Sv. V"},
                )
                id_b = _resolve_index_book_id(
                    "zaopava",
                    "29e3f91ac933f2f4:-2641c770:149084a24a7:-7e8d",
                    {"url": "https://digi.archives.cz/da/permalink?xid=29e3f91ac933f2f4:-2641c770:149084a24a7:-7e8d", "signature": "O Barnov Tom. II"},
                )
                self.assertEqual(id_a, "1416dd44d60--7ef6")
                self.assertEqual(id_b, "149084a24a7--7e8d")
                self.assertNotEqual(id_a, id_b)

                # VČA/ARON kniha.yaml musí použít plný `title` místo krátké signatury a uvést „v ARON“ v `obsah`
                v_vca_rich = db.resolve_or_register_volume(
                    archiv_text="SOA Zámrsk",
                    svazek_text="sign. 23-1",
                    url="https://aron.vychodoceskearchivy.cz/apu/1fe9c209-25bf-47d8-99b3-22adea3d960c",
                    signature="sign. 23-1",
                    records={"N": "1770-4.1784"},
                    places=["České Petrovice"],
                )
                db.conn.execute(
                    "UPDATE volumes SET title = ? WHERE volume_uid = ?",
                    ("Farní úřad České Petrovice, sign. 23-1 (1770-4.1784)", v_vca_rich),
                )
                s_cp = db.upsert_scan(volume_uid=v_vca_rich, scan_index=7)
                db.upsert_reading(
                    {
                        "volume_uid": v_vca_rich,
                        "scan_uid": s_cp,
                        "scan_index": 7,
                        "source_project": "Obec-Ceske-Petrovice",
                        "source_adapter": "ceske_petrovice",
                        "source_record_key": "cp_test_7",
                        "model_id": "gemini-3.8-flash/medium",
                        "record_type": "N",
                        "event_date_iso": "1771-04-07",
                        "event_year": 1771,
                        "settlement": "České Petrovice",
                        "house_number": "7",
                        "orig_text": "[Datum] 1771-04-07\n[Křtěnec] Josephus\n[Otec] Hanig Josephus\n[Matka] Joanna",
                        "matriky_index_eligible": 1,
                    }
                )
                recompute_consensus(db)
                out_vca = t / "out_vca_rich"
                export_upstream_sdileni(db, out_vca, volume_filters=["1fe9c209"], reference_year=2026)
                ky_vca = (out_vca / "matriky-index" / "knihy" / "vca" / "1fe9c209" / "kniha.yaml").read_text(encoding="utf-8")
                self.assertIn('nazev: "Farní úřad České Petrovice, sign. 23-1 (1770-4.1784)"', ky_vca)
                self.assertIn('obsah: "snímek = pořadí snímku v ARON; zatím jen jednotlivé zápisy"', ky_vca)
            finally:
                db.close()

    def test_ceske_petrovice_extended_parish_scitani_scrub_and_upstream_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            cp_root = t / "cp_ext"
            (cp_root / "data" / "matriky").mkdir(parents=True)
            (cp_root / "data" / "scitani").mkdir(parents=True)
            (cp_root / "data" / "archival_sources.json").write_text(
                json.dumps(
                    {
                        "aron_parish_registers": [
                            {
                                "sign": "23-4",
                                "apu_id": "23efb07e-a2bc-43c1-bcde-000000000004",
                                "types": ["O"],
                                "dates": "1784-1856",
                                "scans": 90,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/23efb07e-a2bc-43c1-bcde-000000000004",
                                "inspected_scans": [5],
                            },
                            {
                                "sign": "23-5",
                                "apu_id": "cb9cbdda-7c5a-4d30-9f4e-000000000005",
                                "types": ["Z"],
                                "dates": "1783-1844",
                                "scans": 110,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/cb9cbdda-7c5a-4d30-9f4e-000000000005",
                                "inspected_scans": [5],
                            },
                        ],
                        "aron_censuses": [
                            {
                                "year": 1880,
                                "apu_id": "aaaaaaaa-1880-4000-8000-000000001880",
                                "scans": 200,
                                "permalink": "https://aron.vychodoceskearchivy.cz/apu/aaaaaaaa-1880-4000-8000-000000001880",
                                "inspected_scans": [1],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "data" / "scitani" / "1880_sv1.json").write_text(
                json.dumps(
                    {
                        "year": 1880,
                        "part": "sv1",
                        "census_date": "1880-12-31",
                        "apu_id": "aaaaaaaa-1880-4000-8000-000000001880",
                        "inspected_scans": [1],
                        "houses": {
                            "1": {
                                "cp": "1",
                                "scan_inside": 1,
                                "house_owner": "Umlauf Josef",
                                "inhabited": True,
                                "inhabitants": [{"name": "Umlauf Josef", "birthYear": 1840, "relation": "majitel"}],
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "data" / "matriky" / "23_4.json").write_text(
                json.dumps(
                    {
                        "volume": {"sign": "23-4", "dates": "1784-1856", "apu_id": "23efb07e-a2bc-43c1-bcde-000000000004"},
                        "entries": [
                            {
                                "id": "m_23_4_s005_O_01",
                                "sign": "23-4",
                                "record_type": "O",
                                "year": 1784,
                                "date_raw": "4. Novembris 1784",
                                "date_iso": "1784-11-04",
                                "scan": 5,
                                "house_number": "12",
                                "epistemic": "doc",
                                "subject": "Florianus Schroller × Theresia Pacha",
                                "father": "Florianus, filius Josephum Schroller",
                                "mother": "Theresia, filia Josephi Pacha",
                                "transcription": "Copulati sunt Florianus et Theresia.",
                                "notes": "Poznamka (neverejne/data/matriky_23_6333_protected.json) po r. 1925.",
                            },
                            {
                                "id": "m_23_4_draft",
                                "sign": "23-4",
                                "record_type": "O",
                                "year": 1785,
                                "scan": 6,
                                "epistemic": "ocr-draft",
                                "subject": "Draft Person",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (cp_root / "data" / "matriky" / "23_5.json").write_text(
                json.dumps(
                    {
                        "volume": {"sign": "23-5", "dates": "1783-1844", "apu_id": "cb9cbdda-7c5a-4d30-9f4e-000000000005"},
                        "entries": [
                            {
                                "id": "m_23_5_s005_Z_01",
                                "sign": "23-5",
                                "record_type": "Z",
                                "year": 1784,
                                "date_raw": "1784-11-06",
                                "date_iso": "1784-11-06",
                                "scan": 5,
                                "house_number": "14",
                                "neue_cp_mapped": "99",
                                "epistemic": "doc",
                                "subject": "Antonius Langer",
                                "transcription": "[doc] Obiit Antonius Langer.",
                            },
                            {
                                "id": "m_23_5_s005_Z_02",
                                "sign": "23-5",
                                "record_type": "Z",
                                "year": 1784,
                                "date_raw": "1784-11-08",
                                "date_iso": "1784-11-08",
                                "scan": 5,
                                "house_number": "14",
                                "epistemic": "doc",
                                "subject": "Johann Langer [?]",
                                "transcription": "Obiit Johann Langer [?].",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            db = CzarchDB(t / "cp_ext.db")
            try:
                res = ingest_ceske_petrovice_project(
                    db,
                    cp_root,
                    project_name="Obec-Ceske-Petrovice",
                    reference_year=2026,
                    default_model="gemini-3.8-flash/medium",
                )
                self.assertEqual(res["readings"], 4)
                recompute_consensus(db)
                out = t / "out_ext"
                up = export_upstream_sdileni(
                    db,
                    out,
                    reader_name="Karel Berka",
                    default_model_effort="gemini-3.8-flash/medium",
                    reference_year=2026,
                )
                self.assertEqual(up["index_books"], 2)
                tsv_o = (out / "matriky-index" / "knihy" / "vca" / "23efb07e" / "precteno.tsv").read_text(encoding="utf-8")
                self.assertIn("ženich: Florianus Schroller; nevěsta: Theresia Pacha", tsv_o)
                self.assertNotIn("neverejne/", tsv_o)
                self.assertNotIn("[Datum]", tsv_o)
                self.assertNotIn("[Číslo domu]", tsv_o)
                tsv_z_lines = (out / "matriky-index" / "knihy" / "vca" / "cb9cbdda" / "precteno.tsv").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(tsv_z_lines), 3)  # oba zápisy téhož domu i příjmení na sn. 5 zachovány odděleně
                self.assertIn("České Petrovice 14\t", tsv_z_lines[1])  # nikoli převod 99
                self.assertNotIn("nově čp.", tsv_z_lines[1])
                self.assertNotIn("[doc]", tsv_z_lines[1])
                self.assertEqual(tsv_z_lines[1].split("\t")[6], "střední")
                self.assertEqual(tsv_z_lines[2].split("\t")[6], "nízká")  # nejisté [?] -> nízká
                self.assertIn("zemřelý: Antonius Langer", tsv_z_lines[1])
                self.assertNotIn("[Datum]", tsv_z_lines[1])
                self.assertNotIn("[Číslo domu]", tsv_z_lines[1])
            finally:
                db.close()

    def test_pr621_house_number_and_settlement_priority_fixes(self) -> None:
        """Ověří regresní opravy z revize PR #621: hlavičkové Nr./Nro. před čp. děda/jiné obce, priorita obce před popisem svazku a sňatek ze dvou obcí."""
        from czarch.exporters.csv_index import _normalize_index_settlement_and_house

        # 1) be8461e4 sn. 74: Nr. 16 v hlavičce nesmí přebít Dittersdorf N. 47 / čp. 47 v shrnutí
        sn74_orig = (
            "[Datum] Fol. 35, Olbersdorf anno 1846; Januar 11. geboren / 12. getauft; Nr. 16\n"
            "[Jméno] Joseph – kath., männl., ehelich\n"
            "[Vater] Johann Gebauer, Bauer in Olbersdorf\n"
            "[Mutter] Maria, Tochter des + Johann Malar, Bauers in Dittersdorf N. 47"
        )
        sn74_summary = "Josef, narozen 11. 1. 1846 v Lesních Albrechticích. Matka dcera sedláka v Dětřichovicích čp. 47."
        self.assertEqual(extract_house_numbers(sn74_orig, sn74_summary)[0], "16")
        self.assertEqual(_normalize_index_settlement_and_house("Lesní Albrechtice", sn74_orig, "47"), ("Lesní Albrechtice", "16"))

        # 2) be8461e4 sn. 78: Nr. 7 v hlavičce nesmí přebít čp. 19 děda v [Vater] a shrnutí
        sn78_orig = (
            "[Datum] Fol. 39, Olbersdorf anno 1847; Juni 2.; Nr. 7\n"
            "[Jméno] Francisca – kath., weibl., ehelich\n"
            "[Vater] Anton Burdik, Halbbauer in Olbersdorf, Sohn des Johann Burdik, Ausgedingers in Olbersdorf Nro 19\n"
            "[Mutter] Josepha, Tochter des Georg Feglar, Halbbauers in Olbersdorf Nro 7"
        )
        sn78_summary = "Františka, otec syn výminkáře v Albrechticích čp. 19, matka dcera pololáníka v Albrechticích čp. 7."
        self.assertEqual(extract_house_numbers(sn78_orig, sn78_summary)[0], "7")
        self.assertEqual(_normalize_index_settlement_and_house("Lesní Albrechtice", sn78_orig, "19"), ("Lesní Albrechtice", "7"))

        # 3) be979e58 sn. 147: `Pag. 54, Nro. 9` v knize nesmí přebít `[Číslo domu] 22.`
        sn147_orig = (
            "[Kniha a strana] Dlouhomilov 1878. Sterbregister., Pag. 54, Nro. 9\n"
            "[Úmrtí a pohřeb] 1878. Prosinec 9. zemřel\n"
            "[Číslo domu] 22.\n"
            "[Zemřelý] Peter Dvořák"
        )
        self.assertEqual(extract_house_numbers(sn147_orig)[0], "22")
        self.assertEqual(_normalize_index_settlement_and_house("Dlouhomilov", sn147_orig, "9"), ("Dlouhomilov", "22"))

        # 4) be97aee8 sn. 34: „v Lesnici“ v názvu zápisu nesmí přebít „Kolšov“ v popisu svazku
        self.assertEqual(
            extract_settlement_from_texts(
                "Křest Karla Berky v Lesnici (1884)",
                "[Čp.] 8\n[Matka] Anna, dcera Jana Berky v Lesnici",
                "Oddíly po obcích; Kolšov kolem sn. 170; Lesnice od sn. 2",
            ),
            "Lesnice",
        )

        # 5) be94aeb4 sn. 105: Sňatek se dvěma domy `Haus Numer 180 / 148` a dvěma obcemi (Spálov / Potštát)
        sn105_orig = (
            "[O Potštát 1786–1856, Pag. 44] 1851 Juni den 10ten; Jo. Lohner, Parochus; Haus Numer 180 / 148\n"
            "[Bräutigam] Johann Rambossek, Tabak-Verschleißer in Sponau, Sohn des + Josef Rambossek in Konitz\n"
            "[Braut] Aloisia, Tochter des Karl Hofmann, Webermeisters in Bodenstadt"
        )
        self.assertEqual(
            extract_settlement_from_texts("První sňatek Jana Rambosska v Potštátě (1851)", sn105_orig),
            "Potštát",
        )
        self.assertEqual(
            _normalize_index_settlement_and_house("", sn105_orig, "180"),
            ("Spálov 180 (ženich); Potštát 148 (nevěsta)", ""),
        )

    def test_batch5_unescape_ort_dual_marriage_and_pre1770_house(self) -> None:
        """Ověří opravy z auditu Dávky 5: doslovné \\n, [Ort], dvojí obec u sňatku, zákaz anachronického čp. před 1770 a čištění redakčních závorek."""
        from czarch.exporters.csv_index import (
            _extract_index_entry_and_attachments,
            _format_verbatim_text_for_index,
            _infer_parish,
            _normalize_index_settlement_and_house,
        )

        # 1) Doslovné \n v orig_text (120f9b45c5a--7330 sn. 15)
        escaped_orig = (
            "[Kniha a strana] V, Str. 15.\\n"
            "[Číslo domu] 58\\n"
            "[Křtěnec] Jaroslav | kat. 1\\n"
            "[Otec] Jan Berka domkař v Leštině | kat. 1\\n"
            "[Matka] Marie dcera Jiřího Chlebníčka | kat. 1"
        )
        osoby, ost, _ = _extract_index_entry_and_attachments(escaped_orig, "N", 15, None, "", ["Leština"])
        self.assertIn("dítě: Jaroslav", osoby)
        self.assertIn("otec: Jan Berka domkař v Leštině", osoby)
        self.assertNotIn("\\n", ost)
        txt = _format_verbatim_text_for_index(escaped_orig, 15)
        self.assertNotIn("\\n", txt)
        self.assertNotIn("[Otec]", txt)

        # 2) [Ort] Waltersdorf před [Anmerkung] weggezogen nach Olbersdorf (be857fca sn. 123)
        walt_orig = (
            "[Haus-Nr.] 47\n"
            "[Name] Maria Scholaster\n"
            "[Ort] Waltersdorf – kath., weibl., ehel.\n"
            "[Anmerkung] weggezogen nach Olbersdorf bei Briesau\n"
            "[Vater] Scholaster Josef, Häusler in Waltersdorf\n"
            "[Mutter] Marta, Tochter des Josef Brossmann"
        )
        self.assertEqual(
            _normalize_index_settlement_and_house("Lesní Albrechtice", walt_orig, "47", event_year=1878),
            ("Valteřovice", "47"),
        )
        osoby_w, _, _ = _extract_index_entry_and_attachments(walt_orig, "N", 123, None, "", ["Valteřovice"])
        self.assertTrue(osoby_w.startswith("dítě: Maria Scholaster; otec: Scholaster Josef"))

        # 3) Dvojí obec a dům u sňatku: Barnov 1897 (149084a24a7--7e8d) a Leština 1835 (be97b3e8)
        barnov_orig = (
            "[Trauungs-Matrik Bernhau] 1897 November 23.\n"
            "[Bräutigam] Haus-Nro. 203; Ernest Rambossek, Kaufmann in Sponau, Sohn des + Johann Rambossek\n"
            "[Braut] Haus-Nr. 56; Juliana Jakubec, derzeit in Bernhau, Tochter des + Franz Jakubec"
        )
        self.assertEqual(
            _normalize_index_settlement_and_house("Barnov", barnov_orig, "203", event_year=1897),
            ("Spálov 203 (ženich); Barnov 56 (nevěsta)", ""),
        )
        lestina_orig = (
            "[Bräutigam - Haus Nro] 25 [Kolleschau]\n"
            "[Braut - Haus Nro] 82 [Lesche]"
        )
        self.assertEqual(
            _normalize_index_settlement_and_house("Leština", lestina_orig, "25", event_year=1835),
            ("Kolšov 25 (ženich); Leština 82 (nevěsta)", ""),
        )

        # 4) Anachronické čp. před rokem 1770 (be97b69a sn. 207 z r. 1763)
        pre1770_orig = "[Pokřtěný] Paulus\n[Rodiče] Paulus Dworzak rusticus Dlomilovio, Barbara"
        self.assertEqual(
            _normalize_index_settlement_and_house("Dlouhomilov", pre1770_orig, "22", event_year=1763),
            ("Dlouhomilov", ""),
        )

        # 5) Čištění redakčních závorek a inline | [Vater] | [Mutter]
        inline_orig = (
            "[Geburtsbuch Lesche] 27/27 August 1845 | Haus Nro 84 | Berka Johann | "
            "[Vater] Berka Anton, Sohn des + Joseph Berka u. Katharina geb. Horak [dříve čteno Zwarak] | "
            "[Mutter] Magdalena, Tochter des Franz Brökl [chybný údaj matky]"
        )
        osoby_in, _, _ = _extract_index_entry_and_attachments(inline_orig, "N", 181, None, "", ["Leština"])
        self.assertIn("otec: Berka Anton", osoby_in)
        self.assertNotIn("dříve čteno", osoby_in)
        self.assertNotIn("chybný údaj", osoby_in)
        txt_in = _format_verbatim_text_for_index(inline_orig, 181)
        self.assertNotIn("[Vater]", txt_in)
        self.assertNotIn("dříve čteno", txt_in)

        # 6) Farnost Postřelmov pro Chromeč, Leština, Postřelmov, Sudkov
        self.assertEqual(
            _infer_parish({"title": "N Chromeč, Leština, Postřelmov, Sudkov 1834–1864, sign. Zá VII 4", "signature": ""}, []),
            "Postřelmov",
        )

        # 7) Jednořádkové úmrtí (`Z`) a pipe-křest (`N`) musí vytáhnout `zemřelý:` a `dítě:`
        z_inline = (
            "[Z Spálov 1868–1910, Tom. IV, Fol. 170] 1897 červen 8; čp. 106; "
            "Marie, vdova po + Františku Jakubcovi, rozená z Ondřeje Krále; kat., žen., 59 let"
        )
        osoby_z, _, _ = _extract_index_entry_and_attachments(z_inline, "Z", 86, None, "", ["Spálov"])
        self.assertEqual(osoby_z, "zemřelý: Marie, vdova po + Františku Jakubcovi, rozená z Ondřeje Krále")
        self.assertIn("dítě: Berka Johann", osoby_in)


if __name__ == "__main__":
    unittest.main()
