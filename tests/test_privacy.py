"""Testy ochrany soukromí, archivních lhůt 100/75/30 let a pravopisu osad."""

from __future__ import annotations

import unittest

from czarch.privacy import evaluate_public_eligibility, sanitize_public_text
from czarch.util import normalize_settlement_name, parse_historical_date


class TestPrivacyAndLocalization(unittest.TestCase):
    def test_thresholds_2026(self) -> None:
        url = "https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6"
        # N: 100 let
        self.assertTrue(evaluate_public_eligibility("N", 1920, url=url, reference_year=2026).eligible)
        self.assertFalse(evaluate_public_eligibility("N", 1935, url=url, reference_year=2026).eligible)
        # O: 75 let (1947 v roce 2026 = 79 let -> veřejné)
        self.assertTrue(evaluate_public_eligibility("O", 1947, url=url, reference_year=2026).eligible)
        self.assertFalse(evaluate_public_eligibility("O", 1960, url=url, reference_year=2026).eligible)
        # Z: 30 let pro archiv, ale 75 let pro matriky-index
        z_recent = evaluate_public_eligibility("Z", 1980, url=url, reference_year=2026)
        self.assertTrue(z_recent.eligible)
        self.assertFalse(z_recent.matriky_index_eligible)
        z_old = evaluate_public_eligibility("Z", 1949, url=url, reference_year=2026)
        self.assertTrue(z_old.eligible)
        self.assertTrue(z_old.matriky_index_eligible)

    def test_live_office_and_private_sources_blocked(self) -> None:
        # Živá farní matrika Zábřeh 1920 bez URL
        dec = evaluate_public_eligibility(
            "N",
            1920,
            url="",
            archiv_text="MěÚ Zábřeh / ŘKF Zábřeh",
            svazek_text="Farní matrika Zábřeh, N Zábřeh 1920",
            reference_year=2026,
        )
        self.assertFalse(dec.eligible)
        self.assertEqual(dec.reason, "ziva_matrika_bez_digitalizace")

        # Soukromé zdroje a neověřené stavy fam/mh
        self.assertFalse(evaluate_public_eligibility("N", 1880, url="https://aron.vychodoceskearchivy.cz/apu/123", soukrome=True).eligible)
        self.assertFalse(evaluate_public_eligibility("N", 1880, url="https://aron.vychodoceskearchivy.cz/apu/123", source_status="fam").eligible)
        self.assertFalse(evaluate_public_eligibility("N", 1880, url="https://aron.vychodoceskearchivy.cz/apu/123", source_status="mh").eligible)

    def test_settlement_spelling_medelske(self) -> None:
        self.assertEqual(normalize_settlement_name("Medelske"), "Medelské")
        self.assertEqual(normalize_settlement_name("Nedelské"), "Medelské")
        self.assertEqual(normalize_settlement_name("Nedelske"), "Medelské")
        self.assertEqual(normalize_settlement_name("Dlouhomilov"), "Dlouhomilov")
        self.assertEqual(normalize_settlement_name("Benkov"), "Benkov")

    def test_historical_date_parsing(self) -> None:
        self.assertEqual(parse_historical_date("7. 4. 1947"), ("1947-04-07", 1947))
        self.assertEqual(parse_historical_date("15. července 1907"), ("1907-07-15", 1907))
        self.assertEqual(parse_historical_date("1879 3. / 4. Juni"), ("1879-06-03", 1879))
        self.assertEqual(parse_historical_date("9. XII. 1857"), ("1857-12-09", 1857))

    def test_sanitize_public_text_preserves_https_and_strips_local_paths(self) -> None:
        raw = "Odkaz https://digi.archives.cz/da/permalink/123 a soubor C:\\tajne\\x.jpg nebo [popis](file:///E:/tajne/y.jpg)"
        cleaned = sanitize_public_text(raw)
        self.assertIn("https://digi.archives.cz/da/permalink/123", cleaned)
        self.assertIn("popis", cleaned)
        self.assertNotIn("C:\\tajne", cleaned)
        self.assertNotIn("file:///", cleaned)


if __name__ == "__main__":
    unittest.main()
