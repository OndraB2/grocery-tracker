import json
import os
import re
from datetime import date, datetime
import gspread
from openai import OpenAI
from pypdf import PdfReader
from dotenv import load_dotenv

# Načte proměnné ze souboru .env
load_dotenv()

# Bezpečné načtení API klíče
api_key = os.getenv("OPENAI_API_KEY")

if not api_key:
    print("Chyba: API klíč nebyl nalezen. Zkontroluj soubor .env!")
    exit()

client = OpenAI(api_key=api_key)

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

HLAVICKA = ["Datum", "Název", "Kategorie", "Množství", "Jednotka", "Cena (Kč)", "Trend"]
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

def zapis_do_sheets(polozky, datum_nakupu):
    """Zapíše položky jako nové řádky do Google Sheets tabulky 'Grocery_tracker'."""
    print("Připojuji se ke Google Sheets...")
    gc = gspread.service_account(filename="credentials.json")
    worksheet = gc.open("Grocery_tracker").sheet1

    # Historii načteme PŘED zápisem, aby se nový nákup neporovnával sám se sebou
    hodnoty = worksheet.get_all_values(value_render_option="UNFORMATTED_VALUE")

    if not hodnoty:
        # Prázdná tabulka dostane nejdřív hlavičku
        worksheet.append_row(HLAVICKA)
    elif "Trend" not in hodnoty[0]:
        # Starší tabulka bez sloupce Trend – doplníme hlavičku do 7. sloupce
        worksheet.update_cell(1, 7, "Trend")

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
    "Ovoce a zelenina": "",
    "Pečivo": "chléb, rohlíky, sladké pečivo",
    "Mléčné a chlazené": "sýry, jogurty, máslo, šunka",
    "Maso a ryby": "čerstvé",
    "Trvanlivé potraviny": "těstoviny, rýže, konzervy, mouka, olej, koření",
    "Sladkosti a slané snacky": "brambůrky, čokolády",
    "Nápoje (nealko)": "vody, džusy, káva, čaj",
    "Alkohol": "",
    "Drogerie a domácnost": "toaletní papír, prací prášek",
    "Ostatní / Zvířata": "krmivo, tašky, spropitné kurýrovi",
}

def sjednot_kategorii(kategorie):
    """AI občas vrátí kategorii i s příklady – ořízneme ji na přesný název ze seznamu."""
    for nazev in KATEGORIE:
        if kategorie.strip().startswith(nazev):
            return nazev
    return "Ostatní / Zvířata"

def kategorizuj_nakup(text_faktury):
    """Pošle text faktury do OpenAI a vrátí strukturovaný JSON."""
    seznam_kategorii = "\n".join(
        f"    - {nazev} – {priklady}" if priklady else f"    - {nazev}"
        for nazev, priklady in KATEGORIE.items()
    )
    system_prompt = f"""
    Jsi finanční asistent. Tvým úkolem je analyzovat text z faktury z online supermarketu (Rohlík.cz).
    Vytáhni všechny zakoupené položky, jejich množství a celkovou cenu za danou položku (v Kč).
    Zahrň i poplatky ze sekce "Doprava a platba" (papírové tašky, doprava, spropitné kurýrovi),
    ale jen pokud jsou vyšší než 0 Kč.
    Každou položku zařaď do jedné z těchto kategorií (do 'kategorie' napiš jen název před pomlčkou):
{seznam_kategorii}

    Vrať výsledek STRIKTNĚ jako JSON objekt, který obsahuje klíč 'polozky'.
    Hodnotou bude pole objektů s klíči: 'nazev', 'radek_mnozstvi', 'cena_celkem' (jako číslo), 'kategorie'.
    'nazev' je PŘESNÁ kopie názvu produktu z faktury – nic nezkracuj ani neupravuj
    (u názvů přes více řádků spoj řádky jednou mezerou).
    'radek_mnozstvi' je PŘESNÁ kopie řádku se znakem '×' pod názvem položky, např. "2× 44,90 Kč"
    nebo "0.520 kg × 39,90 Kč/kg". Nic v něm neupravuj ani nepřepočítávej.
    Poplatky takový řádek nemají, u nich dej 'radek_mnozstvi' prázdný řetězec.
    """

    print("Odesílám data do OpenAI (gpt-4o-mini)...")

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={ "type": "json_object" }, # Vynutí, aby AI vrátila čistý JSON
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Zde je text faktury k analýze:\n\n{text_faktury}"}
        ],
        temperature=0.1 # Nízká teplota, abychom omezili halucinace
    )

    vysledek = json.loads(response.choices[0].message.content)

    # Množství a jednotku počítáme sami z opsaného řádku – spolehlivější než nechat to na AI
    for polozka in vysledek.get("polozky", []):
        radek = polozka.pop("radek_mnozstvi", "") or ""
        mnozstvi, jednotka = rozparsuj_mnozstvi(radek)
        polozka["mnozstvi"] = mnozstvi
        polozka["jednotka"] = jednotka
        polozka["kategorie"] = sjednot_kategorii(polozka.get("kategorie", ""))

    return vysledek

if __name__ == "__main__":
    # Zde zadej název souboru s tvou staženou fakturou
    nazev_souboru = "faktura.pdf"

    print(f"Zpracovávám soubor: {nazev_souboru}")
    text = nacti_text_z_pdf(nazev_souboru)

    if text:
        vysledek_json = kategorizuj_nakup(text)

        # Hezké vypsání výsledku do konzole
        print("\n--- VÝSLEDEK KATEGORIZACE ---")
        print(json.dumps(vysledek_json, indent=4, ensure_ascii=False))

        zapis_do_sheets(vysledek_json.get("polozky", []), najdi_datum_nakupu(text))
