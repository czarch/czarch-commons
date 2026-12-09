"""Testy strukturovaných archivních citací, oprav adaptérů, karet k revizi a benchmarku CER/WER."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from czarch.adapters import ingest_dlouhomilov_project
from czarch.adapters.common import extract_persons_from_text, extract_settlement_from_texts
from czarch.benchmark import compute_cer, compute_wer, evaluate_benchmark_dataset, format_benchmark_markdown
from czarch.citations import clean_volume_signature, format_archival_citation, parse_archival_citation_fields
from czarch.contributions import export_archive_tree, import_contributions, validate_contributions
from czarch.db import CzarchDB
from czarch.korektovna.server import create_server
from czarch.quality import recompute_consensus
from czarch.review_cards import build_review_card_data, render_review_card_html, render_review_card_markdown

ROOT = Path(__file__).resolve().parent.parent


class TestCitationsReviewBenchmark(unittest.TestCase):
    def test_archival_citations_and_clean_signature(self) -> None:
        raw = "ZAO Olomouc, fond Velkostatek Zábřeh (NAD 1549), Grundt und Waisen Register dess Dorffs Bencka (1617–1879), fol. 210 (sn. 146)."
        cleaned = clean_volume_signature(raw)
        self.assertNotIn("fol. 210", cleaned)
        self.assertNotIn("sn. 146", cleaned)
        self.assertIn("1617–1879", cleaned)

        fields_matrika = parse_archival_citation_fields(
            "za-opava",
            svazek_text="O, Z Dlouhomilov 1889–1929, inv. č. 11248, sign. Zá II 7",
            record_type="O",
        )
        self.assertEqual(fields_matrika["archive_branch"], "ZAO – pob. Olomouc")
        self.assertEqual(fields_matrika["fund_abbr"], "f. Sbírka matrik SMK")
        self.assertEqual(fields_matrika["inv_no"], "11248")
        self.assertEqual(fields_matrika["book_signature"], "Zá II 7")
        cit_m = format_archival_citation({"archive_code": "za-opava", **fields_matrika}, scan_index=38)
        self.assertEqual(cit_m, "ZAO – pob. Olomouc, f. Sbírka matrik SMK, inv. č. 11248, sign. Zá II 7, sn. 38")
        self.assertNotIn("NAD", cit_m)

        fields_census_dl = parse_archival_citation_fields(
            "za-opava",
            archiv_text="SOkA Šumperk",
            svazek_text="Sčítání lidu 1880, Dlouhomilov, inv. č. 1476, kart. 330",
            record_type="S",
            places=["Dlouhomilov"],
        )
        self.assertEqual(fields_census_dl["archive_branch"], "SOkA Šumperk")
        self.assertEqual(fields_census_dl["fund_abbr"], "f. OÚ Zábřeh")
        self.assertEqual(fields_census_dl["box_no"], "kart. 330")

        fields_census_bk = parse_archival_citation_fields(
            "za-opava",
            archiv_text="SOkA Šumperk",
            svazek_text="Sčítání lidu 1910, Benkov, inv. č. 1086, kart. 365",
            record_type="S",
            places=["Benkov"],
        )
        self.assertEqual(fields_census_bk["fund_abbr"], "f. OÚ Šumperk I")

        fields_mza = parse_archival_citation_fields(
            "mza-brno",
            svazek_text="MZA Brno, fond A 3 Stavovské rukopisy, Kniha XVII (1506–1515), inv. č. 98",
        )
        self.assertEqual(fields_mza["archive_branch"], "MZA Brno")
        self.assertEqual(fields_mza["fund_abbr"], "f. A 3 Stavovské rukopisy")
        self.assertEqual(fields_mza["inv_no"], "98")

    def test_adapter_parsing_fixes(self) -> None:
        # 1) Oprava (*1742, †1805, fol. 211f) -> birth_year=1742, birth_place=""
        p1 = extract_persons_from_text(
            "",
            "dále drží grunt syn Johannes Georg Schön (*1742, †1805, fol. 211f).",
            "",
        )
        jg = next(p for p in p1 if "Johannes Georg" in p["name"])
        self.assertEqual(jg["birth_year"], 1742)
        self.assertEqual(jg["birth_place"], "")

        # 2) Oprava [Otec] Motyka Antonín -> surname=Motyka, given_name=Antonín
        p2 = extract_persons_from_text(
            "[Otec] Motyka Antonín, kolář v Bludově\n[Matka] Amalia, dcera Petra Dvořáka",
            "",
            "",
        )
        mot = next(p for p in p2 if "Motyka" in p["name"])
        self.assertEqual(mot["surname"], "Motyka")
        self.assertEqual(mot["given_name"], "Antonín")

        # 3) Oprava settlement + čistý signature u benkovské gruntovnice
        self.assertEqual(extract_settlement_from_texts("ZAO Olomouc, fond Velkostatek Zábřeh"), "")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            dl_dir = t / "dl_benkov"
            (dl_dir / "data").mkdir(parents=True)
            (dl_dir / "data" / "houses.js").write_text(
                "const housesData = "
                + json.dumps(
                    [
                        {
                            "id": "benkov_cp5",
                            "number": "5",
                            "settlement": "Benkov",
                            "timeline": [
                                {
                                    "year": "1738",
                                    "owner": "Georg Schön (*1696, †1762)",
                                    "event": "Dne 28. září 1738 přejímá statek v Benkově; dále syn Johannes Georg (*1742, †1805, fol. 211f).",
                                    "sourceType": "verified",
                                    "source": "ZAO Olomouc, fond Velkostatek Zábřeh (NAD 1549), Grundt und Waisen Register dess Dorffs Bencka (1617–1879), fol. 210 (sn. 147).",
                                    "archiveUrl": "https://digi.archives.cz/da/permalink/1111111111111111:22222222:33333333333:-7000",
                                }
                            ],
                            "census": [],
                        }
                    ],
                    ensure_ascii=False,
                )
                + ";\n",
                encoding="utf-8",
            )
            db = CzarchDB(t / "benkov.db")
            try:
                ingest_dlouhomilov_project(db, dl_dir, project_name="DlouhomilovTest", reference_year=2026)
                recompute_consensus(db)
                vol = db.conn.execute("SELECT * FROM volumes").fetchone()
                self.assertNotIn("fol. 210", vol["signature"])
                self.assertEqual(vol["archive_branch"], "ZAO – pob. Olomouc")
                self.assertEqual(vol["fund_abbr"], "f. Vs Zábřeh")
                ce = db.conn.execute("SELECT settlement FROM consensus_entries").fetchone()
                self.assertEqual(ce["settlement"], "Benkov")
            finally:
                db.close()

    def test_contributions_citation_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "src.db")
            v = db.resolve_or_register_volume(
                url="https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6",
                svazek_text="Z, Dlouhomilov 1930–1949, inv. č. 14834, sign. Zá II 10",
                signature="sign. Zá II 10, inv. č. 14834",
                places=["Dlouhomilov"],
                record_type="Z",
            )
            s = db.upsert_scan(volume_uid=v, scan_index=177, permalink="https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6")
            db.upsert_reading(
                {
                    "volume_uid": v,
                    "scan_uid": s,
                    "scan_index": 177,
                    "source_project": "Obec-Dlouhomilov",
                    "source_adapter": "dlouhomilov",
                    "source_record_key": "z_1939_177",
                    "record_type": "Z",
                    "event_date_iso": "1939-02-01",
                    "event_year": 1939,
                    "settlement": "Dlouhomilov",
                    "house_number": "12",
                    "title": "Úmrtí Františky Minářové",
                    "orig_text": "Františka Minářová roz. Kožoušková",
                    "permalink": "https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6",
                    "is_public_eligible": 1,
                }
            )
            recompute_consensus(db)

            data_dir = t / "czarch_data"
            export_archive_tree(db, data_dir, reference_year=2026)
            db.close()

            val = validate_contributions(data_dir, reference_year=2026)
            self.assertTrue(val["ok"], val["errors"])

            db2 = CzarchDB(t / "dst.db")
            imp = import_contributions(db2, data_dir, reference_year=2026)
            self.assertEqual(imp["volumes"], 1)
            vol2 = db2.conn.execute("SELECT * FROM volumes").fetchone()
            self.assertEqual(vol2["archive_branch"], "ZAO – pob. Olomouc")
            self.assertEqual(vol2["fund_abbr"], "f. Sbírka matrik SMK")
            self.assertEqual(vol2["inv_no"], "14834")
            self.assertEqual(vol2["book_signature"], "Zá II 10")
            db2.close()

    def test_review_cards_and_http_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            db = CzarchDB(t / "rc.db")
            try:
                v = db.resolve_or_register_volume(
                    url="https://digi.archives.cz/da/permalink/dd4acd7737c68136:35b157ca:120f9b45c5a:-7333",
                    svazek_text="O, Z Dlouhomilov 1889–1929, inv. č. 11248, sign. Zá II 7",
                    signature="sign. Zá II 7, inv. č. 11248",
                    places=["Dlouhomilov"],
                    record_type="O",
                )
                s = db.upsert_scan(volume_uid=v, scan_index=38)
                db.upsert_reading(
                    {
                        "volume_uid": v,
                        "scan_uid": s,
                        "scan_index": 38,
                        "source_project": "TajnyRodokmen",
                        "source_adapter": "sarson",
                        "source_record_key": "k_1",
                        "record_type": "O",
                        "event_date_iso": "1907-07-15",
                        "event_year": 1907,
                        "settlement": "Dlouhomilov",
                        "house_number": "22",
                        "title": "Sňatek Dvořák",
                        "orig_text": "[Ženich] Josef Dvořák",
                        "cs_text": "Josef Dvořák",
                        "crop_box": [0.1, 0.15, 0.85, 0.35],
                        "local_preview_path": r"C:\Users\secret\crop.jpg",
                        "permalink": "https://digi.archives.cz/da/permalink/dd4acd7737c68136:35b157ca:120f9b45c5a:-7333",
                    }
                )
                recompute_consensus(db)
                entry_uid = db.conn.execute("SELECT entry_uid FROM consensus_entries LIMIT 1").fetchone()["entry_uid"]

                card = build_review_card_data(db, entry_uid, question="Ověřte prosím čtení příjmení.", anonymize_sources=True)
                self.assertIn("ZAO – pob. Olomouc", card["archival_citation"])
                self.assertNotIn("local_preview_path", json.dumps(card))
                self.assertNotIn("TajnyRodokmen", json.dumps(card))
                self.assertIn("horní část stránky", card["crop_position_hint"])

                html_doc = render_review_card_html(card)
                self.assertIn("Otevřít originální snímek v archivu", html_doc)
                self.assertIn("Ověřte prosím čtení příjmení.", html_doc)
                self.assertNotIn("TajnyRodokmen", html_doc)

                md_doc = render_review_card_markdown(card)
                self.assertIn("Karta archivního zápisu k revizi", md_doc)
                self.assertIn("f. Sbírka matrik SMK", md_doc)
            finally:
                db.close()

            server, app = create_server(t / "rc.db", host="127.0.0.1", port=0)
            port = server.server_address[1]
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/review-card/{entry_uid}?format=html") as resp:
                    self.assertEqual(resp.status, 200)
                    body = resp.read().decode("utf-8")
                    self.assertIn(entry_uid, body)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/review-card/{entry_uid}?format=json") as resp:
                    j = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(j["entry_uid"], entry_uid)
            finally:
                server.shutdown()
                server.server_close()
                app.db.close()

    def test_benchmark_cer_wer_and_template(self) -> None:
        self.assertEqual(compute_cer("Josef Dvořák", "Josef Dvořák"), 0.0)
        self.assertAlmostEqual(compute_cer("abcd", "abce"), 0.25)
        self.assertAlmostEqual(compute_wer("Josef Dvořák z Dlouhomilova", "Josef Dvorak z Dlouhomilova"), 0.25)

        tpl = ROOT / "benchmarks" / "sample_template.json"
        self.assertTrue(tpl.exists())
        rep = evaluate_benchmark_dataset(tpl)
        self.assertEqual(rep["samples_count"], 2)
        self.assertEqual(rep["systems"][0]["system"], "llm-czarch-scribe")
        self.assertEqual(rep["systems"][0]["macro_cer"], 0.0)
        md = format_benchmark_markdown(rep)
        self.assertIn("Benchmark přepisu archiválií", md)
        self.assertIn("CER (%)", md)


if __name__ == "__main__":
    unittest.main()
