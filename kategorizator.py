import email
import imaplib
import json
import os
import re
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from datetime import date, datetime, timedelta
import gspread
from openai import OpenAI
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

STITEK_ZPRACOVANO = "ROHLIK_PROCESSED"  # sem se přesunou zpracované e-maily

def pripoj_schranku():
    """Přihlásí se do e-mailové schránky přes IMAP (údaje z .env) a otevře INBOX."""
    udaje = {nazev: os.getenv(nazev) for nazev in ("EMAIL_USER", "EMAIL_PASS", "IMAP_SERVER")}
    chybi = [nazev for nazev, hodnota in udaje.items() if not hodnota]
    if chybi:
        print(f"Chyba: v souboru .env chybí {', '.join(chybi)}!")
        exit()
    print(f"Připojuji se ke schránce {udaje['EMAIL_USER']}...")
    schranka = imaplib.IMAP4_SSL(udaje["IMAP_SERVER"])
    schranka.login(udaje["EMAIL_USER"], udaje["EMAIL_PASS"])
    schranka.select("INBOX")
    return schranka

class _HtmlNaText(HTMLParser):
    """Jednoduchý převod HTML na text – blokové tagy dělají nové řádky, skripty a styly pryč."""
    BLOKOVE = {"br", "p", "div", "tr", "td", "th", "li", "table", "h1", "h2", "h3"}

    def __init__(self):
        super().__init__()
        self.casti, self._preskocit = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._preskocit += 1
        elif tag in self.BLOKOVE:
            self.casti.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._preskocit -= 1
        elif tag in self.BLOKOVE:
            self.casti.append("\n")

    def handle_data(self, data):
        if not self._preskocit:
            self.casti.append(data)

def text_emailu(msg):
    """Vrátí čistý text e-mailu – přednostně text/plain, jinak HTML zbavené tagů."""
    casti = {}
    for cast in msg.walk():
        typ = cast.get_content_type()
        if typ in ("text/plain", "text/html") and typ not in casti and not cast.get_filename():
            obsah = cast.get_payload(decode=True) or b""
            casti[typ] = obsah.decode(cast.get_content_charset() or "utf-8", errors="replace")
    if "text/plain" in casti:
        return casti["text/plain"]
    if "text/html" in casti:
        prevod = _HtmlNaText()
        prevod.feed(casti["text/html"])
        return "".join(prevod.casti)
    return ""

def predmet_emailu(msg):
    return str(make_header(decode_header(msg.get("Subject", ""))))

def je_rohlik_objednavka(text):
    """Jen potvrzení objednávky z Rohlíku – ostatních e-mailů se skript nedotkne."""
    return "rohlik.cz" in text.lower() and "Váš nákup" in text and "Celkem" in text

def najdi_datum_objednavky(text, msg):
    """Datum doručení ('*po 17. 8. 2026 18:00 - 19:00*'), jinak datum původního
    (přeposlaného) e-mailu, nakonec datum doručení e-mailu do schránky."""
    for vzor in (r"\*\w{2} (\d{1,2})\. (\d{1,2})\. (\d{4}) \d{1,2}:\d{2}",
                 r"Date: \w{2} (\d{1,2})\. (\d{1,2})\. (\d{4})"):
        nalez = re.search(vzor, text)
        if nalez:
            den, mesic, rok = map(int, nalez.groups())
            return date(rok, mesic, den).isoformat()
    try:
        return parsedate_to_datetime(msg["Date"]).date().isoformat()
    except (TypeError, ValueError):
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
    odpoved = worksheet.append_rows(radky, value_input_option="USER_ENTERED")

    # Obarvit právě zapsané řádky (střídání barvy po nákupech)
    zapsany_rozsah = odpoved["updates"]["updatedRange"].split("!")[-1]
    barva = barva_nakupu(na_datum(datum_nakupu), poradi_nakupu(hodnoty))
    worksheet.format(zapsany_rozsah, {"backgroundColor": barva})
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

RADEK_CENY = re.compile(r"^-?[\d\s\u00a0]+,\d{2}\s*Kč$")
RADEK_POCTU = re.compile(r"^(\d+)\s*×$")  # celý řádek, '×' bývá i v názvu (38×42 cm)
RADEK_POPLATKU = re.compile(r"^(.+?)\s+(-?[\d\s\u00a0]+,\d{2})\s*Kč$")

def na_korunu(text):
    """'2 256,17 Kč' -> 2256.17"""
    return float(re.sub(r"[^\d,-]", "", text).replace(",", "."))

def vytahni_polozky_z_emailu(text):
    """Z potvrzení objednávky vytáhne položky bez AI. Formát je pravidelný:
    značka a název (klidně přes víc řádků), řádek 'N×', řádek s cenou ZA KUS.
    Pod položkami jsou poplatky ('Papírové tašky 15,00 Kč') a 'Celkem ...'."""
    zacatek = text.index("Váš nákup") + len("Váš nákup")
    konec = text.index("Celkem", zacatek)
    radky = [r.strip() for r in text[zacatek:konec].splitlines()]
    radky = [r for r in radky if r and not r.startswith(("<http", "[image"))]

    polozky, nazev_radky = [], []
    i = 0
    while i < len(radky):
        pocet = RADEK_POCTU.match(radky[i])
        if pocet and nazev_radky and i + 1 < len(radky) and RADEK_CENY.match(radky[i + 1]):
            mnozstvi = int(pocet.group(1))
            polozky.append({
                "nazev": " ".join(nazev_radky),
                "mnozstvi": mnozstvi,
                "jednotka": "ks",
                "cena_celkem": round(mnozstvi * na_korunu(radky[i + 1]), 2),
            })
            nazev_radky = []
            i += 2
            continue

        # Poplatky (tašky, doprava, spropitné) – buď 'Papírové tašky 15,00 Kč' na jednom řádku,
        # nebo (v HTML verzi e-mailu) název a cena na dvou řádcích. Jen nenulové, slevy ne.
        poplatek = RADEK_POPLATKU.match(radky[i])
        if RADEK_CENY.match(radky[i]) and nazev_radky:
            poplatek = (" ".join(nazev_radky), radky[i])
            nazev_radky = []
        elif poplatek and not nazev_radky:
            poplatek = poplatek.groups()
        else:
            poplatek = None

        if poplatek:
            nazev, cena = poplatek[0], na_korunu(poplatek[1])
            if cena > 0 and not nazev.startswith("Sleva"):
                polozky.append({
                    "nazev": nazev,
                    "mnozstvi": 1,
                    "jednotka": "ks",
                    "cena_celkem": cena,
                    "kategorie": KATEGORIE_POPLATKU,
                })
        else:
            nazev_radky.append(radky[i])
        i += 1
    return polozky

def zkontroluj_soucet(polozky, text):
    """Porovná součet položek s 'Cena celkem' v e-mailu – odhalí, kdyby se něco nenačetlo."""
    nalez = re.search(r"Celkem\D*?(-?\d[\d \u00a0]*,\d{2})\s*Kč", text)
    if not nalez:
        return
    v_emailu = na_korunu(nalez.group(1))
    soucet = round(sum(p["cena_celkem"] for p in polozky), 2)
    if abs(soucet - v_emailu) > 0.01:
        print(f"⚠️ Pozor: součet položek {soucet} Kč nesedí s e-mailem ({v_emailu} Kč)!")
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

# Každý druhý nákup (den) dostane podbarvení, ať jde vidět, kde jeden končí a další začíná.
# Barvu nastavuje skript při zápisu – tabulka nic nepřepočítává, takže zůstane rychlá i s tisíci řádků.
BARVA_NAKUPU = {"red": 0.89, "green": 0.93, "blue": 0.98}
BEZ_BARVY = {"red": 1, "green": 1, "blue": 1}
STARE_PRAVIDLO_NAKUPU = "=ISODD(COUNTUNIQUE($A$2:$A2))"  # dřívější podmíněné formátování

def poradi_nakupu(hodnoty):
    """Seznam dnů nákupů v pořadí, v jakém jsou v tabulce."""
    if not hodnoty or "Datum" not in hodnoty[0]:
        return []
    i_datum = hodnoty[0].index("Datum")
    return list(dict.fromkeys(na_datum(radek[i_datum]) for radek in hodnoty[1:] if radek))

def barva_nakupu(datum, poradi):
    """Sudý nákup (1., 3., 5. …) podbarvený, lichý bílý. Druhý e-mail ze stejného dne dostane stejnou barvu."""
    index = poradi.index(datum) if datum in poradi else len(poradi)
    return BARVA_NAKUPU if index % 2 == 0 else BEZ_BARVY

def nastav_vzhled(worksheet):
    """Jednorázový převod: smaže staré podmíněné formátování a obarví dosavadní řádky napevno."""
    sh = worksheet.spreadsheet
    metadata = sh.fetch_sheet_metadata({"fields": "sheets(properties(sheetId),conditionalFormats)"})
    list_dat = next(l for l in metadata["sheets"] if l["properties"]["sheetId"] == worksheet.id)
    stara = [
        i for i, pravidlo in enumerate(list_dat.get("conditionalFormats", []))
        if any(h.get("userEnteredValue") == STARE_PRAVIDLO_NAKUPU
               for h in pravidlo.get("booleanRule", {}).get("condition", {}).get("values", []))
    ]
    if not stara:
        return

    # Mazat od konce, ať se indexy zbylých pravidel neposunou
    sh.batch_update({"requests": [
        {"deleteConditionalFormatRule": {"sheetId": worksheet.id, "index": i}} for i in reversed(stara)
    ]})

    hodnoty = worksheet.get_all_values(value_render_option="UNFORMATTED_VALUE")
    poradi = poradi_nakupu(hodnoty)
    i_datum = hodnoty[0].index("Datum")
    posledni_sloupec = gspread.utils.rowcol_to_a1(1, len(HLAVICKA))[:-1]
    formaty, zacatek = [], 2
    for cislo_radku in range(2, len(hodnoty) + 2):
        konec_useku = cislo_radku == len(hodnoty) + 1 or (
            cislo_radku > 2 and na_datum(hodnoty[cislo_radku - 1][i_datum]) != na_datum(hodnoty[zacatek - 1][i_datum]))
        if konec_useku:
            datum = na_datum(hodnoty[zacatek - 1][i_datum])
            formaty.append({"range": f"A{zacatek}:{posledni_sloupec}{cislo_radku - 1}",
                            "format": {"backgroundColor": barva_nakupu(datum, poradi)}})
            zacatek = cislo_radku
    if formaty:
        worksheet.batch_format(formaty)
    print(f"Podbarvení nákupů převedeno na pevné barvy ({len(poradi)} nákupů)")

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

def kategorizuj_nakup(polozky, znama_kategorie=None):
    """Zařadí položky do kategorií. Produkty, které už jsou v tabulce,
    převezmou kategorii odtamtud – AI dostane jen názvy těch nových."""
    znama_kategorie = znama_kategorie or {}

    for polozka in polozky:
        znama = znama_kategorie.get(normalizuj_nazev(polozka["nazev"]))
        if znama and "kategorie" not in polozka:
            polozka["kategorie"] = znama
    pocet_znamych = sum(1 for p in polozky if "kategorie" in p)
    print(f"Kategorie z tabulky: {pocet_znamych} položek, nových k zařazení: {len(polozky) - pocet_znamych}")

    # Každý název stačí poslat jednou
    nazvy = list(dict.fromkeys(p["nazev"] for p in polozky if "kategorie" not in p))
    kategorie = kategorizuj_nazvy(nazvy)
    for polozka in polozky:
        if "kategorie" not in polozka:
            # Co AI nezařadí, spadne do Ostatní – ať se položka neztratí
            polozka["kategorie"] = kategorie.get(polozka["nazev"], KATEGORIE_POPLATKU)

    return polozky

def zpracuj_email(msg):
    """Zpracuje jedno potvrzení objednávky a zapíše ho do tabulky. Vrací worksheet."""
    text = text_emailu(msg)
    polozky = vytahni_polozky_z_emailu(text)
    if not polozky:
        raise ValueError("v e-mailu se nenašly žádné položky")
    zkontroluj_soucet(polozky, text)

    worksheet, hodnoty = otevri_tabulku()  # pro každý e-mail znovu – vidí i předchozí nákup
    kategorizuj_nakup(polozky, nacti_znama_kategorie(hodnoty))

    print("\n--- VÝSLEDEK KATEGORIZACE ---")
    print(json.dumps(polozky, indent=4, ensure_ascii=False))

    zapis_do_sheets(worksheet, hodnoty, polozky, najdi_datum_objednavky(text, msg))
    return worksheet

if __name__ == "__main__":
    schranka = pripoj_schranku()
    uids = schranka.uid("SEARCH", None, "UNSEEN")[1][0].split()
    print(f"Nepřečtených e-mailů: {len(uids)}")

    worksheet = None
    for uid in uids:
        # BODY.PEEK = načíst e-mail, aniž by se označil jako přečtený
        msg = email.message_from_bytes(schranka.uid("FETCH", uid, "(BODY.PEEK[])")[1][0][1])
        predmet = predmet_emailu(msg)
        if not je_rohlik_objednavka(text_emailu(msg)):
            print(f"Přeskakuji (není objednávka z Rohlíku): {predmet}")
            continue

        print(f"\n=== Zpracovávám: {predmet} ===")
        try:
            worksheet = zpracuj_email(msg)
        except Exception as chyba:
            print(f"❌ Chyba, e-mail nechávám nepřečtený v INBOX: {chyba}")
            continue

        # Až po úspěšném zápisu: označit jako přečtený a přesunout pod štítek
        schranka.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        schranka.create(STITEK_ZPRACOVANO)  # když štítek už existuje, jen vrátí chybu – nevadí
        schranka.uid("MOVE", uid, STITEK_ZPRACOVANO)
        print(f"E-mail označen jako přečtený a přesunut do {STITEK_ZPRACOVANO}")

    if worksheet:
        nastav_vzhled(worksheet)
        aktualizuj_prehledy(worksheet)
    schranka.logout()
