import json
import os
import re
from datetime import date, datetime, timedelta
import gspread
from openai import OpenAI
from pypdf import PdfReader
from dotenv import load_dotenv

# Načte proměnné ze souboru .env
load_dotenv()

# Jedno nastavení v .env určí poskytovatele i model, např.:
#   AI_MODEL=ollama/llama3.2:3b   (lokálně přes Ollamu)
#   AI_MODEL=openai/gpt-4o-mini   (OpenAI API, potřebuje OPENAI_API_KEY)
AI_MODEL = os.getenv("AI_MODEL", "ollama/llama3.2:3b")
poskytovatel, _, MODEL = AI_MODEL.partition("/")

if poskytovatel == "openai":
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        print("Chyba: pro OpenAI chybí OPENAI_API_KEY v souboru .env!")
        exit()
    client = OpenAI(api_key=api_key)
elif poskytovatel == "ollama":
    client = OpenAI(
        base_url="http://localhost:11434/v1",
        api_key="ollama", # Tady může být cokoliv, Ollama klíč neřeší
    )
else:
    print(f"Chyba: neznámý AI_MODEL '{AI_MODEL}'. Použij 'ollama/<model>' nebo 'openai/<model>'.")
    exit()

def nacti_text_z_pdf(cesta_k_souboru):
    """Otevře PDF a vytáhne z něj veškerý text."""
    try:
        reader = PdfReader(cesta_k_souboru)
        text = ""
        for page in reader.pages:
            text += page.extract_text() + "\n"
        return text
    except Exception as e:
        print(f"Chyba při čtení PDF: {e}")
        return None

def rozparsuj_mnozstvi(radek):
    """Z řádku typu '2× 44,90 Kč' nebo '0.520 kg × 39,90 Kč/kg' vrátí (množství, jednotka)."""
    vaha = re.match(r"\s*([\d.,]+)\s*(kg|g|l|ml)\s*×", radek)
    if vaha:
        return float(vaha.group(1).replace(",", ".")), vaha.group(2)
    kusy = re.match(r"\s*(\d+)\s*×", radek)
    if kusy:
        return int(kusy.group(1)), "ks"
    # Bez řádku s '×' (např. tašky, spropitné) bereme jako 1 kus
    return 1, "ks"

def najdi_datum_nakupu(text_faktury):
    """Najde datum doručení ('Doručit do: 30.08.2026 19:00'), jinak vrátí dnešek."""
    nalez = re.search(r"Doručit do:\s*(\d{2}\.\d{2}\.\d{4})", text_faktury)
    if nalez:
        return datetime.strptime(nalez.group(1), "%d.%m.%Y").date().isoformat()
    return date.today().isoformat()

HLAVICKA = ["Datum", "Název", "Kategorie", "Množství", "Jednotka", "Cena (Kč)", "Trend", "Období"]
ZACATEK_OBDOBI = 15  # "měsíc" pro přehledy začíná 15. dne a končí 14. dne dalšího měsíce
HRANICE_ZMENY = 10  # v %, od kolika se hlásí zdražení / zlevnění

def normalizuj_nazev(nazev):
    """Sjednotí název pro porovnávání – malá písmena, jedna mezera mezi slovy."""
    return " ".join(str(nazev).lower().split())

def na_cislo(hodnota):
    """Převede buňku z tabulky na číslo (i když je to text s desetinnou čárkou)."""
    try:
        return float(str(hodnota).replace(",", ".").replace(" ", ""))
    except ValueError:
        return None

def nacti_historii(hodnoty):
    """Z dat listu (včetně hlavičky) udělá {(název, jednotka): [jednotkové ceny]}."""
    if not hodnoty:
        return {}
    hlavicka = hodnoty[0]
    try:
        i_nazev = hlavicka.index("Název")
        i_mnozstvi = hlavicka.index("Množství")
        i_jednotka = hlavicka.index("Jednotka")
        i_cena = hlavicka.index("Cena (Kč)")
    except ValueError:
        print("Upozornění: v hlavičce chybí některý sloupec, hlídač zdražování se přeskočí.")
        return {}

    historie = {}
    for radek in hodnoty[1:]:
        radek = list(radek) + [""] * (len(hlavicka) - len(radek))
        mnozstvi = na_cislo(radek[i_mnozstvi])
        cena = na_cislo(radek[i_cena])
        if not mnozstvi or cena is None:
            continue
        klic = (normalizuj_nazev(radek[i_nazev]), str(radek[i_jednotka]).strip())
        historie.setdefault(klic, []).append(cena / mnozstvi)
    return historie

def spocitej_trend(cena, mnozstvi, jednotka, historie_cen):
    """Porovná jednotkovou cenu s historickým průměrem a vrátí text do sloupce Trend."""
    if not historie_cen or not mnozstvi or cena is None:
        return ""
    aktualni = cena / mnozstvi
    prumer = sum(historie_cen) / len(historie_cen)
    if prumer <= 0:
        return ""
    zmena = (aktualni - prumer) / prumer * 100
    if zmena > HRANICE_ZMENY:
        drive = f"{prumer:.2f}".replace(".", ",")
        return f"⚠️ ZDRAŽENO o {round(zmena)} % (dříve: {drive} Kč / {jednotka})"
    if zmena < -HRANICE_ZMENY:
        return f"📉 ZLEVNĚNO o {round(-zmena)} %"
    return ""

def otevri_tabulku():
    """Otevře list v Google Sheets a načte všechna dosavadní data (včetně hlavičky)."""
    print("Připojuji se ke Google Sheets...")
    gc = gspread.service_account(filename="credentials.json")
    worksheet = gc.open("Grocery_tracker").sheet1
    return worksheet, worksheet.get_all_values(value_render_option="UNFORMATTED_VALUE")

def nacti_znama_kategorie(hodnoty):
    """Z dat listu udělá {název: kategorie}. Při víc výskytech vyhrává nejnovější řádek,
    takže ručně opravená kategorie v tabulce se použije i pro další nákupy."""
    if not hodnoty or "Název" not in hodnoty[0] or "Kategorie" not in hodnoty[0]:
        return {}
    i_nazev = hodnoty[0].index("Název")
    i_kategorie = hodnoty[0].index("Kategorie")
    znama = {}
    for radek in hodnoty[1:]:
        if len(radek) > max(i_nazev, i_kategorie) and radek[i_kategorie] in KATEGORIE:
            znama[normalizuj_nazev(radek[i_nazev])] = radek[i_kategorie]
    return znama

def na_datum(hodnota):
    """Buňka z tabulky -> date. Sheets vrací datum jako číslo dne od 30. 12. 1899."""
    if isinstance(hodnota, (int, float)):
        return date(1899, 12, 30) + timedelta(days=int(hodnota))
    for format_data in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(str(hodnota).strip(), format_data).date()
        except ValueError:
            pass
    return None

def obdobi_pro(datum):
    """Období 15. – 14. dalšího měsíce, např. '2026-09-15 – 2026-10-14'.
    Formát ROK-MĚSÍC-DEN se v přehledu správně seřadí podle abecedy."""
    if datum is None:
        return ""
    rok, mesic = datum.year, datum.month
    if datum.day < ZACATEK_OBDOBI:
        rok, mesic = (rok - 1, 12) if mesic == 1 else (rok, mesic - 1)
    zacatek = date(rok, mesic, ZACATEK_OBDOBI)
    dalsi = date(rok + 1, 1, ZACATEK_OBDOBI) if mesic == 12 else date(rok, mesic + 1, ZACATEK_OBDOBI)
    return f"{zacatek.isoformat()} – {(dalsi - timedelta(days=1)).isoformat()}"

def doplnit_sloupce(worksheet, hodnoty):
    """Starší tabulka bez nových sloupců (Trend, Období) – doplní hlavičku
    a u Období dopočítá hodnoty i pro dosavadní řádky."""
    hlavicka = hodnoty[0]
    for i, nazev in enumerate(HLAVICKA):
        if nazev in hlavicka:
            continue
        worksheet.update_cell(1, i + 1, nazev)
        if nazev == "Období" and len(hodnoty) > 1:
            i_datum = hlavicka.index("Datum")
            obdobi = [[obdobi_pro(na_datum(radek[i_datum]))] for radek in hodnoty[1:]]
            sloupec = gspread.utils.rowcol_to_a1(2, i + 1)
            worksheet.update(values=obdobi, range_name=sloupec)
            print(f"Doplněn sloupec Období pro {len(obdobi)} dosavadních řádků")

def zapis_do_sheets(worksheet, hodnoty, polozky, datum_nakupu):
    """Zapíše položky jako nové řádky. 'hodnoty' jsou data listu načtená PŘED zápisem,
    aby se nový nákup neporovnával sám se sebou."""
    if not hodnoty:
        # Prázdná tabulka dostane nejdřív hlavičku
        worksheet.append_row(HLAVICKA)
    else:
        doplnit_sloupce(worksheet, hodnoty)

    historie = nacti_historii(hodnoty)

    radky = []
    for polozka in polozky:
        mnozstvi = polozka.get("mnozstvi", "")
        jednotka = polozka.get("jednotka", "")
        cena = polozka.get("cena_celkem", "")
        klic = (normalizuj_nazev(polozka.get("nazev", "")), jednotka)
        radky.append([
            datum_nakupu,
            polozka.get("nazev", ""),
            polozka.get("kategorie", ""),
            mnozstvi,
            jednotka,
            cena,
            spocitej_trend(na_cislo(cena), na_cislo(mnozstvi), jednotka, historie.get(klic)),
            obdobi_pro(na_datum(datum_nakupu)),
        ])

    zmeny = [radek for radek in radky if radek[6]]
    print(f"Hlídač zdražování: {len(zmeny)} položek se změnou ceny o více než {HRANICE_ZMENY} %")
    for radek in zmeny:
        print(f"  {radek[1]}: {radek[6]}")

    print(f"Zapisuji {len(radky)} řádků do tabulky...")
    # Všechny řádky najednou – jeden požadavek místo desítek (Google API má limity)
    worksheet.append_rows(radky, value_input_option="USER_ENTERED")
    print("Hotovo! Zkontroluj si svůj Google Sheet.")

# Název kategorie -> příklady, které pomůžou AI se zařazením
KATEGORIE = {
    "Ovoce a zelenina": "čerstvé ovoce, zelenina, brambory, bylinky",
    "Pečivo": "chléb, rohlíky, toustový chléb, sladké pečivo",
    "Mléčné a chlazené": "sýry, jogurty, tvaroh, máslo, mléko, šunka",
    "Maso a ryby": "čerstvé maso, kuře, mleté maso, vnitřnosti, ryby, uzeniny, slanina, prosciutto, salámy",
    "Trvanlivé potraviny": "těstoviny, rýže, luštěniny, konzervy, mouka, olej, koření, semínka, ořechy",
    "Sladkosti a slané snacky": "brambůrky, čokolády, sušenky",
    "Nápoje (nealko)": "vody, džusy, káva, čaj",
    "Alkohol": "pivo, víno, lihoviny",
    "Drogerie a domácnost": "toaletní papír, prací prášek",
    "Ostatní / Zvířata": "krmivo, tašky, spropitné kurýrovi",
}
KATEGORIE_POPLATKU = "Ostatní / Zvířata"

RADEK_MNOZSTVI = re.compile(r"^[\d.,]+\s*(?:kg|g|l|ml)?\s*×")
RADEK_CENY = re.compile(r"^-?[\d\s\u00a0]+,\d{2}\s*Kč$")

def na_korunu(text):
    """'2 256,17 Kč' -> 2256.17"""
    return float(re.sub(r"[^\d,-]", "", text).replace(",", "."))

def vytahni_polozky(text_faktury):
    """Z textu Rohlík faktury vytáhne položky bez AI – formát je pravidelný:
    název (klidně přes víc řádků), řádek s '×', řádek s cenou. Jedna položka může mít
    víc vážení (např. dvě balení kuřecích řízků) – každé je samostatný řádek."""
    zacatek = text_faktury.index("Doručené položky") + len("Doručené položky")
    konec = text_faktury.index("Doprava a platba")
    radky = [r.strip() for r in text_faktury[zacatek:konec].splitlines()]
    radky = [r for r in radky if r and not r.startswith("*")]

    polozky, nazev_radky, nazev = [], [], ""
    i = 0
    while i < len(radky):
        if RADEK_MNOZSTVI.match(radky[i]) and i + 1 < len(radky) and RADEK_CENY.match(radky[i + 1]):
            if nazev_radky:
                nazev = " ".join(nazev_radky)
                nazev_radky = []
            mnozstvi, jednotka = rozparsuj_mnozstvi(radky[i])
            polozky.append({
                "nazev": nazev,
                "mnozstvi": mnozstvi,
                "jednotka": jednotka,
                "cena_celkem": na_korunu(radky[i + 1]),
            })
            i += 2
        else:
            nazev_radky.append(radky[i])
            i += 1

    # Poplatky (tašky, doprava, spropitné) – jen ty nenulové, slevy nezapisujeme
    poplatky = text_faktury[konec + len("Doprava a platba"):text_faktury.index("Cena celkem")]
    radky = [r.strip() for r in poplatky.splitlines() if r.strip()]
    for nazev, cena in zip(radky[::2], radky[1::2]):
        if RADEK_CENY.match(cena) and na_korunu(cena) > 0 and not nazev.startswith("Sleva"):
            polozky.append({
                "nazev": nazev,
                "mnozstvi": 1,
                "jednotka": "ks",
                "cena_celkem": na_korunu(cena),
                "kategorie": KATEGORIE_POPLATKU,
            })
    return polozky

def zkontroluj_soucet(polozky, text_faktury):
    """Porovná součet položek s 'Cena celkem' na faktuře – odhalí, kdyby se něco nenačetlo."""
    nalez = re.search(r"Cena celkem\s*(-?[\d\s\u00a0]+,\d{2})\s*Kč", text_faktury)
    if not nalez:
        return
    na_fakture = na_korunu(nalez.group(1))
    soucet = round(sum(p["cena_celkem"] for p in polozky), 2)
    if abs(soucet - na_fakture) > 0.01:
        print(f"⚠️ Pozor: součet položek {soucet} Kč nesedí s fakturou ({na_fakture} Kč)!")
    else:
        print(f"Kontrola součtu OK: {soucet} Kč")

PREHLEDY = {
    "Podle nákupu": "Datum",   # sloupec pro každý den nákupu
    "Podle měsíce": "Období",  # sloupec pro každé období 15. – 14.
}

def aktualizuj_prehledy(worksheet):
    """Vytvoří (nebo obnoví) listy s kontingenčními tabulkami Kategorie × Cena.
    Tabulky jsou nativní kontingenční tabulky Google Sheets – přepočítávají se samy."""
    sh = worksheet.spreadsheet
    requests = []
    for nazev, sloupec in PREHLEDY.items():
        try:
            list_prehledu = sh.worksheet(nazev)
        except gspread.WorksheetNotFound:
            list_prehledu = sh.add_worksheet(nazev, rows=50, cols=30)


        requests.append({"updateCells": {
            "start": {"sheetId": list_prehledu.id, "rowIndex": 0, "columnIndex": 0},
            "fields": "pivotTable",
            "rows": [{"values": [{"pivotTable": {
                "source": {"sheetId": worksheet.id, "startRowIndex": 0,
                           "startColumnIndex": 0, "endColumnIndex": len(HLAVICKA)},
                "rows": [{"sourceColumnOffset": HLAVICKA.index("Kategorie"), "showTotals": True, "sortOrder": "ASCENDING"}],
                "columns": [{"sourceColumnOffset": HLAVICKA.index(sloupec), "showTotals": True, "sortOrder": "ASCENDING"}],
                "values": [{"sourceColumnOffset": HLAVICKA.index("Cena (Kč)"), "summarizeFunction": "SUM"}],
                # Jen známé kategorie – jinak by se objevil prázdný řádek za prázdné buňky pod daty
                "filterSpecs": [{"columnOffsetIndex": HLAVICKA.index("Kategorie"),
                                 "filterCriteria": {"visibleValues": list(KATEGORIE)}}],
            }}]}],
        }})
    sh.batch_update({"requests": requests})
    print(f"Přehledy aktualizovány: {', '.join(PREHLEDY)}")

# Každý druhý nákup (den) dostane podbarvení, ať jde vidět, kde jeden končí a další začíná
PRAVIDLO_NAKUPU = "=ISODD(COUNTUNIQUE($A$2:$A2))"

def nastav_vzhled(worksheet):
    """Přidá do listu s daty podmíněné formátování střídající barvu po nákupech (jen jednou)."""
    sh = worksheet.spreadsheet
    metadata = sh.fetch_sheet_metadata({"fields": "sheets(properties(sheetId),conditionalFormats)"})
    for list_dat in metadata["sheets"]:
        if list_dat["properties"]["sheetId"] != worksheet.id:
            continue
        for pravidlo in list_dat.get("conditionalFormats", []):
            hodnoty = pravidlo.get("booleanRule", {}).get("condition", {}).get("values", [])
            if any(h.get("userEnteredValue") == PRAVIDLO_NAKUPU for h in hodnoty):
                return  # už je nastaveno

    sh.batch_update({"requests": [{"addConditionalFormatRule": {"index": 0, "rule": {
        "ranges": [{"sheetId": worksheet.id, "startRowIndex": 1,
                    "startColumnIndex": 0, "endColumnIndex": len(HLAVICKA)}],
        "booleanRule": {
            "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": PRAVIDLO_NAKUPU}]},
            "format": {"backgroundColor": {"red": 0.89, "green": 0.93, "blue": 0.98}},
        },
    }}}]})
    print("Nastaveno střídavé podbarvení nákupů")

def kategorizuj_nazvy(nazvy):
    """Pošle AI jen seznam názvů produktů a vrátí {název: kategorie}."""
    if not nazvy:
        return {}
    seznam_kategorii = "\n".join(f"- {nazev} ({priklady})" for nazev, priklady in KATEGORIE.items())
    seznam_nazvu = "\n".join(f"{i}. {nazev}" for i, nazev in enumerate(nazvy, 1))
    system_prompt = f"""Jsi asistent, který třídí potraviny z českého supermarketu do kategorií.
Kategorie (v závorce jsou příklady):
{seznam_kategorii}

Pro každý očíslovaný produkt vrať jeho číslo ('id') a přesný název kategorie ('kategorie')."""

    # Schéma vynutí přesné názvy klíčů i kategorií – malé lokální modely si jinak vymýšlejí
    schema = {
        "type": "object",
        "properties": {
            "vysledky": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "kategorie": {"type": "string", "enum": list(KATEGORIE)},
                    },
                    "required": ["id", "kategorie"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["vysledky"],
        "additionalProperties": False,
    }

    print(f"Kategorizuji {len(nazvy)} produktů modelem {AI_MODEL}...")

    response = client.chat.completions.create(
        model=MODEL,
        response_format={"type": "json_schema", "json_schema": {"name": "kategorie", "schema": schema, "strict": True}},
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": seznam_nazvu},
        ],
        temperature=0.1 # Nízká teplota, abychom omezili halucinace
    )

    vysledky = json.loads(response.choices[0].message.content).get("vysledky", [])
    return {
        nazvy[v["id"] - 1]: v["kategorie"]
        for v in vysledky
        if isinstance(v.get("id"), int) and 1 <= v["id"] <= len(nazvy) and v.get("kategorie") in KATEGORIE
    }

def kategorizuj_nakup(text_faktury, znama_kategorie=None):
    """Vytáhne položky z faktury (Python) a zařadí je do kategorií. Produkty, které už
    jsou v tabulce, převezmou kategorii odtamtud – AI dostane jen ty nové."""
    znama_kategorie = znama_kategorie or {}
    polozky = vytahni_polozky(text_faktury)
    zkontroluj_soucet(polozky, text_faktury)

    for polozka in polozky:
        znama = znama_kategorie.get(normalizuj_nazev(polozka["nazev"]))
        if znama and "kategorie" not in polozka:
            polozka["kategorie"] = znama
    pocet_znamych = sum(1 for p in polozky if "kategorie" in p)
    print(f"Kategorie z tabulky: {pocet_znamych} položek, nových k zařazení: {len(polozky) - pocet_znamych}")

    # Každý název stačí poslat jednou (např. dvě vážení kuřecích řízků)
    nazvy = list(dict.fromkeys(p["nazev"] for p in polozky if "kategorie" not in p))
    kategorie = kategorizuj_nazvy(nazvy)
    for polozka in polozky:
        if "kategorie" not in polozka:
            # Co AI nezařadí, spadne do Ostatní – ať se položka neztratí
            polozka["kategorie"] = kategorie.get(polozka["nazev"], KATEGORIE_POPLATKU)

    return {"polozky": polozky}

if __name__ == "__main__":
    # Zde zadej název souboru s tvou staženou fakturou
    nazev_souboru = "faktura.pdf"

    print(f"Zpracovávám soubor: {nazev_souboru}")
    text = nacti_text_z_pdf(nazev_souboru)

    if text:
        worksheet, hodnoty = otevri_tabulku()
        vysledek_json = kategorizuj_nakup(text, nacti_znama_kategorie(hodnoty))

        # Hezké vypsání výsledku do konzole
        print("\n--- VÝSLEDEK KATEGORIZACE ---")
        print(json.dumps(vysledek_json, indent=4, ensure_ascii=False))

        zapis_do_sheets(worksheet, hodnoty, vysledek_json.get("polozky", []), najdi_datum_nakupu(text))
        nastav_vzhled(worksheet)
        aktualizuj_prehledy(worksheet)
