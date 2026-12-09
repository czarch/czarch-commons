# Přispívání do projektu `czarch`

Díky za zájem o **czarch**! Tento repozitář udržuje open-source nástroje, adaptéry, MCP server, webovou Korektovnu a formální specifikaci [`docs/SPECIFIKACE_RFC.md`](docs/SPECIFIKACE_RFC.md).

## Rychlé nastavení vývojového prostředí

```bash
git clone https://github.com/czarch/czarch-commons.git
cd czarch-commons
python -m venv .venv
python -m pip install -r requirements.txt
python -X utf8 -m unittest discover -s tests -v
```

## Nepřekročitelná pravidla pro PR a data

1. **Žádné binární skeny archivů v Gitu:** Do repozitáře ani budoucích datových balíků nikdy neukládejte `.jpg`, `.png`, `.tif` ani `.pdf` soubory stažené z archivních badatelen. Sdílíme výhradně texty, souřadnice `[x0, y0, x1, y1]` v intervalu `0..1`, rozměry a trvalé archivní odkazy (`czarch:...` + permalink).
2. **Ochrana soukromí živých osob (`Privacy Gate`):** Veřejná vrstva a exporty smí obsahovat pouze prameny po uplynutí zákonných lhůt (`N >= 100`, `O >= 75`, `Z >= 30`, sčítání lidu `<= 1921`) s online archivním či jiným veřejným archivním odkazem. Živé matriky, neověřené rodinné poznámky (`fam`, `mh`) a ručně uzamčené záznamy zůstávají lokálně.
3. **Nearchivní lokální knihy (`local`, `farni`, `soukrome`):** Zůstávají pouze v lokální SQLite cache pro potřeby bádání; nepatří do exportů pro státní archivy ani do veřejných datových balíků.
4. **Kód vs. data:**
   - Zdrojový kód nástroje je pod licencí **MIT** ([`LICENSE`](LICENSE)).
   - Ukázky a sdílené přepisové vrstvy (`czarch-commons`) jsou poskytovány pod licencí **CC0-1.0**.
5. **Korektní geografické názvosloví:** U sledovaných ukázkových obcí dodržujte historicky správný zápis **Dlouhomilov**, **Medelské**, **Benkov** a **České Petrovice**.

## Jak poslat přepisy přes Pull Request (`czarch/czarch-data` a upstream repozitáře)

* **Matriční přepisy (`matriky`)** posílejte přes `python -X utf8 czarch.py export-upstream --validate` přímo do **[`pe-pan/matriky-index`](https://github.com/pe-pan/matriky-index)** a **navigační body (`T0`)** do **[`ondrnovy/mapa-matrik`](https://github.com/ondrnovy/mapa-matrik)** (v `data_local/projects.json` nastavte `"excluded_data_repo_types": ["matriky"]` a sekci `"upstream_export"`).
* **Nematriční archiválie (`scitani`, `gruntovni`, `katastr`, `kroniky`, `ostatni`, licence `CC0-1.0`)** se ukládají v datovém repozitáři **[`github.com/czarch/czarch-data`](https://github.com/czarch/czarch-data)** výhradně podle archivního původu ve struktuře `<archiv>/<typ>/<lokace>/<svazek>__<hash>.jsonl` (bez jmen rodokmenů):

1. V lokálním `data_local/projects.json` nastavte své projekty a cestu `"data_repo"` ke klonu `czarch-data`.
2. Vygenerujte a zvalidujte archivní strom (`Privacy Gate`, anonymní zdrojové tokeny `src-<hash>`):
   ```bash
   python -X utf8 czarch.py export-data
   python -X utf8 czarch.py validate-contributions --dir ../czarch-data
   ```
3. V repozitáři `czarch-data` otevřete Pull Request s přidanými/aktualizovanými soubory svazků a `manifest.json` (CI kontroluje Privacy Gate, archiv/typ/lokaci, schémata i zákaz binárních skenů automaticky).

## Kam se hodí příspěvky
- Nové **adaptéry** v `czarch/adapters/` pro další genealogické, kronikářské a archivní projekty.
- Rozšíření **URI a alias resolveru** v `czarch/uri.py` pro další české, moravské, slezské či příhraniční archivní portály.
- Zlepšení **exportérů** (`ALTO-XML`, `PAGE-XML`, `IIIF`, `CSV`, `HTR`, **RO-Crate 1.1**) a integrace s **NRP Komunitou `czarch-commons`**.
- Připomínky ke specifikaci v [`docs/SPECIFIKACE_RFC.md`](docs/SPECIFIKACE_RFC.md) přes GitHub Issues / Discussions.
