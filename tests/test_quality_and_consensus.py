"""Testy hodnocení kvality Q-Score, detekce sporů, shody více agentů a triangulace."""

from __future__ import annotations

import json
import unittest

from czarch.db import CzarchDB
from czarch.quality import recompute_consensus, score_single_reading


class TestQualityAndConsensus(unittest.TestCase):
    def test_q_score_penalties_and_bonuses(self) -> None:
        q_clean, flags_clean = score_single_reading(
            orig_text="[Rok] 1907\n[Ženich] Josef Dvořák\n[Nevěsta] Amálie Motyková",
            cs_text="Sňatek v Dlouhomilově.",
            source_status="doc",
            has_crop_box=True,
            settlement="Dlouhomilov",
        )
        q_uncertain, flags_unc = score_single_reading(
            orig_text="[Ženich] Josef Dvorak (?) z […] 59 let",
            source_status="prob",
            has_crop_box=False,
            settlement="",
        )
        self.assertGreater(q_clean, 0.78)
        self.assertEqual(flags_clean, [])
        self.assertLess(q_uncertain, 0.35)
        self.assertIn("pravdepodobne_cteni", flags_unc)

    def test_agreement_promotes_to_t2_and_dispute_blocks(self) -> None:
        db = CzarchDB(":memory:")
        try:
            vol_uid = db.resolve_or_register_volume(
                archiv_text="ZA Opava",
                svazek_text="O, Z Dlouhomilov 1930–1949, sign. Zá II 10",
                url="https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6",
            )
            # 1) Snímek 175 – shoda dvou projektů s různými modely -> T2 (multi_source_diverse)
            suid_175 = db.upsert_scan(volume_uid=vol_uid, scan_index=175)
            for proj, mod_id, orig in (
                ("ProjektA", "gemini-2.5-pro", "[Úmrtí] 8. 9. 1938\n[Zemřelý] Josef Dvořák (* 3. 6. 1879)"),
                ("ProjektB", "claude-sonnet-4", "Dne 8. 9. 1938 zemřel Josef Dvořák (* 3. 6. 1879) na čp. 29."),
            ):
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": suid_175,
                        "scan_index": 175,
                        "source_project": proj,
                        "source_adapter": "test",
                        "source_record_key": f"umrti1938_{proj}",
                        "model_id": mod_id,
                        "record_type": "Z",
                        "event_date_iso": "1938-09-08",
                        "event_year": 1938,
                        "settlement": "Dlouhomilov",
                        "house_number": "29",
                        "orig_text": orig if proj == "ProjektA" else "",
                        "summary_text": orig,
                        "structured": {
                            "persons": [{"name": "Josef Dvořák", "birth_date": "1879-06-03", "birth_year": 1879}],
                            "dates": ["1938-09-08", "1879-06-03"],
                            "house_numbers": ["29"],
                        },
                        "q_score": 0.72 if proj == "ProjektA" else 0.59,
                    }
                )

            # 2) Snímek 84 – reálný spor data narození nevěsty (1915 vs 1919) -> has_dispute=1, zůstává T1
            suid_84 = db.upsert_scan(volume_uid=vol_uid, scan_index=84)
            db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": suid_84,
                    "scan_index": 84,
                    "source_project": "ProjektA",
                    "source_adapter": "test",
                    "source_record_key": "snatek1947_A",
                    "record_type": "O",
                    "event_date_iso": "1947-04-07",
                    "event_year": 1947,
                    "settlement": "Dlouhomilov",
                    "house_number": "29",
                    "orig_text": "[Nevěsta] Mária Katarína Zvonárová, nar. 15. května 1915 v Ružomberku",
                    "structured": {
                        "persons": [{"name": "Mária Katarína Zvonárová", "birth_date": "1915-05-15", "birth_place": "Ružomberok"}],
                        "house_numbers": ["29"],
                    },
                    "q_score": 0.75,
                }
            )
            db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": suid_84,
                    "scan_index": 84,
                    "source_project": "ProjektB",
                    "source_adapter": "test",
                    "source_record_key": "snatek1947_B",
                    "record_type": "O",
                    "event_date_iso": "1947-04-07",
                    "event_year": 1947,
                    "settlement": "Dlouhomilov",
                    "house_number": "29",
                    "summary_text": "Sňatek s Márií Katarínou Zvonárovou (* 21. 11. 1919 Dlhé Pole).",
                    "structured": {
                        "persons": [{"name": "Mária Katarína Zvonárová", "birth_date": "1919-11-21", "birth_place": "Dlhé Pole"}],
                        "house_numbers": ["29"],
                    },
                    "q_score": 0.59,
                }
            )

            stats = recompute_consensus(db)
            self.assertEqual(stats["entries"], 2)
            self.assertEqual(stats["disputes"], 1)

            c175 = db.conn.execute("SELECT * FROM consensus_entries WHERE scan_index = 175").fetchone()
            self.assertEqual(c175["final_tier"], "T2")
            self.assertEqual(c175["t2_reason"], "multi_source_diverse")
            self.assertEqual(c175["model_diversity"], 2)
            self.assertEqual(c175["has_dispute"], 0)
            self.assertGreater(c175["final_q_score"], 0.80)

            c84 = db.conn.execute("SELECT * FROM consensus_entries WHERE scan_index = 84").fetchone()
            self.assertEqual(c84["final_tier"], "T1")
            self.assertEqual(c84["has_dispute"], 1)
            details = json.loads(c84["dispute_details_json"])
            types = {d["type"] for d in details["disputes"]}
            self.assertIn("birth_date_mismatch", types)
            self.assertIn("birth_place_mismatch", types)

            # Ověření člověkem vyřeší spor a povýší na T3
            db.save_verification(
                entry_uid=c84["entry_uid"],
                target_tier="T3",
                reviewer="badatel",
                chosen_orig="[Nevěsta] Mária Katarína Zvonárová (* 15. 5. 1915 Ružomberok)",
            )
            recompute_consensus(db)
            c84_after = db.conn.execute("SELECT * FROM consensus_entries WHERE entry_uid = ?", (c84["entry_uid"],)).fetchone()
            self.assertEqual(c84_after["final_tier"], "T3")
            self.assertEqual(c84_after["t2_reason"], "human_verified")
            self.assertEqual(c84_after["has_dispute"], 0)
        finally:
            db.close()

    def test_same_model_t2_and_majority_triangulation(self) -> None:
        db = CzarchDB(":memory:")
        try:
            vol_uid = db.resolve_or_register_volume(
                archiv_text="ARON SOA HK",
                svazek_text="Sčítání 1921 České Petrovice",
                url="https://aron.vychodoceskearchivy.cz/apu/f60944b0-189c-4af2-a4c9-705055a84f4e",
            )
            # 1) Dva projekty se stejným modelem -> multi_source_same_model
            s10 = db.upsert_scan(volume_uid=vol_uid, scan_index=10)
            for proj in ("ProjX", "ProjY"):
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": s10,
                        "scan_index": 10,
                        "source_project": proj,
                        "source_adapter": "test",
                        "source_record_key": f"same_mod_{proj}",
                        "model_id": "gemini-2.5-pro",
                        "record_type": "S",
                        "event_date_iso": "1921-02-15",
                        "event_year": 1921,
                        "settlement": "České Petrovice",
                        "house_number": "1",
                        "orig_text": "1. Marie Umlaufová | 1876-09-12",
                        "structured": {"persons": [{"name": "Marie Umlaufová", "birth_date": "1876-09-12"}]},
                        "q_score": 0.72,
                    }
                )

            # 2) Arch s 5 osobami: jen 1 osoba shodná s jiným skenem -> musí zůstat T1 (menšina)
            s20 = db.upsert_scan(volume_uid=vol_uid, scan_index=20)
            db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": s20,
                    "scan_index": 20,
                    "source_project": "ProjX",
                    "source_adapter": "test",
                    "source_record_key": "census_minority",
                    "record_type": "S",
                    "event_date_iso": "1921-02-15",
                    "event_year": 1921,
                    "settlement": "České Petrovice",
                    "house_number": "5",
                    "orig_text": "Arch 5 osob",
                    "structured": {
                        "persons": [
                            {"name": "Jan Novák", "birth_date": "1880-01-01"},
                            {"name": "Anna Nováková", "birth_date": "1882-02-02"},
                            {"name": "Josef Novák", "birth_date": "1905-03-03"},
                            {"name": "Marie Nováková", "birth_date": "1907-04-04"},
                            {"name": "Pavel Čeledín", "birth_date": "1899-05-05"},
                        ]
                    },
                    "q_score": 0.72,
                }
            )

            # 3) Arch se 3 z 5 shodných osob -> povýší na T2 (triangulated_majority)
            s30 = db.upsert_scan(volume_uid=vol_uid, scan_index=30)
            db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": s30,
                    "scan_index": 30,
                    "source_project": "ProjX",
                    "source_adapter": "test",
                    "source_record_key": "census_majority",
                    "record_type": "S",
                    "event_date_iso": "1921-02-15",
                    "event_year": 1921,
                    "settlement": "České Petrovice",
                    "house_number": "6",
                    "orig_text": "Arch většinový",
                    "structured": {
                        "persons": [
                            {"name": "Karel Král", "birth_date": "1870-06-06"},
                            {"name": "Terezie Králová", "birth_date": "1874-07-07"},
                            {"name": "František Král", "birth_date": "1901-08-08"},
                            {"name": "Emil Dvořák", "birth_date": "1898-09-09"},
                            {"name": "Sofie Dvořáková", "birth_date": "1900-10-10"},
                        ]
                    },
                    "q_score": 0.72,
                }
            )
            # Druhý nezávislý pramen (1910) dokládá Jana Nováka (menšina pro s20) a 3× Královy (většina pro s30)
            vol_1910 = db.resolve_or_register_volume(
                archiv_text="ARON SOA HK",
                svazek_text="Sčítání 1910 České Petrovice",
                url="https://aron.vychodoceskearchivy.cz/apu/01a84c3a-5bb8-407e-965f-59ab75ff1a6e",
            )
            for idx, (nm, bd) in enumerate(
                [
                    ("Jan Novák", "1880-01-01"),
                    ("Karel Král", "1870-06-06"),
                    ("Terezie Králová", "1874-07-07"),
                    ("František Král", "1901-08-08"),
                ],
                start=1,
            ):
                sn_o = db.upsert_scan(volume_uid=vol_1910, scan_index=idx)
                db.upsert_reading(
                    {
                        "volume_uid": vol_1910,
                        "scan_uid": sn_o,
                        "scan_index": idx,
                        "source_project": "ProjZ",
                        "source_adapter": "test",
                        "source_record_key": f"ref_{idx}",
                        "record_type": "S",
                        "event_date_iso": "1910-12-31",
                        "event_year": 1910,
                        "settlement": "České Petrovice",
                        "orig_text": nm,
                        "structured": {
                            "persons": [
                                {"name": nm, "birth_date": bd},
                                {"name": f"Další {idx}", "birth_date": "1850-01-01"},
                                {"name": f"Soused {idx}", "birth_date": "1851-01-01"},
                            ]
                        },
                        "q_score": 0.70,
                    }
                )

            recompute_consensus(db)
            c10 = db.conn.execute("SELECT * FROM consensus_entries WHERE scan_index = 10").fetchone()
            self.assertEqual(c10["final_tier"], "T2")
            self.assertEqual(c10["t2_reason"], "multi_source_same_model")
            self.assertEqual(c10["final_q_score"], 0.80)

            c20 = db.conn.execute("SELECT * FROM consensus_entries WHERE scan_index = 20").fetchone()
            self.assertEqual(c20["final_tier"], "T1")  # Pouze 1 z 5 osob -> nesmí povýšit
            self.assertTrue(json.loads(c20["triangulation_links_json"]))

            c30 = db.conn.execute("SELECT * FROM consensus_entries WHERE scan_index = 30").fetchone()
            self.assertEqual(c30["final_tier"], "T2")  # 3 z 5 osob -> striktní většina povýší
            self.assertEqual(c30["t2_reason"], "triangulated_majority")
        finally:
            db.close()

    def test_manual_split_and_privacy_override(self) -> None:
        db = CzarchDB(":memory:")
        try:
            vol_uid = db.resolve_or_register_volume(
                archiv_text="ZA Opava",
                svazek_text="O, Z Dlouhomilov sign. Zá II 7",
                url="https://digi.archives.cz/da/permalink/dd4acd7737c68136:35b157ca:120f9b45c5a:-7333",
            )
            suid = db.upsert_scan(volume_uid=vol_uid, scan_index=40)
            r1 = db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": suid,
                    "scan_index": 40,
                    "source_project": "ProjA",
                    "source_adapter": "test",
                    "source_record_key": "sp_a",
                    "record_type": "O",
                    "event_date_iso": "1908-05-10",
                    "event_year": 1908,
                    "settlement": "Dlouhomilov",
                    "house_number": "12",
                    "orig_text": "Jan Kovář (* 1. 1. 1880)",
                    "structured": {"persons": [{"name": "Jan Kovář", "birth_date": "1880-01-01"}], "house_numbers": ["12"]},
                    "q_score": 0.70,
                }
            )
            r2 = db.upsert_reading(
                {
                    "volume_uid": vol_uid,
                    "scan_uid": suid,
                    "scan_index": 40,
                    "source_project": "ProjB",
                    "source_adapter": "test",
                    "source_record_key": "sp_b",
                    "record_type": "O",
                    "event_date_iso": "1908-05-10",
                    "event_year": 1908,
                    "settlement": "Dlouhomilov",
                    "house_number": "12",
                    "orig_text": "Jan Kovář (* 2. 2. 1882)",
                    "structured": {"persons": [{"name": "Jan Kovář", "birth_date": "1882-02-02"}], "house_numbers": ["12"]},
                    "q_score": 0.70,
                }
            )
            st1 = recompute_consensus(db)
            self.assertEqual(st1["disputes"], 1)

            db.set_reading_splits([r1, r2], note="Dva různé zápisy na jednom snímku")
            st2 = recompute_consensus(db)
            self.assertEqual(st2["disputes"], 0)
            self.assertEqual(st2["entries"], 2)

            ce = db.conn.execute("SELECT entry_uid, is_public_eligible FROM consensus_entries LIMIT 1").fetchone()
            self.assertEqual(ce["is_public_eligible"], 1)
            db.set_privacy_override(ce["entry_uid"], True, reason="rucni_test")
            recompute_consensus(db)
            ce2 = db.conn.execute("SELECT is_public_eligible, privacy_reason FROM consensus_entries WHERE entry_uid = ?", (ce["entry_uid"],)).fetchone()
            self.assertEqual(ce2["is_public_eligible"], 0)
            self.assertEqual(ce2["privacy_reason"], "rucni_test")
        finally:
            db.close()

    def test_same_scan_distinct_entries_do_not_false_merge_or_collide(self) -> None:
        """Více zápisů z téhož snímku (matriky-index bez čp. / matriční role / dvojí křest) se nesmí sloučit ani kolidovat v entry_uid."""
        db = CzarchDB(":memory:")
        try:
            vol_uid = db.resolve_or_register_volume(
                archiv_text="SOA Praha",
                svazek_text="Mšec 03",
                url="https://ebadatelna.soapraha.cz/d/8934/1",
            )
            suid = db.upsert_scan(volume_uid=vol_uid, scan_index=297)

            # 1) Dva různé sňatky téhož dne bez čp. od téhož čtenáře matriky-index se sdílenými stop-slovy a křestním jménem
            for idx, (groom, bride, obec) in enumerate(
                [
                    ("Thomas (Tomáš), poctivý mládenec, vlastní syn † Jana Nováka", "Anna, vlastní dcera Václava", "Velké Hořešovice"),
                    ("Thomas (Tomáš), poctivý mládenec, vlastní syn † Vavřince Žaluda", "Anna, vlastní dcera Jakuba", "Bdín"),
                ],
                start=1,
            ):
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": suid,
                        "scan_index": 297,
                        "source_project": "matriky-index:pe-pan",
                        "source_adapter": "matriky_index",
                        "source_record_key": f"soapraha/8934:{idx}:hash{idx}",
                        "record_type": "O",
                        "event_date_iso": "1722-07-21",
                        "event_year": 1722,
                        "settlement": obec,
                        "house_number": "",
                        "orig_text": f"ženich: {groom}; nevěsta: {bride}",
                        "structured": {"persons": [{"name": groom}, {"name": bride}], "house_numbers": []},
                        "q_score": 0.78,
                        "data_license": "CC-BY-4.0",
                    }
                )

            # 2) Dva různé zápisy s totožným neúplným datem (jen rok) a bez čp., kde žádná osoba nemá unikátní příjmení -> kolizní kotva
            for idx, child_desc in enumerate(("Antonín (chlapec)", "Václav (chlapec)"), start=1):
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": suid,
                        "scan_index": 297,
                        "source_project": "matriky-index:pe-pan",
                        "source_adapter": "matriky_index",
                        "source_record_key": f"soapraha/8934:z{idx}:hashz{idx}",
                        "record_type": "Z",
                        "event_date_iso": None,
                        "event_year": 1698,
                        "settlement": "Mšec",
                        "house_number": "",
                        "orig_text": f"zemřelý: {child_desc}",
                        "structured": {"persons": [{"name": child_desc}], "house_numbers": []},
                        "q_score": 0.65,
                        "data_license": "CC-BY-4.0",
                    }
                )

            # 3) Dva různé křty na témže snímku s odlišným datem a odlišným čp., sdílející jen křestní jména
            for idx, (dt, cp, child) in enumerate(
                [
                    ("1784-01-12", "88", "Anna Maria"),
                    ("1784-04-29", "84", "Anna Maria"),
                ],
                start=1,
            ):
                db.upsert_reading(
                    {
                        "volume_uid": vol_uid,
                        "scan_uid": suid,
                        "scan_index": 297,
                        "source_project": "Obec-Ceske-Petrovice",
                        "source_adapter": "ceske_petrovice",
                        "source_record_key": f"cp_bapt_{idx}",
                        "record_type": "N",
                        "event_date_iso": dt,
                        "event_year": 1784,
                        "settlement": "České Petrovice",
                        "house_number": cp,
                        "orig_text": f"Křest {child} čp. {cp}",
                        "structured": {"persons": [{"name": child}], "house_numbers": [cp]},
                        "q_score": 0.72,
                    }
                )

            stats = recompute_consensus(db)
            self.assertEqual(stats["entries"], 6)
            self.assertEqual(stats["disputes"], 0)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
