# **`czarch`** – sdílená vrstva přepisů českých archiválií

[![License: MIT](https://img.shields.io/badge/Code_License-MIT-yellow.svg)](LICENSE)
[![Data License: CC0-1.0](https://img.shields.io/badge/Data_License-CC0--1.0-lightgrey.svg)](https://creativecommons.org/publicdomain/zero/1.0/)
[![Python: 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](pyproject.toml)

Otevřený systém (**kód:** [github.com/czarch/czarch-commons](https://github.com/czarch/czarch-commons) · **otevřená data `CC0-1.0`:** [github.com/czarch/czarch-data](https://github.com/czarch/czarch-data)) sloužící jako **nadstavbová vrstva nad komunitními úložišti [`ondrnovy/mapa-matrik`](https://github.com/ondrnovy/mapa-matrik) (`CC0-1.0`) a [`pe-pan/matriky-index`](https://github.com/pe-pan/matriky-index) (`CC BY 4.0`)** pro kontrolu kvality, řešení rozporů v Korektovně, křížovou triangulaci pramenů a návrat ověřených výstupů českým archivům a komunitě AI genealogických agentů (bez vytváření souběžné sbírky matrik).

Propojuje výstupy vznikající při práci s komunitními AI skilly a obecními databázemi:
- **`sarsonj/rodokmen-skill`** (`rodokmen`, `genealog` — ZAO Opava, MZA Brno aj.),
- **`vzoha/dejiny-domu-skill`** (`dejiny-domu`),
- obecních a lokálně-historických projektů (např. **[`Dlouhomilov`](https://github.com/KarelBerka/Dlouhomilov)** vč. osad **Medelské** a **Benkov** na ZAO Opava či **České Petrovice** na ARON SOA Hradec Králové),

a převádí je do podoby sdílené vrstvy indexované podle **kanonického URI snímku (`czarch:...`)**, bez přenosu binárních obrázků a bez úniku dat o žijících lidech. Dlouhodobým cílem pro sdílení ověřených výstupů je otevřená publikační vrstva **NRP Komunita `czarch-commons`** v prostředí EOSC CZ / Národní repozitářové platformy (formát **RO-Crate 1.1**).

---

## Co systém řeší

1. **Úspora zátěže archivů a tokenů agentů (`T0` + hybridní MCP + písařské profily):**
   - Každý agent se před otevřením portálu dotáže lokální SQLite/FTS5 cache přes **MCP server (`stdio`)** nebo CLI `czarch.py`.
   - Ve výchozím **hybridním režimu** MCP server dovoluje živé čtení (`lookup_volume`, `lookup_scan`, `search_archive_memory`, `get_scribe_profile`) a živý zápis navigačních bodů `T0` (`submit_landmark`); hotové přepisy se načítají dávkově ze zdrojových projektů přes `czarch.py sync-all` (přímý MCP zápis čtení vyžaduje explicitní `--allow-reading-writes`).
   - Agent ihned získá `T0` orientační body svazku (odhad startovního snímku, prázdné ruby, prohledané rozsahy) a **písařský tahák knihy**.
2. **Zpřesněné měření kvality (`Q-Score`, `T0–T4`, důvod `T2`) & princip 4 očí:**
   - Páruje nezávislé přepisy téhož snímku z různých projektů, sleduje různorodost modelových rodin (`t2_reason`: `multi_source_diverse` vs. `multi_source_same_model`) a odhaluje skutečné rozpory.
   - Křížová triangulace povyšuje záznam na `T2` (`triangulated_majority`) pouze tehdy, když shodu jména a přesného data narození potvrdí **většina osob zápisu** (u větších sčítacích archů striktní většina).
   - **Webová Korektovna (`czarch.py serve`)** nabízí interaktivní lupu (zoom + pan + vysoký kontrast), filtrování fronty `T1–T4` (projekt, archiv, druh pramene, svazek, náhledy), filtrování rozporů podle zdroje (`matriky-index` / lokální projekty), rozdělení falešných sporů, ruční uzávěru soukromí, tlačítko `sync-all`, export ověřených řádků zpět do `precteno.tsv` (`/api/matriky-index-tsv`), export samostatných **karet k revizi (`export-review-card` / `📩 Karta k revizi`)** pro externí archivní konzultace `T4` a read-only export přehledu oprav pro zdrojové projekty (`export-fixes`).
   - **Strukturované archivní citace (`czarch/citations.py`) & benchmark (`czarch.py benchmark`):** každý svazek nese standardní českou archivní citaci se zkráceným názvem fondu před evidenčním číslem (`archive_branch`, `fund_abbr`, `inv_no`, `ref_no`, `box_no`, `book_signature`, `archival_citation`), a modul `czarch/benchmark.py` umožňuje měřit `CER` / `WER` chybovost nástrojů přepisu proti etalonům `T4` (`benchmarks/`).
3. **Návrat dat zpět archivům ve 4 standardech (`exports/`, bez nearchivních `local` edic):**
   - **ALTO-XML v4.2** a **PAGE-XML 2019-07-15** (s váhou jistoty `@WC` / `@conf` = `Q-Score`) pro indexování v **ARON** a **Vademecum (ZAO Opava)**.
   - **CSV rejstříky** (matriky i domy/sčítání) + exporty kompatibilní s **`ondrnovy/mapa-matrik`** a **`pe-pan/matriky-index`**.
   - **IIIF Presentation v3 `AnnotationPage` JSON-LD** + **prohlížečový Userscript** (`exports/userscript/czarch.user.js`).
   - **HTR Ground-Truth dataset** (Transkribus PAGE-XML & Kraken `manifest.jsonl`) pro dotrénování modelů čtení kurentu.

---

## Instalace a rychlý start

```bash
git clone https://github.com/czarch/czarch-commons.git
cd czarch-commons
python -m pip install -r requirements.txt
python -X utf8 -m unittest discover -s tests -v
```

Lokální seznam zdrojových projektů, cestu k lokálnímu klonu `czarch-data` (`data_repo`) a veřejné přezdívky přispěvatelů (např. `Moje-Genealogie` -> `rodokmen-ukazka`) ukládejte do gitignorovaného souboru `data_local/projects.json` podle vzoru [projects.example.json](projects.example.json).

```bash
# 1. Jednotná synchronizace všech projektů v data_local/projects.json + exporty + aktualizace czarch-data (<archiv>/<typ>/<lokace>/)
python -X utf8 czarch.py sync-all

# 1b. Rychlý export všech aktivních projektů do czarch-data (<archiv>/<typ>/<lokace>/) + Privacy Gate validace
python -X utf8 czarch.py export-data

# 2. Přehled statistik
python -X utf8 czarch.py stats

# 3. Spuštění webové Korektovny (http://127.0.0.1:8765)
python -X utf8 czarch.py serve --port 8765

# 4. Read-only přehled lidských oprav pro zdrojové projekty + karta jednoho zápisu k externí revizi (T4)
python -X utf8 czarch.py export-fixes --format markdown
python -X utf8 czarch.py export-review-card <entry_uid> --format html --question "Prosím o kontrolu příjmení."

# 4b. Vyhodnocení benchmarku přepisu (CER / WER)
python -X utf8 czarch.py benchmark benchmarks/sample_template.json --format markdown

# 4c. Obousměrná spolupráce s mapa-matrik a matriky-index (výchozí --by/--reader/--default-model z projects.json)
python -X utf8 czarch.py import-upstream --mapa-matrik ../mapa-matrik --matriky-index ../matriky-index --only-disputes
python -X utf8 czarch.py export-upstream --volumes "Hr II 12" --validate

# 5. Spolupráce v komunitě (stažení veřejného snapshotu z czarch-data / validace stromu / RO-Crate 1.1)
python -X utf8 czarch.py pull
python -X utf8 czarch.py validate-contributions --dir ../czarch-data
python -X utf8 czarch.py export-rocrate --out exports/rocrate --version 2026.12
python -X utf8 czarch.py validate-rocrate exports/rocrate
python -X utf8 czarch.py publish-nrp exports/rocrate --dry-run
```

## Průběžná komunitní automatizace a NRP (`RO-Crate 1.1`)

* **Datový repozitář komunity (`czarch-data`):** Průběžné nematriční přepisy (`scitani`, `gruntovni`, `katastr`, `kroniky`, `ostatni`), veřejné snapshoty (`czarch-public.db.gz`) i měsíční vydání jsou soustředěny v odděleném datovém repozitáři **https://github.com/czarch/czarch-data** (`CC0-1.0`). V souladu s domluvou „jedno místo pro čtení“ se matriční přepisy (`matriky`) v `projects.json` z `czarch-data` vyřazují (`"excluded_data_repo_types": ["matriky"]`) a směřují výhradně přes `export-upstream` do [`pe-pan/matriky-index`](https://github.com/pe-pan/matriky-index) (a navigační body `T0` do [`ondrnovy/mapa-matrik`](https://github.com/ondrnovy/mapa-matrik)).
* **Archivně orientovaná struktura (`<archiv>/<typ>/<lokace>/<svazek>__<hash>.jsonl`):** Příkaz `czarch.py export-data` vyexportuje pouze záznamy schválené bránou `Privacy Gate` bez vazby na konkrétní rodokmeny – nejprve podle zdrojového archivu (`za-opava/`, `mza-brno/`, `soa-plzen/`, `soa-zamrsk/`, `amo-ostrava/`, `cuzk/` aj.), dále podle typu pramene (`scitani`, `gruntovni`, `katastr`, `kroniky`, `ostatni`; případně `matriky` při `--exclude-types none`) a lokace (obce/katastru). Nezávislost přepisů pro výpočet konsenzu `T2` drží anonymní token `src-<hash>`. GitHub Action při každém PR automaticky hlídá zákaz binárních skenů a validuje celý strom.
* **Synchronizace zpět ke badatelům (`czarch.py pull`):** Veřejně přepočtený SQLite snapshot (`czarch-public.db.gz`) z GitHub Releases v `czarch/czarch-data` lze kdykoli bezpečně sloučit do lokální databáze příkazem `pull` (lokální soukromé záznamy a `privacy_overrides` zůstávají zachovány).
* **Archivace do EOSC CZ / NRP ([`.github/workflows/release-and-nrp.yml`](.github/workflows/release-and-nrp.yml)):** Pravidelná či ručně spuštěná workflow vytvoří snapshot + validovaný **RO-Crate 1.1** balíček (`ro-crate-metadata.json`, `ro-crate-preview.html`, `nrp-metadata.json`, `czarch-rocrate.zip`) a umí jej přes `publish-nrp` nahrát do komunity `czarch-commons` na `data.narodni-repozitar.cz` (s tokenem `NRP_API_TOKEN` v GitHub Secrets).

---

## Ukázky a dokumentace

- [`docs/SPECIFIKACE_RFC.md`](docs/SPECIFIKACE_RFC.md) – Formální technická specifikace (`RFC-001`) kanonických URI, měření kvality a ochrany soukromí.
- [`examples/`](examples/README.md) – Reálné anonymizované ukázky exportů (`ALTO-XML v4.2`, `PAGE-XML 2019`, `IIIF v3 AnnotationPage`) ze ZAO Opava a ARON SOA Hradec Králové pod licencí **CC0-1.0**.
- [`.agents/skills/czarch/SKILL.md`](.agents/skills/czarch/SKILL.md) – Instrukce a šablona skillu pro AI agenty + ukázkový patch [`vyrez_patch_ukazka.py`](.agents/skills/czarch/vyrez_patch_ukazka.py).

## Ochrana soukromí a licence

* Kód je publikován pod licencí **MIT** ([`LICENSE`](LICENSE)); sdílené přepisové vrstvy a ukázkové exporty jsou pod **CC0-1.0**.
* **Licenční stráž (`CC0-1.0` vs. `CC BY 4.0`):** Read-only import z `pe-pan/matriky-index` ukládá záznamy v lokální SQLite databázi a Korektovně pod licencí `CC-BY-4.0` s plnou atribucí. Do veřejných `CC0-1.0` exportů (`czarch-data`, `commons/`, `czarch-public.db.gz`, `RO-Crate 1.1`, `HTR Ground-Truth`) ani do zpětné smyčky `export-upstream` se tato data nikdy nepřelicencovávají ani nekopírují.
* Do `commons/` a `exports/` se **nikdy neukládají binární skeny** (`.jpg`, `.png`), privátní cesty na disku ani tištěné/nearchivní zdroje (`local`, `farni`, `soukrome`).
* Modul `czarch/privacy.py` automaticky drží mimo veřejnou vrstvu záznamy nesplňující lhůty (`N: 100`, `O: 75`, `Z: 30` / pro index `75`, `S <= 1921`), živé matriky bez digitalizovaného zdroje, neověřené rodinné poznámky (`fam`, `mh`) a ručně uzamknuté záznamy (`privacy_overrides`). Veřejné exporty používají anonymizované přezdívky z `projects.json`.
