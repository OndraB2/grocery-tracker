# Grocery tracker

Skript, který projde e-mailovou schránku, najde v ní potvrzení objednávek z [Rohlík.cz](https://www.rohlik.cz), pomocí AI (lokální Ollama nebo OpenAI) roztřídí položky do kategorií a zapíše je do Google Sheets. Z tabulky pak jde snadno sledovat, kolik utrácím za ovoce, maso, drogerii atd.

## Jak to funguje

1. Skript se přes IMAP připojí do schránky a projde **nepřečtené** e-maily v INBOX. Zpracuje jen potvrzení objednávky z Rohlíku („Děkujeme za objednávku…“), ostatních e-mailů se nedotkne a nechá je nepřečtené.
2. Položky, počty a ceny vytáhne Python přímo z textu e-mailu. Formát je pravidelný: název, řádek `4×` a pod ním cena za kus. Součet položek se porovná s „Celkem“ v e-mailu, a když nesedí, skript vypíše varování.
3. AI model dostane jen seznam nových názvů a ke každému vrátí kategorii. Může to být lokální model přes [Ollama](https://ollama.com) nebo OpenAI API, viz [Výběr AI modelu](#výběr-ai-modelu). Produkty, které už v tabulce jsou, převezmou kategorii z nejnovějšího řádku. Když ji tam ručně opravíš, platí oprava i pro další nákupy.
4. Datum nákupu je termín doručení z e-mailu.
5. **Hlídač zdražování:** pro každou položku se spočítá jednotková cena (cena / množství) a porovná se s průměrem všech dřívějších nákupů stejné položky v tabulce.
6. Všechny položky se připíšou jako nové řádky do tabulky `Grocery_tracker`. **Až potom** skript e-mail označí jako přečtený a přesune ho pod štítek `ROHLIK_PROCESSED`. Když se něco pokazí, e-mail zůstane nepřečtený v INBOX a při dalším běhu se zkusí znovu.
7. Skript obnoví dva listy s kontingenčními tabulkami **Kategorie × Cena**:
   - **Podle nákupu:** jeden sloupec pro každý den nákupu,
   - **Podle měsíce:** útrata za kategorie po obdobích **od 15. do 14. dne dalšího měsíce**. Období se ukládá do sloupce `Období` v listu s daty a začátek jde změnit v konstantě `ZACATEK_OBDOBI`.

   Jsou to nativní kontingenční tabulky Google Sheets, takže se přepočítávají samy i při ruční úpravě dat.

Do tabulky se zapisují sloupce **Datum, Název, Kategorie, Množství, Jednotka, Cena (Kč), Trend, Období**. Řádky jednotlivých nákupů se střídavě podbarvují, aby bylo vidět, kde jeden nákup končí a další začíná.

Sloupec **Trend** je prázdný, pokud se cena změnila o méně než 10 % nebo pokud položka ještě nemá historii. Jinak obsahuje:
- `⚠️ ZDRAŽENO o 15 % (dříve: 39,90 Kč / kg)`
- `📉 ZLEVNĚNO o 12 %`

> **Vážené zboží:** potvrzení objednávky obsahuje u banánů, paprik, šunky apod. jen počet kusů a *odhadovanou* cenu. Skutečná váha a cena na daňovém dokladu se mohou lišit.

Položky se párují podle názvu a jednotky. Cenu za kus a cenu za kilo nelze porovnat, takže se nesrovnávají. Hranici 10 % jde změnit v konstantě `HRANICE_ZMENY`.

### Kategorie

Ovoce a zelenina · Pečivo · Mléčné a chlazené · Maso a ryby · Trvanlivé potraviny · Sladkosti a slané snacky · Nápoje (nealko) · Alkohol · Drogerie a domácnost · Ostatní / Zvířata

Kategorie jsou ve slovníku `KATEGORIE` v `kategorizator.py`. Když tam nějakou přidáš nebo přejmenuješ, prompt se upraví sám. Zahrnou se i poplatky jako papírové tašky nebo spropitné, pokud jsou nenulové.

## Instalace

Potřebuješ Python 3.10+.

```bash
git clone git@github.com:OndraB2/grocery-tracker.git
cd grocery-tracker
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Výběr AI modelu

```bash
cp .env.example .env
```

Model se volí jedním řádkem v `.env`:

```bash
AI_MODEL=ollama/llama3.2:3b     # lokálně, zdarma
AI_MODEL=openai/gpt-4o-mini     # OpenAI API, placené
```

- **Ollama:** nainstaluj [Ollamu](https://ollama.com) a stáhni si model, např. `ollama pull llama3.2:3b`. Na 4GB grafiku se vejdou modely zhruba do 3–4B.
- **OpenAI:** do `.env` doplň i `OPENAI_API_KEY` z <https://platform.openai.com/api-keys>.

Když `AI_MODEL` chybí, použije se `ollama/llama3.2:3b`.

### E-mailová schránka

Do `.env` doplň přihlašovací údaje ke schránce, kam přeposíláš potvrzení objednávek:

```bash
EMAIL_USER=tvuj.bot@gmail.com
EMAIL_PASS=xxxxxxxxxxxxxxxx
IMAP_SERVER=imap.gmail.com
```

U Gmailu musí být zapnuté **dvoufázové ověření** a do `EMAIL_PASS` patří [heslo aplikace](https://myaccount.google.com/apppasswords), ne běžné heslo. Štítek `ROHLIK_PROCESSED` skript vytvoří sám, pokud neexistuje.

### Google Sheets

1. V [Google Cloud Console](https://console.cloud.google.com/) vytvoř projekt a zapni **Google Sheets API** a **Google Drive API**.
2. Vytvoř **service account** a stáhni si k němu klíč ve formátu JSON.
3. Ulož ho do složky projektu jako `credentials.json`. Jak má soubor vypadat, ukazuje `credentials.example.json`.
4. Vytvoř Google tabulku s názvem **`Grocery_tracker`** a nasdílej ji e-mailu service accountu (`client_email` v `credentials.json`) s právem **Editor**.

Když je první list prázdný, skript do něj sám zapíše hlavičku.

## Použití

Přepošli potvrzení objednávky z Rohlíku do schránky z `.env` (nebo si tam nastav automatické přeposílání) a spusť:

```bash
python kategorizator.py
```

Výsledek se vypíše do konzole a zapíše do tabulky.

Zpracované e-maily se přesunou pod štítek `ROHLIK_PROCESSED`, takže další spuštění je už nezpracuje. Když ale stejné potvrzení přepošleš znovu, zapíše se v tabulce podruhé.

## Soubory

| Soubor | K čemu je |
|---|---|
| `kategorizator.py` | celý skript |
| `requirements.txt` | Python závislosti |
| `.env.example` | šablona pro `.env` (AI model, klíče, e-mail) |
| `credentials.example.json` | šablona pro Google service account klíč |

`.env` a `credentials.json` jsou v `.gitignore`. Obsahují hesla a klíče, takže do gitu nepatří.
