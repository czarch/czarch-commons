"""Ukázka zpětně kompatibilního rozšíření tools/vyrez.py (sarsonj/rodokmen-skill a vzoha/dejiny-domu-skill).

Přidáním těchto 5 řádků na konec funkce main() ve skriptu `tools/vyrez.py` bude každý nově pořízený výřez
automaticky obsahovat přesné normalizované souřadnice `page_box` na celé stránce master skenu
a rozměry zdrojové stránky `page_size` v souboru `data/zvyrazneni.json`, takže `czarch`
nemusí spouštět zpětnou obrazovou korelaci.
"""

import json
import os
import sys


def uloz_page_box_do_zvyrazneni(root: str, key: str, page_size: tuple[int, int], page_box: list[float]) -> None:
    """Zapíše souřadnice výřezu na celé stránce do data/zvyrazneni.json bez porušení stávajících polí."""
    zvyrazneni_path = os.path.join(root, "data", "zvyrazneni.json")
    data = {}
    if os.path.exists(zvyrazneni_path):
        with open(zvyrazneni_path, encoding="utf-8") as f:
            data = json.load(f)
    entry = data.setdefault(key, {"boxes": [[0.0, 0.0, 1.0, 1.0]], "status": "ok", "note": ""})
    entry["page_box"] = [round(float(v), 4) for v in page_box]
    entry["page_size"] = [int(page_size[0]), int(page_size[1])]
    tmp = zvyrazneni_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, zvyrazneni_path)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Ukázkový modul pro integraci do tools/vyrez.py – viz docstring.")
