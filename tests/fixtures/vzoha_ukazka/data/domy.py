# Ukázkový projekt ve formátu vzoha/dejiny-domu-skill pro testování a demonstraci
OBEC = dict(
    nazev="Medelské",
    jine_nazvy="Dreihöfen, Tři Dvory",
    obec="Dlouhomilov, okres Šumperk",
    farnost="Dlouhomilov",
    panstvi="Zábřeh",
    popis="Osada Medelské u Dlouhomilova (součást společné řady čp. 1–118).",
    lat=49.901,
    lon=16.995,
)

OBEC_UDALOSTI = [
    dict(rok="1921", text="Sčítání lidu v osadě Medelské (inv. č. 1863, fascikl 3).", st="doc", zdroj="ZAO Opava / SOkA Šumperk")
]

D = {
    "35": dict(
        cp="35",
        cast="Medelské",
        nazev="Usedlost čp. 35 v osadě Medelské",
        druh="usedlost",
        st="doc",
        popis="Usedlost v osadě Medelské (dříve zapisována jako čp. 3 5).",
        cisla=[("1921", "čp. 35")],
        udalosti=[
            dict(
                rok="1921",
                text="Sčítání lidu 1921: Byt 1 – Knírovi, Byt 2 – Leharovi.",
                st="doc",
                r=["medelske_scitani_1921_cp35_byt6"],
            ),
            dict(
                rok="1907",
                text="Sňatek v Dlouhomilově čp. 29 potvrzen ze stejné farnosti.",
                st="doc",
                r=["dlouhomilov_snatek_1907_svedectvi"],
            ),
        ],
        drzitele=[],
        obyvatele=[
            dict(
                n="Jan Lehar",
                y="* 1868",
                role="majitel bytu",
                f=["* 1868 Medelské"],
                st="doc",
                r=["medelske_scitani_1921_cp35_byt6"],
            )
        ],
    ),
    "12": dict(
        cp="12",
        cast="Holice",
        nazev="Kovárna čp. 12 (ukázka ARON)",
        druh="kovárna",
        st="doc",
        udalosti=[
            dict(
                rok="1890",
                text="Křest Jana Nováka v Holicích čp. 112 (farní matrika ARON).",
                st="doc",
                r=["holice_krest_jan_novak_1890"],
            )
        ],
        drzitele=[],
        obyvatele=[],
    ),
}
