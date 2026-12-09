# Metodický benchmark nástrojů přepisu historických archiválií (`czarch`)

Tento adresář slouží k objektivnímu srovnání nástrojů pro automatický a AI-asistovaný přepis historických rukopisů (např. **PERO-OCR**, **Transkribus**, multimodální **LLM** bez kontextu a LLM s písařským profilem `czarch` + výřezem `--split`).

## Spolupráce se sekcí archivnictví FF UPOL (etalon `T4`)

1. **Bez binárních skenů:** do repozitáře `czarch-commons` se nikdy neukládají obrázky archiválií; každý vzorek odkazuje pouze na `canonical_scan_uri`, standardní `archival_citation` a veřejný `permalink` archivu.
2. **Referenční text (`T4` Gold):** odborný paleografický přepis dodaný či ověřený archivářem/historikem (např. v rámci cvičení k *Janua literarum veterum* nebo pro letní školu genealogie).
3. **Metriky:**
   - **CER (Character Error Rate):** znaková Levenshteinova chybovost vůči referenčnímu etalonu.
   - **WER (Word Error Rate):** slovní chybovost po normalizaci mezer.

## Spuštění vyhodnocení

```bash
python -X utf8 czarch.py benchmark benchmarks/sample_template.json --format markdown
```

Pro strojově čitelný JSON výstup:

```bash
python -X utf8 czarch.py benchmark benchmarks/sample_template.json --format json --out exports/benchmark_report.json
```
