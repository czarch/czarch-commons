# RFC-001: Otevřená sdílená vrstva přepisů českých archiválií (`czarch`)

**Verze:** 0.2.0-draft  
**Repozitář & publikační vrstva:** [`github.com/czarch/czarch-commons`](https://github.com/czarch/czarch-commons) · připravovaná **NRP Komunita `czarch-commons` (RO-Crate 1.1)**  
**Určeno pro:** autory a komunitu skillů `rodokmen-skill` (J. Šaršon), `dejiny-domu-skill` (V. Žoha), projekty `mapa-matrik` / `matriky-index`, tým PERO (FIT VUT), EOSC CZ / NRP a metodiky českých digitálních archivů.

---

## 1. Motivace: Proč nestačí pouze sdílet rodokmeny

Po nástupu AI agentů v roce 2026 čtou stovky badatelů nezávisle tytéž matriky a sčítací operáty:
1. Opakovaně skenují stejné knihy pro zjištění rozvržení obcí, roků a rejstříků.
2. Místo sdílení přečteného textu na úrovni **archivního snímku** vznikají izolované soukromé soubory `data/`, nebo lidé sdílejí až výsledné **rodinné stromy** (kde však brání soukromí, nejisté vazby předků a odlišné datové modely).

**`czarch`** navrhuje oddělit **paměť pramene (Scan-Centric Commons)** od **interpretace rodokmenu**: sdílí se výhradně co stojí na konkrétním snímku a kde v knize začínají oddíly – pod licencí **CC0-1.0**.

---

## 2. Kanonické URI pramene (`czarch:...`)

Každý svazek a snímek je adresován deterministickým identifikátorem nezávislým na tom, z jakého skillu záznam přišel:

* **Svazek:** `czarch:<archive_code>:<unit_id>`
  * `czarch:za-opava:d36c5f62-da62-11e2-ae1c-0019d13f29db` (Sčítání 1921 Dlouhomilov & Medelské, inv. č. 1863)
  * `czarch:za-opava:29e3f91ac933f2f4:262ea947:14854cd873e:-7eb6` (ZAO Opava Zá II 10, Vademecum ID)
  * `czarch:soa-zamrsk:1a0b2337-...` (ARON APU UUID)
  * `czarch:soa-plzen:nepomuk-33` (Porta fontium)
  * `czarch:soa-praha:123` / `a-456` (eBadatelna SOA Praha)
  * `czarch:soa-trebon:123456` (Digi SOA Třeboň)
  * `czarch:mza-brno:7008` (Acta Publica)
  * `czarch:ahmp:<XID>` (Pragapublica AHMP)
* **Snímek:** `<volume_uri>:sn:<scan_index>` (např. `...:sn:84`)

### Párování přes aliasy (`volume_aliases`) a strukturované archivní citace
Protože jeden projekt cituje svazek URL permalinkem (`29e3f91ac933f2f4:...`) a jiný textovou signaturou (`sign. Zá II 10`, `inv. č. 14834`), systém udržuje tabulku normalizovaných aliasů (`sig:za-opava:za-ii-10`, `inv:za-opava:14834`, `census:1921:dlouhomilov`), která při dodatečném příjmu URL automaticky sloučí dříve založené syntetické záznamy pod kanonické URI.

Podle doporučení sekce archivnictví FF UPOL rozkládá každý svazek v `volumes` a `czarch-data` svou identitu na strukturovaná pole (`archive_branch`, `fund_name`, `fund_abbr`, `nad_number`, `inv_no`, `ref_no`, `box_no`, `book_signature`), ze kterých `format_archival_citation()` skládá jednotnou českou citaci (`<Archiv>, <zkrácený fond>, inv. č., ref. č., kart./fasc., sign., sn.`), aniž by číslo `NAD` nahrazovalo název fondu.

### Sdílené karty k revizi (`T4`) a benchmark přepisu (`CER / WER`)
* **`czarch.py export-review-card <entry_uid>`** (a tlačítko *„📩 Karta k revizi“* v Korektovně `/api/review-card/<entry_uid>`) generuje samostatnou HTML/Markdown/JSON kartu jediného sporného zápisu bez binárních skenů (pouze citace, poloha výřezu, permalink do archivu a předvyplněný formulář odpovědi pro archivní etalon `T4`).
* **`czarch.py benchmark <dataset.json>`** vyhodnocuje znakovou (`CER`) a slovní (`WER`) chybovost nástrojů (PERO-OCR, Transkribus, multimodální LLM) proti etalonu `T4` (`benchmarks/`).

---

## 3. Stupně důvěryhodnosti (`T0–T4`) a metrika `Q-Score`

| Stupeň | Význam | Způsob vzniku | Využití |
|---|---|---|---|
| **`T0`** | **Navigační kostra** | Extrakce z `research_log.md`, `svazky.json`, `archival_sources.json`, `body.jsonl` nebo živě přes MCP `submit_landmark` | Okamžitý odhad startovního snímku, přeskočení prázdných rubů a neúspěšně prohledaných rozsahů |
| **`T1`** | **První čtení (Draft)** | Výstup jednoho AI agenta nebo dílčího zápisu | Uloženo s `Q-Score` (`0.10–0.90`); ostatním agentům slouží k nezávislé křížové kontrole |
| **`T2`** | **Konsenzus / Triangulace** | Shoda `>= 2` nezávislých projektů (`multi_source_diverse` při odlišných modelech, `multi_source_same_model` při shodě `>= 0.75` téhož modelu) **nebo** shoda jména + přesného data narození u většiny osob zápisu napříč `>= 2` různými prameny (`triangulated_majority`) | Spolehlivý podklad pro přímé převzetí i pro rejstříky |
| **`T3`** | **Ověřeno badatelem** | Potvrzení či oprava v Korektovně (vč. možnosti rozdělit falešný spor) nebo v Userscriptu | Primární reference a základ HTR Ground-Truth (`human_verified`) |
| **`T4`** | **Archivní standard (Gold)** | Expertní či archivní ověření | Referenční trénovací sada (`Q = 1.00`) |

### Detekce sporů („princip 4 očí“)
Pokud dvě nezávislá čtení téhož zápisu uvádějí rozdílné přesné datum události, rozdílné datum narození osoby, rozdílné rodiště nebo neshodné příjmení, systém **nesmí** záznam povýšit na `T2`, ale označí `has_dispute = 1` a předá obě varianty s výřezem do **Korektovny** (která umožňuje i rozdělení falešně spárovaných zápisů z jednoho snímku a vygenerování read-only přehledu oprav pro zdrojové projekty).

---

## 4. Zákonné lhůty, soukromí a práva ke skenům

1. **Zákaz distribuce binárních obrazů a nearchivních zdrojů:** `commons/` i `exports/` obsahují pouze textová metadata archivních pramenů (tištěné/lokální zdroje `local`, `farni`, `soukrome` jsou z exportů vyřazeny), souřadnice `[x0, y0, x1, y1]` v intervalu `0..1`, rozměry a trvalý odkaz do archivu. Interní názvy soukromých projektů lze mapovat na veřejné přezdívky (`projects.json`).
2. **Ochranné lhůty (`privacy.py` a `privacy_overrides`):**
   * Narození (`N`): **100 let** od zápisu
   * Sňatky (`O`): **75 let** od zápisu
   * Úmrtí (`Z`): **30 let** pro archivní/ALTO exporty (přísnějších **75 let** pro `matriky-index`)
   * Sčítání lidu (`S`): ročník **<= 1921**
   * Živé matriky bez online archivního URL, soukromé zdroje (`fam`, `mh`, `soukrome: true`) a ručně uzamknuté záznamy (`privacy_overrides`) zůstávají **výhradně lokálně** v gitignorované SQLite databázi.
3. **Licenční oddělení upstream zdrojů (`CC0-1.0` vs. `CC-BY-4.0`):**
   * Navigační body převzaté read-only z `ondrnovy/mapa-matrik` (`CC0-1.0`) a čtení z `pe-pan/matriky-index` (`CC-BY-4.0`) slouží lokální MCP cache a Korektovně rozporů (`import-upstream`) se zachováním polí `data_license` a `attribution`.
   * Licenční stráž v exportérech (`czarch-data`, `commons/`, `czarch-public.db.gz`, `RO-Crate 1.1`, `HTR Ground-Truth`) zajišťuje, že `CC-BY-4.0` záznamy ani zrcadlená upstream data nikdy neopustí lokální databázi pod `CC0-1.0` a nevytvářejí zpětnou smyčku při `export-upstream`.

### Hybridní režim MCP pro AI agenty
Ve výchozí konfiguraci zpřístupňuje MCP server agentům čtení (`lookup_volume`, `lookup_scan`, `search_archive_memory`, `get_scribe_profile`) a zápis navigační kostry (`submit_landmark`). Nové přepisy se ukládají do zdrojových projektů a hromadně synchronizují příkazem `czarch.py sync-all`, čímž se předchází kolizím a falešným shodám téhož projektu.

---

## 5. Formáty návratu dat archivům

1. **ALTO-XML v4.2 & PAGE-XML 2019-07-15:** každý `<String>` nese atribut jistoty `WC` a každý `<TextEquiv>` atribut `conf` odpovídající `Q-Score`. Lze přímo importovat do fulltextových indexů systémů **ARON**, **Vademecum** a **ProArc**.
2. **CSV rejstříky & Upstream balíčky:** generuje validované soubory připravené pro PR do `ondrnovy/mapa-matrik` a `pe-pan/matriky-index` (`export-upstream --validate`), export ověřených řádků z Korektovny (`/api/matriky-index-tsv` s zápisem `, ověřil <jméno> <datum>`) i čisté CSV rejstříky pro SOA Třeboň / `matriky.online`.
3. **IIIF Presentation v3 `AnnotationPage` JSON-LD + Userscript:** okamžitý překryv nad existujícími weby archivů bez čekání na zásah na straně archivu.
4. **HTR Ground-Truth (Kraken / Transkribus):** `manifest.jsonl` + `.gt.txt` + `PAGE-XML` pro trénování modelů čtení novověkého kurentu, latiny a češtiny.
