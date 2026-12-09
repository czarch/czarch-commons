"""Testy kanonických URI a alias resolveru napříč českými archivními portály."""

from __future__ import annotations

import unittest

from czarch.db import CzarchDB
from czarch.uri import (
    SDILENI_INDEX_ARCHIVE,
    SDILENI_MAPA_ARCHIVE,
    extract_signature_aliases,
    parse_portal_url,
)


class TestUriAndAliases(unittest.TestCase):
    def test_za_opava_four_url_variants(self) -> None:
        # 1) 32hex permalink (sčítání 1921 Dlouhomilov)
        r1 = parse_portal_url("https://digi.archives.cz/da/permalink?xid=D36C5F62DA6211E2AE1C0019D13F29DB")
        # 2) /da/permalink/32hex?actualDetailTab=...
        r2 = parse_portal_url("https://digi.archives.cz/da/permalink/D36C5F62DA6211E2AE1C0019D13F29DB?actualDetailTab=attachmentsImg")
        # 3) showZoomifySeparate s myEntityUuid a imageNumberSeparate
        r3 = parse_portal_url("https://digi.archives.cz/da/showZoomifySeparate?imageNumberSeparate=160&myEntityUuid=d36c5f62-da62-11e2-ae1c-0019d13f29db&myImageUuid=abcd")
        # 4) Vademecum dvojtečkové ID (Zá II 10)
        r4 = parse_portal_url("https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6")

        self.assertIsNotNone(r1)
        self.assertEqual(r1.canonical_volume_uri, "czarch:za-opava:d36c5f62-da62-11e2-ae1c-0019d13f29db")
        self.assertEqual(r2.canonical_volume_uri, r1.canonical_volume_uri)
        self.assertEqual(r3.canonical_volume_uri, r1.canonical_volume_uri)
        self.assertEqual(r3.scan_index, 160)
        self.assertEqual(r4.canonical_volume_uri, "czarch:za-opava:29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6")

    def test_other_czech_portals(self) -> None:
        cases = [
            ("https://aron.vychodoceskearchivy.cz/apu/1a0b2337-1111-2222-3333-444455556666/dao/x/file/y", "czarch:soa-zamrsk:1a0b2337-1111-2222-3333-444455556666", None),
            ("https://www.portafontium.eu/register/soap-pn/nepomuk-33", "czarch:soa-plzen:nepomuk-33", None),
            ("https://www.portafontium.eu/register/soap-pj/blovice-24", "czarch:soa-plzen:blovice-24", None),
            ("https://ebadatelna.soapraha.cz/d/1234/5", "czarch:soa-praha:1234", 5),
            ("https://ebadatelna.soapraha.cz/pages/MatrikaPage/matrikaId/1234", "czarch:soa-praha:1234", None),
            ("https://ebadatelna.soapraha.cz/pages/ArchivaliePage/archivalieId/456", "czarch:soa-praha:a-456", None),
            ("https://digi.ceskearchivy.cz/123456/65", "czarch:soa-trebon:123456", 65),
            ("https://digi.soalitomerice.cz/da/permalink?xid=11223344-5566-7788-99aa-bbccddeeff00", "czarch:soa-litomerice:11223344-5566-7788-99aa-bbccddeeff00", None),
            ("https://www.mza.cz/actapublica/matrika/detail/7008", "czarch:mza-brno:7008", None),
            ("https://www.mza.cz/scitacioperaty/digisada/detail/10024/12", "czarch:mza-brno:10024", 12),
            ("https://www.mza.cz/aron/apu/d4a61780-da2e-4276-89f2-5d47d83230ba/dao/x/file/y", "czarch:mza-brno:d4a61780-da2e-4276-89f2-5d47d83230ba", None),
            ("https://katalog.ahmp.cz/pragapublica/permalink?xid=ABCDEF0123456789ABCDEF0123456789&scan=12", "czarch:ahmp:ABCDEF0123456789ABCDEF0123456789", 12),
            ("https://badatelna.ostrava.cz/vademecum/permalink?xid=B7FD1E94240911EBB794000C29D8B843", "czarch:amo-ostrava:b7fd1e94-2409-11eb-b794-000c29d8b843", None),
            ("https://zayt.org/collections/jewish-familiant-books-1811-1848-redux/28-1", "czarch:nacr:28-1", None),
        ]
        for url, expected_uri, expected_scan in cases:
            parsed = parse_portal_url(url)
            self.assertIsNotNone(parsed, url)
            self.assertEqual(parsed.canonical_volume_uri, expected_uri)
            self.assertEqual(parsed.scan_index, expected_scan)

    def test_signature_alias_merging_regardless_of_order(self) -> None:
        # Pořadí 1: nejprve citace bez URL (Dlouhomilov), pak záznam s permalinkem (Genealogie)
        db = CzarchDB(":memory:")
        try:
            u1 = db.resolve_or_register_volume(
                archiv_text="ZAO Opava, Sbírka matrik",
                svazek_text="farnost Dlouhomilov, sign. Zá II 10 (O 1930–1949)",
                signature="sign. Zá II 10",
            )
            u2 = db.resolve_or_register_volume(
                archiv_text="ZA v Opavě",
                svazek_text="O, Z Dlouhomilov 1930–1949, inv. č. 14834, sign. Zá II 10",
                url="https://digi.archives.cz/da/permalink/29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6",
                signature="sign. Zá II 10",
            )
            u3 = db.resolve_or_register_volume(
                archiv_text="ZAO Opava",
                svazek_text="Matrika zemřelých Dlouhomilov ZÁ II 10, str. 50",
            )
            self.assertEqual(u2, "czarch:za-opava:29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6")
            self.assertEqual(u3, u2)
            # Starý syntetický u1 musel být sloučen pod u2
            old_exists = db.conn.execute("SELECT 1 FROM volumes WHERE volume_uid = ?", (u1,)).fetchone()
            if u1 != u2:
                self.assertIsNone(old_exists)
            self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM volumes").fetchone()[0], 1)
        finally:
            db.close()

    def test_census_aliases_medelske_dlouhomilov(self) -> None:
        aliases = extract_signature_aliases(
            archiv_text="SOkA Šumperk",
            svazek_text="Sčítání lidu 1921",
            settlement="Medelské",
            year=1921,
            record_type="S",
        )
        self.assertIn("census:1921:dlouhomilov", aliases)

    def test_upstream_archive_maps_cover_all_supported_archives(self) -> None:
        self.assertEqual(SDILENI_MAPA_ARCHIVE["nacr"], "na")
        for code, expected in (
            ("soa-plzen", "portafontium"),
            ("soa-praha", "soapraha"),
            ("ahmp", "ahmp"),
            ("soa-zamrsk", "vca"),
            ("mza-brno", "mza"),
            ("za-opava", "zaopava"),
            ("soa-trebon", "soatrebon"),
            ("nacr", "nacr"),
            ("cuzk", "cuzk"),
        ):
            self.assertEqual(SDILENI_INDEX_ARCHIVE[code], expected)


if __name__ == "__main__":
    unittest.main()
